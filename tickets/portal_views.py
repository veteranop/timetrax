"""Client portal: what a client's staff see at portal.veteranop.com.

Every page requires a signed-in client user and works only on that user's own client.
Ticket access goes through Item.objects.for_user(), the same tenant boundary as the rest
of the app; anything outside it is a 404. Clients see the human conversation on their
requests, never internal work notes, hours, billing or agent/system comments.
"""

import csv
from datetime import date, timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import canned, login_codes, reports
from .forms import CommentForm, TicketForm
from .models import Comment, Item, SiteSettings

PENDING = "portal_pending"  # session key while a code is outstanding


def portal_login_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        u = request.user
        if not (u.is_authenticated and u.is_client_user and u.client_id and u.is_active):
            if u.is_authenticated and not u.is_client_user and not getattr(request, "is_portal", False):
                raise Http404  # staff on the VPN: the portal isn't for them
            return redirect(f"/portal/login/?next={request.path}")
        return view(request, *args, **kwargs)
    return wrapper


def _safe_next(value):
    return value if value and value.startswith("/portal/") and "//" not in value else "/portal/"


# ── sign-in ──────────────────────────────────────────────────────────────────

@require_http_methods(["GET", "POST"])
def portal_login(request):
    if request.user.is_authenticated and request.user.is_client_user:
        return redirect("/portal/")
    nxt = _safe_next(request.GET.get("next") or request.POST.get("next"))
    error = None
    if request.method == "POST":
        email = (request.POST.get("email") or "").strip()
        try:
            validate_email(email)
        except ValidationError:
            error = "Enter the email address you use with us."
        else:
            key = login_codes.email_key(email)
            if login_codes.rate_limited(request, key):
                error = "Too many codes requested. Wait a little while, then try again."
            else:
                user = login_codes.issue_code(request, email)
                request.session[PENDING] = {"uid": user.pk if user else None, "email": email,
                                            "at": timezone.now().isoformat(), "next": nxt}
                return redirect("portal_code")
    return render(request, "tickets/portal/login.html", {"error": error, "next": nxt,
                                                          "email": request.POST.get("email", "")})


@require_http_methods(["GET", "POST"])
def portal_code(request):
    pending = request.session.get(PENDING)
    if not pending:
        return redirect("portal_login")
    error = None
    if request.method == "POST":
        user = login_codes.verify_code(request, pending.get("uid"), request.POST.get("code", ""))
        if user:
            nxt = pending.get("next") or "/portal/"
            request.session.pop(PENDING, None)
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")  # rotates the session
            request.session.set_expiry(timedelta(days=settings.PORTAL_SESSION_DAYS))
            login_codes.audit(request, "portal_login", user=user)
            return redirect(_safe_next(nxt))
        error = "That code didn't work. Check the latest email from us, or request a new code."
    return render(request, "tickets/portal/code.html", {"email": pending.get("email"), "error": error,
                                                         "minutes": login_codes.code_minutes()})


@require_http_methods(["POST"])
def portal_logout(request):
    if request.user.is_authenticated:
        login_codes.audit(request, "portal_logout", user=request.user)
    logout(request)
    messages.success(request, "You're signed out.")
    return redirect("portal_login")


# ── pages ────────────────────────────────────────────────────────────────────

def _months(n=12):
    today = timezone.localdate()
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(date(y, m, 1))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out


@portal_login_required
def portal_home(request):
    mine = Item.objects.for_user(request.user)
    open_items = mine.filter(status=Item.Status.OPEN).order_by("-updated_at")
    replies = (Comment.objects.filter(item__in=mine, source=Comment.Source.HUMAN)
               .exclude(author=request.user).select_related("item", "author").order_by("-created_at")[:5])
    return render(request, "tickets/portal/home.html", {
        "open_items": open_items[:8], "open_count": open_items.count(),
        "closed_30": mine.filter(closed_at__gte=timezone.now() - timedelta(days=30)).count(),
        "replies": replies, "this_month": _months(1)[0], "waiting": _waiting(request.user),
    })


def _waiting(user):
    from .models import PatchBatch
    if not user.can_approve_changes:
        return []
    out = []
    for b in PatchBatch.objects.filter(client_id=user.client_id, status=PatchBatch.Status.PENDING):
        b.refresh_expiry()
        if b.status == PatchBatch.Status.PENDING:
            out.append(b)
    return out


@portal_login_required
def portal_requests(request):
    status = request.GET.get("status", "open")
    qs = Item.objects.for_user(request.user).order_by("-updated_at")
    if status in ("open", "closed"):
        qs = qs.filter(status=status)
    return render(request, "tickets/portal/requests.html", {"items": qs[:200], "status": status})


@portal_login_required
@require_http_methods(["GET", "POST"])
def portal_request_detail(request, pk):
    item = get_object_or_404(Item.objects.for_user(request.user).select_related("client"), pk=pk)
    form = CommentForm()
    if request.method == "POST":
        form = CommentForm(request.POST)
        if form.is_valid():
            c = form.save(commit=False)
            c.item, c.author, c.source = item, request.user, Comment.Source.HUMAN
            c.save()
            item.save(update_fields=["updated_at"])
            login_codes.audit(request, "portal_reply", user=request.user, ticket=item.ticket_number)
            messages.success(request, "Reply sent.")
            return redirect("portal_request", pk=item.pk)
    comments = item.comments.filter(source=Comment.Source.HUMAN).select_related("author").order_by("created_at")
    return render(request, "tickets/portal/request_detail.html", {"item": item, "comments": comments, "form": form})


@portal_login_required
@require_http_methods(["GET", "POST"])
def portal_new_request(request):
    form = TicketForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.client_id, item.created_by, item.assignee = request.user.client_id, request.user, None
        item.save()
        login_codes.audit(request, "portal_new_request", user=request.user, ticket=item.ticket_number)
        messages.success(request, f"Request {item.ticket_number} sent. We'll reply here and by email.")
        return redirect("portal_request", pk=item.pk)
    return render(request, "tickets/portal/new_request.html", {"form": form})


@portal_login_required
def portal_reports(request):
    return render(request, "tickets/portal/reports.html", {
        "months": _months(6),
        "canned": [r for r in canned.available(request.user)],
    })


@portal_login_required
def portal_service_report(request, year, month):
    try:
        start = date(year, month, 1)
    except ValueError:
        raise Http404
    end = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))
    rep = reports.client_report(request.user.client, start, end, SiteSettings.load().client_reports_show_hours)
    return render(request, "tickets/portal/service_report.html", {
        "rep": rep, "start": start, "end": end, "generated": timezone.localtime(),
    })


@portal_login_required
def portal_hours_report(request):
    """Client-visible hours report: tickets worked, billable flag, $ amount, notes.

    Mark, 2026-12-22: clients must be able to see what tickets were worked, whether
    they are billable, and the notes of what happened. Scoped to the signed-in
    client's own tickets by reports.hours_report (Item.objects.for_user).
    """
    today = timezone.localdate()
    try:
        start = date.fromisoformat(request.GET.get("from") or today.replace(day=1).isoformat())
        end = date.fromisoformat(request.GET.get("to") or today.isoformat())
    except ValueError:
        messages.error(request, "Dates must be YYYY-MM-DD.")
        start, end = today.replace(day=1), today
    if end < start:
        start, end = end, start
    rep = reports.hours_report(request.user, start, end)
    return render(request, "tickets/portal/hours_report.html", {
        "rep": rep, "start": start, "end": end, "today": today,
    })


class _Echo:
    def write(self, value):
        return value


@portal_login_required
def portal_canned_report(request, slug):
    rep = canned.get(slug, request.user)
    if rep is None:
        raise Http404
    try:
        result = canned.execute(rep, request.user, request.GET)
    except canned.ReportError as e:
        messages.error(request, str(e))
        return redirect("portal_canned", slug=slug)
    if request.GET.get("format") == "csv":
        w = csv.writer(_Echo())
        resp = StreamingHttpResponse((w.writerow(r) for r in [result["columns"], *result["rows"]]), content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="{slug}-{timezone.localdate():%Y%m%d}.csv"'
        return resp
    return render(request, "tickets/portal/canned_report.html", {
        "rep": rep, "result": result,
        "display_rows": canned.display_rows(request.user, result),
    })


# ── patch approvals ──────────────────────────────────────────────────────────

def _no_store(resp):
    """Approval pages carry a token or a decision: never cache them, never leak the URL to
    another site. ("same-origin", not "no-referrer": with no-referrer browsers send
    Origin: null on the form post and Django's CSRF check rejects the decision.)"""
    resp["Cache-Control"] = "no-store"
    resp["Referrer-Policy"] = "same-origin"
    return resp


def _approval_response(request, batch, user, via, action_url):
    from . import approvals
    error, done = None, None
    posted_when = ""
    if request.method == "POST":
        choice = request.POST.get("decision")
        posted_when = request.POST.get("when", "")
        if choice not in ("approve", "decline"):
            error = "Choose Approve or Decline."
        else:
            try:
                # "hosts_present" tells us the form really offered the tick-boxes: unticking
                # every computer then means "none", not "not asked" (older callers/API).
                hosts = request.POST.getlist("hosts") if "hosts_present" in request.POST else None
                when = approvals.parse_local_when(posted_when) if choice == "approve" else None
                batch = approvals.decide(batch, user, choice == "approve", request.POST.get("typed_name", ""),
                                         request.POST.get("note", ""), via=via, request=request,
                                         hosts=hosts, when=when)
                done = choice
            except approvals.ApprovalError as e:
                error = str(e)
        batch.refresh_from_db()
    batch.refresh_expiry()
    names = [h.get("name") for h in batch.hosts or []]
    if request.method == "POST" and "hosts_present" in request.POST:
        selected_hosts = request.POST.getlist("hosts")
    else:
        selected_hosts = names
    suggested = approvals.next_patch_window(batch.client)
    if error and posted_when:
        when_value = posted_when
    elif suggested:
        when_value = timezone.localtime(suggested).strftime("%Y-%m-%dT%H:%M")
    elif batch.window_start:
        when_value = timezone.localtime(batch.window_start).strftime("%Y-%m-%dT%H:%M")
    else:
        when_value = ""
    resp = render(request, "tickets/portal/approval.html", {
        "batch": batch, "approver": user, "via": via, "action_url": action_url, "error": error, "done": done,
        "can_decide": approvals.can_decide(user, batch) and batch.is_open_for_decision,
        "typed_name": request.POST.get("typed_name", "") if error else "",
        "selected_hosts": selected_hosts, "when_value": when_value,
        "schedule_label": approvals.schedule_label(batch.client),
    }, status=400 if error else 200)
    return _no_store(resp)


@require_http_methods(["GET", "POST"])
def portal_approve_link(request, token):
    """The emailed "Review the updates" button. Works without signing in, for this one batch only.
    Opening it changes nothing; a decision needs a button press (and a typed name to approve)."""
    from . import approvals
    link = approvals.link_for_token(token)
    batch = link.batch if link else None
    if not link or not approvals.can_decide(link.user, batch):
        login_codes.audit(request, "approval_link_invalid")
        return _no_store(render(request, "tickets/portal/approval_link_dead.html", {"reason": "invalid"}, status=404))
    batch.refresh_expiry()
    if timezone.now() >= link.expires_at:
        return _no_store(render(request, "tickets/portal/approval_link_dead.html",
                                {"reason": "closed", "batch": batch}, status=410))
    if link.revoked_at and batch.status == batch.Status.PENDING:
        # Superseded by a newer email, not decided: point them at the newest one.
        return _no_store(render(request, "tickets/portal/approval_link_dead.html",
                                {"reason": "replaced", "batch": batch}, status=410))
    if request.method == "GET":
        from django.db.models import F
        now = timezone.now()
        type(link).objects.filter(pk=link.pk).update(open_count=F("open_count") + 1)
        type(link).objects.filter(pk=link.pk, first_opened_at__isnull=True).update(first_opened_at=now)
    return _approval_response(request, batch, link.user, "email_link", request.path)


@portal_login_required
def portal_approvals(request):
    from .models import PatchBatch
    qs = PatchBatch.objects.filter(client_id=request.user.client_id).exclude(
        status__in=[PatchBatch.Status.DRAFT]).select_related("decided_by")
    for b in qs.filter(status=PatchBatch.Status.PENDING):
        b.refresh_expiry()
    return render(request, "tickets/portal/approvals.html", {"batches": qs[:100]})


@portal_login_required
@require_http_methods(["GET", "POST"])
def portal_approval_detail(request, pk):
    from .models import PatchBatch
    batch = get_object_or_404(PatchBatch.objects.select_related("client", "decided_by").exclude(
        status=PatchBatch.Status.DRAFT), pk=pk, client_id=request.user.client_id)
    if request.method == "POST" and not request.user.can_approve_changes:
        raise Http404
    return _approval_response(request, batch, request.user, "portal", request.path)
