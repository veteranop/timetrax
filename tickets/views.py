import calendar
import os
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from . import billing
import csv

from django.http import StreamingHttpResponse

from . import canned, reports
from .forms import BackupLocationForm, CommentForm, SiteSettingsForm, TicketForm, WorkNoteForm
from .models import (AuditEvent, BackupLocation, BackupRun, Client, Comment, Invoice, Item,
                     SiteSettings, User, WorkNote)


# ── Tenant boundary helpers ──────────────────────────────────────────────────
# Rule: anything a user may not see returns 404, never 403, so object ids from
# other clients can't be confirmed to exist.

def _operator_only(user):
    if not user.is_operator:
        raise Http404


def _can_log_work(user) -> bool:
    return user.is_operator or user.role == User.Role.CONTRACTOR


def _scoped_item(user, pk):
    return get_object_or_404(Item.objects.for_user(user).select_related("client", "assignee"), pk=pk)


def _visible_comments(user, item):
    comments = item.comments.select_related("author")
    if user.is_client_user:
        # Clients see the human conversation, not agent triage or system events.
        comments = comments.filter(source=Comment.Source.HUMAN)
    return comments


@login_required
def ticket_list(request):
    status = request.GET.get("status", "open")   # open | closed | all
    client_id = request.GET.get("client", "")

    visible = Item.objects.for_user(request.user)
    tickets = visible.select_related("client", "assignee")
    if status == "open":
        tickets = tickets.filter(status=Item.Status.OPEN)
    elif status == "closed":
        tickets = tickets.filter(status=Item.Status.CLOSED)
    if client_id:
        tickets = tickets.filter(client_id=client_id)

    if request.user.is_operator:
        clients = Client.objects.all()
    else:
        clients = Client.objects.filter(pk__in=visible.values("client_id"))

    return render(request, "tickets/ticket_list.html", {
        "tickets": tickets,
        "clients": clients,
        "status": status,
        "client_id": client_id,
        "open_count": visible.filter(status=Item.Status.OPEN).count(),
        **_week_summary(visible),
    })


def _week_summary(visible):
    """Numbers for the summary strip on the ticket list (week starts Monday, local time)."""
    today = timezone.localdate()
    week_start = timezone.make_aware(
        datetime.combine(today - timedelta(days=today.weekday()), datetime.min.time())
    )
    return {
        "high_open": visible.filter(status=Item.Status.OPEN, priority=Item.Priority.HIGH).count(),
        "hours_week": WorkNote.objects.filter(item__in=visible, created_at__gte=week_start)
                                      .aggregate(h=Sum("hours"))["h"] or 0,
        "closed_week": visible.filter(status=Item.Status.CLOSED, closed_at__gte=week_start).count(),
    }


@login_required
def ticket_detail(request, pk):
    item = _scoped_item(request.user, pk)
    user = request.user

    if request.method == "POST":
        action = request.POST.get("action")
        if action in ("add_note", "close", "reopen") and not _can_log_work(user):
            raise Http404  # clients can comment, not log time or change status
        if action in ("set_billability", "reassign") and not user.is_operator:
            raise Http404  # billing click + customer move are operator-only
        if action == "add_note":
            form = WorkNoteForm(request.POST)
            if form.is_valid():
                note = form.save(commit=False)
                note.item = item
                note.author = request.user
                note.save()
                item.save(update_fields=["updated_at"])
        elif action == "add_comment":
            form = CommentForm(request.POST)
            if form.is_valid():
                comment = form.save(commit=False)
                comment.item = item
                comment.author = request.user
                comment.source = Comment.Source.HUMAN
                comment.save()
                item.save(update_fields=["updated_at"])
        elif action == "close":
            item.close()
        elif action == "reopen":
            item.reopen()
        elif action == "set_billability":
            value = request.POST.get("value", "")
            if value in dict(Item.Billability.choices) and value != (item.billing_override or ""):
                item.billing_override = value
                item.save(update_fields=["billing_override", "updated_at"])
                AuditEvent.objects.create(
                    action="ticket_billability_set", user=user, client=item.client,
                    detail={"item_id": item.id, "ticket_number": item.ticket_number,
                            "value": value or "auto"})
                messages.success(request, f"Billing for {item.ticket_number} set to "
                                          f"{item.get_billing_override_display()}.")
        elif action == "reassign":
            target = Client.objects.filter(pk=request.POST.get("client")).first()
            if target and target.pk != item.client_id:
                old = item.client
                item.client = target
                item.save(update_fields=["client", "updated_at"])
                AuditEvent.objects.create(
                    action="ticket_reassigned", user=user, client=target,
                    detail={"item_id": item.id, "ticket_number": item.ticket_number,
                            "from_client": old.id, "to_client": target.id, "via": "ticket page"})
                messages.success(request, f"{item.ticket_number} moved from {old.name} to {target.name}.")
        return redirect("tickets:detail", pk=item.pk)

    # Merge work notes + comments into one chronological history.
    history = []
    if not user.is_client_user:  # work notes are internal
        history += [{"kind": "work", "obj": w, "when": w.created_at} for w in item.work_notes.select_related("author")]
    history += [{"kind": "comment", "obj": c, "when": c.created_at} for c in _visible_comments(user, item)]
    history.sort(key=lambda e: e["when"])

    # Per-ticket billing picture (operator sees it; drives the billable click).
    notes = list(item.work_notes.all())
    verdicts = [(n, billing.note_verdict(n)) for n in notes]
    billable_hours = sum((n.hours for n, v in verdicts if v == billing.BILLABLE), Decimal("0"))
    nonbillable_hours = sum((n.hours for n, v in verdicts if v != billing.BILLABLE), Decimal("0"))
    rate = item.client.hourly_rate if item.client.billing_mode == Client.BillingMode.HOURLY else None
    return render(request, "tickets/ticket_detail.html", {
        "item": item,
        "history": history,
        "work_form": WorkNoteForm(),
        "comment_form": CommentForm(),
        "can_log_work": _can_log_work(user),
        "clients": Client.objects.all() if user.is_operator else None,
        "billability_choices": Item.Billability.choices,
        "verdicts": verdicts,
        "billable_hours": billable_hours,
        "nonbillable_hours": nonbillable_hours,
        "ticket_amount": (billable_hours * rate).quantize(Decimal("0.01")) if rate else None,
        "rate": rate,
    })


@login_required
def ticket_create(request):
    user = request.user
    if not user.is_operator and not (user.is_client_user and user.client_id):
        raise Http404  # contractors work assigned tickets; clients need a client
    if request.method == "POST":
        form = TicketForm(request.POST, user=user)
        if form.is_valid():
            item = form.save(commit=False)
            item.created_by = user
            if not user.is_operator:
                item.client_id = user.client_id
                item.assignee = None
            item.save()
            return redirect("tickets:detail", pk=item.pk)
    else:
        form = TicketForm(user=user)
    return render(request, "tickets/ticket_form.html", {"form": form})


@login_required
def worknote_edit(request, pk):
    if not _can_log_work(request.user):
        raise Http404
    note = get_object_or_404(WorkNote, pk=pk, item__in=Item.objects.for_user(request.user))
    if request.method == "POST":
        if "delete" in request.POST:
            item_pk = note.item.pk
            note.delete()
            return redirect("tickets:detail", pk=item_pk)
        form = WorkNoteForm(request.POST, instance=note)
        if form.is_valid():
            form.save()
            return redirect("tickets:detail", pk=note.item.pk)
    else:
        form = WorkNoteForm(instance=note)
    return render(request, "tickets/entry_edit.html", {
        "form": form, "entry": note, "kind": "Work note",
    })


def _period(year, month):
    """First and last calendar day of a given month."""
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    return start, end


@login_required
def billing_dashboard(request):
    """Monthly billing run: pick a month, see each hourly client's unbilled hours,
    create a draft Stripe invoice per client. Retainer clients aren't listed —
    they're billed as a fixed recurring charge, not per-hour."""
    _operator_only(request.user)
    today = timezone.localdate()
    year = int(request.GET.get("year", today.year))
    month = int(request.GET.get("month", today.month))
    period_start, period_end = _period(year, month)

    hourly = Client.objects.filter(billing_mode=Client.BillingMode.HOURLY)
    previews = [billing.preview_client(c, period_start, period_end) for c in hourly]

    # Non-hourly clients (contract/retainer, on a Stripe subscription) — exempt from
    # hourly billing; shown here only so their tracked hours + subscription are visible.
    subscription = Client.objects.exclude(billing_mode=Client.BillingMode.HOURLY)
    sub_previews = [
        {"client": c, "hours": billing.logged_hours(c, period_start, period_end)}
        for c in subscription
    ]

    return render(request, "tickets/billing.html", {
        "previews": previews,
        "sub_previews": sub_previews,
        "year": year,
        "month": month,
        "month_name": period_start.strftime("%B"),
        "period_start": period_start,
        "period_end": period_end,
        "months": [(i, date(2000, i, 1).strftime("%B")) for i in range(1, 13)],
        "years": range(today.year, today.year - 4, -1),
        "recent_invoices": Invoice.objects.select_related("client")[:12],
        "stripe_configured": bool(settings.STRIPE_SECRET_KEY),
        "stripe_test_mode": settings.STRIPE_TEST_MODE,
    })


@login_required
def sync_clients(request):
    """Manual re-sync: reconcile all TimeTrax clients with Stripe (POST)."""
    _operator_only(request.user)
    if request.method != "POST":
        return redirect("tickets:billing")
    try:
        counts, errors = billing.sync_all_clients()
        if counts:
            summary = ", ".join(f"{n} {action}" for action, n in counts.items())
            messages.success(request, f"Clients synced to Stripe — {summary}.")
        else:
            messages.success(request, "No clients to sync.")
        for err in errors:
            messages.error(request, f"Sync issue — {err}")
    except billing.BillingError as e:
        messages.error(request, str(e))
    except Exception as e:
        messages.error(request, f"Stripe error: {e}")
    return redirect("tickets:billing")


@login_required
def create_invoice(request):
    """Create one draft invoice for a client + period (POST from the billing page)."""
    _operator_only(request.user)
    if request.method != "POST":
        return redirect("tickets:billing")

    client = get_object_or_404(Client, pk=request.POST.get("client"))
    year = int(request.POST.get("year"))
    month = int(request.POST.get("month"))
    period_start, period_end = _period(year, month)

    try:
        inv = billing.create_draft_invoice(client, period_start, period_end, user=request.user)
        skipped = getattr(inv, "skipped_note_count", 0)
        extra = (f" {skipped} non-billable entr{'y' if skipped == 1 else 'ies'} "
                 f"({getattr(inv, 'skipped_hours', 0)}h) were left off the invoice."
                 if skipped else "")
        messages.success(
            request,
            f"Draft invoice created for {client}: {inv.total_hours}h · ${inv.amount}. "
            f"Review it in Stripe, then send.{extra}",
        )
    except billing.BillingError as e:
        messages.error(request, str(e))
    except Exception as e:  # Stripe/network error — surface it, don't 500.
        messages.error(request, f"Stripe error: {e}")

    return redirect(f"{reverse('tickets:billing')}?year={year}&month={month}")


@login_required
def billability_review(request):
    """Per-ticket billable / non-billable review for one client + month.

    Every unbilled worknote is shown with the verdict billing_rules gives it, grouped
    by ticket, so the operator can see what an invoice WOULD include and why the rest
    is excluded (StudioFire is free forever, vendor tooling, pre-signature, clock stop).
    Each row can be moved to the correct client on the spot — wrong-client tickets are
    the usual cause of a non-billable job showing up in the wrong billing run.
    """
    _operator_only(request.user)
    today = timezone.localdate()
    year = int(request.GET.get("year", today.year))
    month = int(request.GET.get("month", today.month))
    period_start, period_end = _period(year, month)
    clients = Client.objects.all()
    client = None
    if request.GET.get("client"):
        client = get_object_or_404(Client, pk=request.GET["client"])

    rows, totals, ticket_count = [], {}, 0
    if client:
        notes = (
            WorkNote.objects
            .filter(item__client=client, invoice__isnull=True,
                    created_at__date__gte=period_start, created_at__date__lte=period_end)
            .select_related("item").order_by("item__ticket_number", "created_at")
        )
        by_item = {}
        for n in notes:
            v = billing.note_verdict(n)
            by_item.setdefault(n.item, []).append(
                {"note": n, "verdict": v, "label": billing.VERDICT_LABELS.get(v, v)})
            totals[v] = totals.get(v, Decimal("0")) + n.hours
        for item, entries in by_item.items():
            verdicts = {e["verdict"] for e in entries}
            rows.append({
                "item": item,
                "entries": entries,
                "hours": sum((e["note"].hours for e in entries), Decimal("0")),
                "verdicts": [{"key": v, "label": billing.VERDICT_LABELS.get(v, v)}
                             for v in sorted(verdicts)],
                "all_billable": verdicts == {billing.BILLABLE},
                "billable_hours": sum((e["note"].hours for e in entries
                                       if e["verdict"] == billing.BILLABLE), Decimal("0")),
            })
        ticket_count = len(rows)

    verdict_rows = [
        {"key": v, "label": billing.VERDICT_LABELS.get(v, v), "hours": totals[v]}
        for v in sorted(totals, key=lambda k: (k != billing.BILLABLE, k))
    ]
    return render(request, "tickets/billability.html", {
        "client": client,
        "clients": clients,
        "rows": rows,
        "verdict_rows": verdict_rows,
        "ticket_count": ticket_count,
        "year": year,
        "month": month,
        "month_name": period_start.strftime("%B"),
        "months": [(i, date(2000, i, 1).strftime("%B")) for i in range(1, 13)],
        "years": range(today.year, today.year - 4, -1),
        "labels": billing.VERDICT_LABELS,
    })


@login_required
def reassign_ticket(request, pk):
    """Move a ticket to a different client (operator-only, POST from the review page)."""
    _operator_only(request.user)
    if request.method != "POST":
        return redirect("tickets:billing_review")
    item = get_object_or_404(Item, pk=pk)
    target = get_object_or_404(Client, pk=request.POST.get("client"))
    if target.pk == item.client_id:
        messages.info(request, f"{item.ticket_number} is already on {target.name}.")
    else:
        old = item.client
        item.client = target
        item.save(update_fields=["client", "updated_at"])
        AuditEvent.objects.create(
            action="ticket_reassigned", user=request.user, client=target,
            detail={"item_id": item.id, "ticket_number": item.ticket_number,
                    "from_client": old.id, "from_client_name": old.name,
                    "to_client": target.id, "to_client_name": target.name},
        )
        messages.success(request, f"{item.ticket_number} moved from {old.name} to {target.name}.")
    qs = request.POST.get("return") or ""
    return redirect(f"{reverse('tickets:billing_review')}{qs}")


@login_required
def comment_edit(request, pk):
    # Operators edit any comment; others only their own, on tickets they can see.
    comments = Comment.objects.filter(item__in=Item.objects.for_user(request.user))
    if not request.user.is_operator:
        comments = comments.filter(author=request.user, source=Comment.Source.HUMAN)
    comment = get_object_or_404(comments, pk=pk)
    if request.method == "POST":
        if "delete" in request.POST:
            item_pk = comment.item.pk
            comment.delete()
            return redirect("tickets:detail", pk=item_pk)
        form = CommentForm(request.POST, instance=comment)
        if form.is_valid():
            form.save()
            return redirect("tickets:detail", pk=comment.item.pk)
    else:
        form = CommentForm(instance=comment)
    return render(request, "tickets/entry_edit.html", {
        "form": form, "entry": comment, "kind": "Comment",
    })


# ── Client portal previews (operator-only, sample data, no writes) ─────────────

def _require_operator(user):
    """Previews are for staff. Anyone else gets a 404 so the pages aren't advertised."""
    _operator_only(user)


_SAMPLE = {
    "person": "Dana Whitaker",
    "first_name": "Dana",
    "client": "Example Family Clinic",
    "batch": {
        "ticket": "H2635301",
        "requested_by": "VeteranOp",
        "requested_on": "Dec 19",
        "host_count": 3,
        "window": "Tue, Dec 22, 8-11 pm",
        "window_short": "Tuesday evening, Dec 22",
        "restarts": "1 of 3 computers",
        "expires": "Dec 26",
        "hosts": [
            {"name": "Front desk PC", "role": "Workstation", "reboot": True,
             "changes": ["Windows security update (December)", "Microsoft Edge 131 to 132", "Adobe Acrobat Reader security fix"]},
            {"name": "Exam room 2 PC", "role": "Workstation", "reboot": False,
             "changes": ["Microsoft Edge 131 to 132", "Google Chrome 131 to 132"]},
            {"name": "Office manager laptop", "role": "Workstation", "reboot": False,
             "changes": ["Zoom security fix", "7-Zip 24.08 to 24.09"]},
        ],
    },
    "requests": [
        {"number": "M2635002", "priority": "M", "title": "Scanner at front desk not saving to shared folder", "update": "We're testing a fix tonight after close."},
        {"number": "L2634801", "priority": "L", "title": "Set up email on the new tablet", "update": "Waiting on the tablet to arrive."},
    ],
    "reports": [
        {"name": "November security summary", "summary": "14 updates installed, 0 open high-risk issues"},
        {"name": "October security summary", "summary": "9 updates installed, 1 issue deferred at your request"},
    ],
}


@login_required
def preview_portal(request):
    _require_operator(request.user)
    return render(request, "tickets/portal/preview_home.html", {"sample": _SAMPLE, "preview": True})


@login_required
def preview_approval(request):
    _require_operator(request.user)
    return render(request, "tickets/portal/preview_approval.html", {"sample": _SAMPLE, "preview": True})


# ── Reports ───────────────────────────────────────────────────────────────────

def _report_params(request):
    today = timezone.localdate()
    try:
        year = int(request.GET.get("year", today.year))
        month = int(request.GET.get("month", today.month))
        start, end = _period(year, month)
    except (TypeError, ValueError):
        raise Http404
    client_id = request.GET.get("client") or None
    if client_id and not request.user.is_operator:
        client_id = None  # scope already limits clients/contractors; ignore the filter
    return year, month, start, end, client_id


@login_required
def reports_view(request):
    year, month, start, end, client_id = _report_params(request)
    today = timezone.localdate()
    data = reports.build(request.user, start, end, client_id)
    return render(request, "tickets/reports.html", {
        "canned": canned.available(request.user),
        "r": data, "year": year, "month": month, "start": start, "end": end,
        "client_id": client_id or "",
        "clients": Client.objects.all() if request.user.is_operator else [],
        "months": [(i, date(2000, i, 1).strftime("%B")) for i in range(1, 13)],
        "years": range(today.year, today.year - 4, -1),
    })


class _Echo:
    def write(self, value):
        return value


@login_required
def reports_export(request):
    """CSV streamed straight to the browser; nothing is written to disk."""
    year, month, start, end, client_id = _report_params(request)
    writer = csv.writer(_Echo())
    rows = (writer.writerow(r) for r in reports.export_rows(request.user, start, end, client_id))
    resp = StreamingHttpResponse(rows, content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="timetrax-{year}-{month:02d}.csv"'
    return resp


@login_required
def client_report_view(request):
    """Monthly service report for one client. Client users always get their own client;
    operators pick one. Saved as PDF from the browser, so nothing is stored."""
    user = request.user
    year, month, start, end, client_id = _report_params(request)
    if user.is_operator:
        client = Client.objects.filter(pk=request.GET.get("client") or 0).first()
    elif user.is_client_user and user.client_id:
        client = user.client
    else:
        raise Http404
    today = timezone.localdate()
    months = []
    y, m = today.year, today.month
    for _ in range(12):
        months.append((y, m, date(y, m, 1)))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    data = reports.client_report(client, start, end, SiteSettings.load().client_reports_show_hours) if client else None
    return render(request, "tickets/client_report.html", {
        "rep": data, "client": client, "year": year, "month": month, "start": start, "end": end,
        "months": months, "clients": Client.objects.all() if user.is_operator else [],
        "generated": timezone.localtime(),
    })


@login_required
def canned_report_view(request, slug):
    """A fixed, database-only report. ?format=csv streams the same rows as CSV."""
    rep = canned.get(slug, request.user)
    if rep is None or request.user.is_client_user and not request.user.client_id:
        raise Http404
    try:
        result = canned.execute(rep, request.user, request.GET)
    except canned.ReportError as e:
        messages.error(request, str(e))
        return redirect("tickets:canned_report", slug=slug)
    if request.GET.get("format") == "csv":
        writer = csv.writer(_Echo())
        lines = (writer.writerow(r) for r in [result["columns"], *result["rows"]])
        resp = StreamingHttpResponse(lines, content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="timetrax-{slug}-{timezone.localdate():%Y%m%d}.csv"'
        return resp
    return render(request, "tickets/canned_report.html", {
        "rep": rep, "result": result, "reports_list": canned.available(request.user),
        "display_rows": canned.display_rows(request.user, result),
    })


# ── Settings (admin only) ─────────────────────────────────────────────────────

@login_required
def settings_view(request):
    if not request.user.is_superuser:
        raise Http404
    from . import backup
    obj = SiteSettings.load()
    form = SiteSettingsForm(instance=obj)
    loc_form = BackupLocationForm()

    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "save":
            form = SiteSettingsForm(request.POST, instance=obj)
            if form.is_valid():
                saved = form.save(commit=False)
                saved.updated_by = request.user
                saved.save()
                messages.success(request, "Settings saved.")
                return redirect("tickets:settings")
        elif action == "add_location":
            loc_form = BackupLocationForm(request.POST)
            if loc_form.is_valid():
                loc = loc_form.save()
                messages.success(request, f"Added backup location \u201c{loc.label}\u201d.")
                return redirect(f"{reverse('tickets:settings')}#backups")
        elif action in ("toggle_location", "delete_location"):
            loc = get_object_or_404(BackupLocation, pk=request.POST.get("location"))
            if action == "toggle_location":
                loc.enabled = not loc.enabled
                loc.save(update_fields=["enabled"])
                messages.success(request, f"\u201c{loc.label}\u201d {'enabled' if loc.enabled else 'paused'}.")
            else:
                loc.delete()  # files already written stay on disk
                messages.success(request, f"Removed \u201c{loc.label}\u201d. Backups already written there were kept.")
            return redirect(f"{reverse('tickets:settings')}#backups")
        elif action == "backup_now":
            try:
                runs = backup.run_backup(trigger="manual", user=request.user)
                ok = [r for r in runs if r.status == BackupRun.Status.OK]
                bad = [r for r in runs if r.status != BackupRun.Status.OK]
                if ok:
                    messages.success(request, f"Backed up to {len(ok)} location{'s' if len(ok) != 1 else ''}: {ok[0].filename}.")
                for r in bad:
                    messages.error(request, f"Backup to \u201c{r.location_label}\u201d failed: {r.error}")
            except backup.BackupError as e:
                messages.error(request, f"Backup didn't run: {e}")
            return redirect(f"{reverse('tickets:settings')}#backups")
        else:
            raise Http404

    import django
    locations = []
    for loc in BackupLocation.objects.all():
        try:
            where = str(backup.resolve_local(loc.path)) if loc.kind == BackupLocation.Kind.LOCAL else ""
        except backup.BackupError:
            where = "Invalid folder"
        locations.append({"obj": loc, "where": where})
    return render(request, "tickets/settings.html", {
        "form": form, "obj": obj, "loc_form": loc_form, "locations": locations,
        "runs": BackupRun.objects.select_related("started_by")[:10],
        "backup_root": str(backup.backup_root()),
        "backup_encrypted": bool(settings.BACKUP_AGE_RECIPIENT.strip()),
        "can_backup": obj.backups_enabled and any(l["obj"].enabled for l in locations),
        "system": [
            ("Stripe", "Test mode" if settings.STRIPE_TEST_MODE else ("Live" if settings.STRIPE_SECRET_KEY else "Not configured")),
            ("REST API key", "Set" if os.environ.get("TIMETRAX_API_KEY") else "Not set"),
            ("API allowed from", ", ".join(settings.API_ALLOWED_NETWORKS) or "Anywhere (development)"),
            ("Database", connection_engine()),
            ("Triage webhook", os.environ.get("N8N_TICKET_WEBHOOK", "Default (local n8n)")),
            ("Debug mode", "On" if settings.DEBUG else "Off"),
            ("Django", django.get_version()),
            ("Time zone", settings.TIME_ZONE),
        ],
    })


def connection_engine():
    from django.db import connection
    return "Postgres" if connection.vendor == "postgresql" else connection.vendor.capitalize()


@login_required
def hours_report(request):
    """Hours worked report — per ticket: hours, billable/non-billable, $ and the notes.

    Visible to operators (all clients, filterable) and to client users (their own
    tickets only — Mark, 2026-12-22: clients must be able to see what was worked,
    whether it is billable, and what happened).
    """
    user = request.user
    today = timezone.localdate()
    try:
        start = date.fromisoformat(request.GET.get("from") or today.replace(day=1).isoformat())
        end = date.fromisoformat(request.GET.get("to") or today.isoformat())
    except ValueError:
        messages.error(request, "Dates must be YYYY-MM-DD.")
        start, end = today.replace(day=1), today
    if end < start:
        start, end = end, start
    client_id = request.GET.get("client") if user.is_operator else None
    rep = reports.hours_report(user, start, end, client_id)
    return render(request, "tickets/hours_report.html", {
        "rep": rep,
        "start": start,
        "end": end,
        "client_id": client_id,
        "clients": Client.objects.all() if user.is_operator else None,
        "today": today,
    })


@login_required
def search(request):
    """Top-bar search: ticket number, title, description, customer, note/comment text."""
    q = (request.GET.get("q") or "").strip()
    tickets, notes, comments = [], [], []
    if q:
        scope = Item.objects.for_user(request.user).select_related("client")
        tickets = list(scope.filter(
            Q(ticket_number__icontains=q) | Q(title__icontains=q)
            | Q(description__icontains=q) | Q(client__name__icontains=q)
        ).order_by("-updated_at")[:40])

        # Clients don't get internal work-note text in search (the hours report is the
        # place they see notes); they do get their own human comments.
        if request.user.is_client_user:
            note_qs = WorkNote.objects.none()
            comment_qs = Comment.objects.filter(item__in=scope, body__icontains=q,
                                                source=Comment.Source.HUMAN)
        else:
            note_qs = WorkNote.objects.filter(item__in=scope, body__icontains=q)
            comment_qs = Comment.objects.filter(item__in=scope, body__icontains=q)
        notes = list(note_qs.select_related("item").order_by("-created_at")[:40])
        comments = list(comment_qs.select_related("item").order_by("-created_at")[:40])
    return render(request, "tickets/search.html", {
        "q": q, "tickets": tickets, "notes": notes, "comments": comments,
        "total": len(tickets) + len(notes) + len(comments),
    })
