"""Staff pages for clients, their portal users, and patch approval requests. Operators only;
everyone else gets a 404 so the pages aren't advertised."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.mail import EmailMultiAlternatives
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.views.decorators.http import require_http_methods, require_POST

from . import approvals
from .forms import ClientForm, PatchBatchForm, PortalUserForm
from .login_codes import audit
from .models import Client, Item, PatchBatch, SiteSettings, User


def _operator(request):
    if not request.user.is_operator:
        raise Http404


# ── Clients ──────────────────────────────────────────────────────────────────

@login_required
@require_http_methods(["GET", "POST"])
def client_list(request):
    _operator(request)
    form = ClientForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        client = form.save()
        audit(request, "client_created", user=request.user, client=client)
        messages.success(request, f"Added {client.name}. Now add the people who'll use the portal.")
        return redirect("tickets:client_detail", pk=client.pk)
    clients = Client.objects.annotate(
        portal_users=Count("users", filter=Q(users__role=User.Role.CLIENT, users__is_active=True), distinct=True),
        approvers=Count("users", filter=Q(users__role=User.Role.CLIENT, users__is_active=True,
                                          users__can_approve_changes=True), distinct=True),
        open_tickets=Count("items", filter=Q(items__status=Item.Status.OPEN), distinct=True),
    ).order_by("name")
    return render(request, "tickets/clients/list.html", {"clients": clients, "form": form,
                                                         "show_form": request.method == "POST"})


def _send_welcome(user):
    base = approvals.portal_base_url()
    if not base:
        return False
    site = SiteSettings.load()
    ctx = {"site": site, "user": user, "url": f"{base}/portal/"}
    msg = EmailMultiAlternatives(
        subject=f"Your {site.organization_name} client portal",
        body=render_to_string("tickets/email/welcome.txt", ctx), to=[user.email])
    msg.attach_alternative(render_to_string("tickets/email/welcome.html", ctx), "text/html")
    msg.send(fail_silently=False)
    return True


def _new_username(email):
    base = email.lower()[:140]
    name, n = base, 2
    while User.objects.filter(username=name).exists():
        name, n = f"{base}-{n}", n + 1
    return name


@login_required
@require_http_methods(["GET", "POST"])
def client_detail(request, pk):
    _operator(request)
    client = get_object_or_404(Client, pk=pk)
    form = ClientForm(instance=client)
    user_form = PortalUserForm()
    action = request.POST.get("action") if request.method == "POST" else None

    if action == "save":
        form = ClientForm(request.POST, instance=client)
        if form.is_valid():
            form.save()
            messages.success(request, "Client saved.")
            return redirect("tickets:client_detail", pk=pk)

    elif action == "add_user":
        user_form = PortalUserForm(request.POST)
        if user_form.is_valid():
            d = user_form.cleaned_data
            u = User(username=_new_username(d["email"]), email=d["email"], first_name=d["first_name"].strip(),
                     last_name=d["last_name"].strip(), role=User.Role.CLIENT, client=client,
                     can_approve_changes=d["can_approve_changes"], is_staff=False, is_superuser=False)
            u.set_unusable_password()
            u.save()
            audit(request, "portal_user_added", user=request.user, client=client, added=u.pk,
                  approver=u.can_approve_changes)
            msg = f"Added {u.get_full_name()}."
            if d["send_welcome"]:
                msg += " Welcome email sent." if _send_welcome(u) else \
                    " No welcome email: the client portal isn't set up yet (PORTAL_HOSTS)."
            messages.success(request, msg)
            return redirect("tickets:client_detail", pk=pk)

    elif action in ("toggle_active", "toggle_approver", "welcome"):
        u = get_object_or_404(User, pk=request.POST.get("user"), client=client, role=User.Role.CLIENT)
        if action == "toggle_active":
            if not u.is_active and User.objects.filter(email__iexact=u.email, is_active=True).exclude(pk=u.pk).exists():
                messages.error(request, "Another active account uses this address, so this one can't be turned back on.")
            else:
                u.is_active = not u.is_active
                u.save(update_fields=["is_active"])
                audit(request, "portal_user_" + ("enabled" if u.is_active else "disabled"),
                      user=request.user, client=client, target=u.pk)
                messages.success(request, f"{u.get_full_name()} can {'now' if u.is_active else 'no longer'} use the portal.")
        elif action == "toggle_approver":
            u.can_approve_changes = not u.can_approve_changes
            u.save(update_fields=["can_approve_changes"])
            audit(request, "portal_user_approver_" + ("on" if u.can_approve_changes else "off"),
                  user=request.user, client=client, target=u.pk)
            messages.success(request, f"{u.get_full_name()} {'can now' if u.can_approve_changes else 'can no longer'} approve updates.")
        else:
            if not u.is_active:
                messages.error(request, "Turn the account on first.")
            elif _send_welcome(u):
                messages.success(request, f"Welcome email sent to {u.email}.")
            else:
                messages.error(request, "The client portal isn't set up yet (PORTAL_HOSTS), so there's no link to send.")
        return redirect("tickets:client_detail", pk=pk)

    users = client.users.filter(role=User.Role.CLIENT).order_by("-is_active", "first_name", "last_name")
    return render(request, "tickets/clients/detail.html", {
        "client": client, "form": form, "user_form": user_form, "users": users,
        "batches": client.patch_batches.all()[:10],
        "open_tickets": client.items.filter(status=Item.Status.OPEN).count(),
        "portal_ready": bool(approvals.portal_base_url()),
        "show_user_form": action == "add_user",
    })


# ── Patch approvals ──────────────────────────────────────────────────────────

STATUS_FILTERS = {
    "open": [PatchBatch.Status.DRAFT, PatchBatch.Status.PENDING, PatchBatch.Status.APPROVED],
    "done": [PatchBatch.Status.APPLIED, PatchBatch.Status.VERIFIED, PatchBatch.Status.FAILED,
             PatchBatch.Status.DECLINED, PatchBatch.Status.EXPIRED, PatchBatch.Status.CANCELLED],
}


@login_required
def approval_list(request):
    _operator(request)
    for b in PatchBatch.objects.filter(status=PatchBatch.Status.PENDING):
        b.refresh_expiry()
    show = request.GET.get("show", "open")
    qs = PatchBatch.objects.select_related("client", "item", "decided_by")
    if show in STATUS_FILTERS:
        qs = qs.filter(status__in=STATUS_FILTERS[show])
    return render(request, "tickets/approvals/list.html", {"batches": qs[:200], "show": show})


def _form_initial(batch):
    from django.utils import timezone
    fmt = lambda d: timezone.localtime(d).strftime("%Y-%m-%dT%H:%M") if d else ""  # noqa: E731
    return {"client": batch.client_id, "ticket_number": batch.item.ticket_number if batch.item else "",
            "title": batch.title, "summary": batch.summary, "window_start": fmt(batch.window_start),
            "window_end": fmt(batch.window_end), "hosts_text": approvals.hosts_to_text(batch.hosts)}


@login_required
@require_http_methods(["GET", "POST"])
def approval_edit(request, pk=None):
    _operator(request)
    batch = get_object_or_404(PatchBatch, pk=pk) if pk else None
    if batch and batch.is_frozen:
        messages.error(request, "This request was already sent, so it can't be edited. Cancel it and make a new one.")
        return redirect("tickets:approval_detail", pk=batch.pk)
    initial = _form_initial(batch) if batch else {"client": request.GET.get("client")}
    form = PatchBatchForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        batch = batch or PatchBatch(created_by=request.user, created_via="staff")
        batch.client, batch.item, batch.title, batch.summary = d["client"], d["item"], d["title"], d["summary"]
        batch.window_start, batch.window_end, batch.hosts = d["window_start"], d["window_end"], d["hosts"]
        batch.save()
        messages.success(request, "Saved as a draft. Check it over, then send it for approval.")
        return redirect("tickets:approval_detail", pk=batch.pk)
    return render(request, "tickets/approvals/edit.html", {"form": form, "batch": batch})


@login_required
def approval_detail(request, pk):
    _operator(request)
    batch = get_object_or_404(PatchBatch.objects.select_related("client", "item", "decided_by", "sent_by"), pk=pk)
    batch.refresh_expiry()
    return render(request, "tickets/approvals/detail.html", {
        "batch": batch, "approvers": approvals.approvers_for(batch.client),
        "links": batch.links.select_related("user"),
        "portal_ready": bool(approvals.portal_base_url()),
        "hash_ok": not batch.content_hash or batch.compute_hash() == batch.content_hash,
    })


@login_required
@require_POST
def approval_action(request, pk):
    _operator(request)
    batch = get_object_or_404(PatchBatch, pk=pk)
    action = request.POST.get("action")
    try:
        if action == "send":
            people = approvals.send_for_approval(batch, request.user, request)
            messages.success(request, f"Sent to {', '.join(u.get_full_name() or u.email for u in people)}.")
        elif action == "resend":
            people = approvals.resend(batch, request.user, request)
            messages.success(request, f"Sent again to {', '.join(u.get_full_name() or u.email for u in people)}. Older links stopped working.")
        elif action == "cancel":
            approvals.cancel(batch, request.user, request)
            messages.success(request, "Cancelled. Nothing will be installed.")
        else:
            raise Http404
    except approvals.ApprovalError as e:
        messages.error(request, str(e))
    return redirect("tickets:approval_detail", pk=pk)
