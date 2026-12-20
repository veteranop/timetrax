"""Patch approvals: send a frozen batch to the client's approvers, record their decision.

Flow
1. A batch is created as a draft, by staff in the web app or by the scanner over the API.
2. Staff press "Send for approval" (the API can't send). The content is hashed and frozen,
   a ticket is opened if the batch has none, and each approver gets an email with a
   "Review the updates" button.
3. The button opens /portal/approve/<token>/: that one batch, no sign-in needed. Opening the
   page changes nothing (mail scanners open links too). Approving needs the approver to type
   their name and press Approve; declining needs a press of Decline.
4. The decision freezes the record (who, typed name, time, IP, the hash they saw), kills all
   links for the batch, adds a system note to the ticket and emails a confirmation to every
   approver and to whoever sent it. Approvals are never made by the API or MCP.

Whoever installs the batch must check ``status == approved`` and ``approved_hash`` equals the
hash of what they are about to install. The API reports results (installed/verified/failed)
but cannot approve.
"""

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .login_codes import audit
from .models import ApprovalLink, Comment, Item, PatchBatch, SiteSettings, User


class ApprovalError(Exception):
    """A user-facing reason an approval action can't happen."""


MAX_HOSTS = 200
MAX_CHANGES_PER_HOST = 200
_RESTART_TAG = re.compile(r"\s*\[(restart|reboot)\]\s*$", re.I)


# ── settings ────────────────────────────────────────────────────────────────

def approval_days() -> int:
    return int(getattr(settings, "APPROVAL_LINK_DAYS", 7))


def portal_base_url() -> str:
    explicit = getattr(settings, "PORTAL_BASE_URL", "")
    if explicit:
        return explicit.rstrip("/")
    hosts = getattr(settings, "PORTAL_HOSTS", [])
    return f"https://{hosts[0]}" if hosts else ""


# ── host list parsing (staff form) and validation (API) ──────────────────────

def parse_hosts_text(text: str):
    """One computer per line, its changes on the lines under it starting with '-'.
    Add [restart] to the end of a computer line if it will restart. Optional ' | role'.

        Front desk PC | Workstation [restart]
        - Windows security update (December)
        - Microsoft Edge 131 to 132
    """
    hosts, errors = [], []
    for n, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line[0] in "-*•":
            change = line.lstrip("-*• ").strip()
            if not hosts:
                errors.append(f"Line {n}: a change needs a computer line above it.")
            elif change:
                hosts[-1]["changes"].append(change[:300])
            continue
        reboot = bool(_RESTART_TAG.search(line))
        line = _RESTART_TAG.sub("", line)
        name, _, role = (p.strip() for p in line.partition("|"))
        hosts.append({"name": name[:120], "role": role[:60], "reboot": reboot, "changes": []})
    for h in hosts:
        if not h["changes"]:
            errors.append(f"{h['name']}: add at least one change (a line starting with '-').")
    return hosts, errors


def hosts_to_text(hosts) -> str:
    out = []
    for h in hosts or []:
        head = h.get("name", "")
        if h.get("role"):
            head += f" | {h['role']}"
        if h.get("reboot"):
            head += " [restart]"
        out.append(head)
        out += [f"- {c}" for c in h.get("changes", [])]
    return "\n".join(out)


def validate_hosts(value):
    """Normalize a hosts list from the API. Returns (hosts, error message or None)."""
    if not isinstance(value, list) or not value:
        return None, "A non-empty list of computers."
    if len(value) > MAX_HOSTS:
        return None, f"At most {MAX_HOSTS} computers per batch."
    out = []
    for i, h in enumerate(value):
        if not isinstance(h, dict) or not str(h.get("name", "")).strip():
            return None, f"Item {i}: needs a 'name'."
        changes = h.get("changes")
        if not isinstance(changes, list) or not changes or not all(isinstance(c, str) and c.strip() for c in changes):
            return None, f"Item {i}: 'changes' must be a non-empty list of strings."
        if len(changes) > MAX_CHANGES_PER_HOST:
            return None, f"Item {i}: at most {MAX_CHANGES_PER_HOST} changes."
        out.append({"name": str(h["name"]).strip()[:120], "role": str(h.get("role", "")).strip()[:60],
                    "reboot": bool(h.get("reboot", False)), "changes": [c.strip()[:300] for c in changes]})
    return out, None


# ── people ──────────────────────────────────────────────────────────────────

def approvers_for(client):
    return (User.objects.filter(client=client, role=User.Role.CLIENT, is_active=True, can_approve_changes=True,
                                is_staff=False, is_superuser=False)
            .exclude(email="").order_by("first_name", "last_name"))


def can_decide(user, batch) -> bool:
    return bool(user and user.is_active and user.role == User.Role.CLIENT and user.can_approve_changes
                and not user.is_staff and not user.is_superuser and user.client_id == batch.client_id)


def _norm(s):
    return " ".join((s or "").lower().split())


# ── the approver's choices: which computers, and when ────────────────────────

WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _clock(t):
    """8:00 PM — portable (no strftime %-I on Windows)."""
    h = t.hour % 12 or 12
    return f"{h}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def schedule_label(client) -> str:
    """'Tuesdays, 8:00 PM' — or '' when the client has no usual patching window."""
    if client is None or client.patch_day is None or client.patch_time is None:
        return ""
    return f"{WEEKDAY_NAMES[client.patch_day]}s, {_clock(client.patch_time)}"


def next_patch_window(client, now=None):
    """The next occurrence of the client's usual patching window (aware), or None if unset."""
    if client is None or client.patch_day is None or client.patch_time is None:
        return None
    now = now or timezone.now()
    local_now = timezone.localtime(now)
    for days in range(0, 8):
        day = (local_now + timedelta(days=days)).date()
        if day.weekday() != client.patch_day:
            continue
        cand = timezone.make_aware(datetime.combine(day, client.patch_time))
        if cand > now:
            return cand
    return None


def parse_local_when(raw):
    """datetime-local form value ('2026-12-24T20:00') -> aware datetime. None when empty."""
    raw = (raw or "").strip()
    if not raw:
        return None
    dt = parse_datetime(raw)
    if dt is None:
        raise ApprovalError("Pick a date and time for the updates.")
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def name_matches(user, typed) -> bool:
    typed = _norm(typed)
    if not typed:
        return False
    full = _norm(user.get_full_name())
    return typed == full if full else len(typed) >= 2


# ── tokens ──────────────────────────────────────────────────────────────────

def _token_hash(token: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), b"approval:" + token.encode(), hashlib.sha256).hexdigest()


def link_for_token(token: str):
    if not token or len(token) > 100:
        return None
    return (ApprovalLink.objects.select_related("batch", "batch__client", "user")
            .filter(token_hash=_token_hash(token)).first())


def _new_link(batch, user):
    token = secrets.token_urlsafe(32)
    ApprovalLink.objects.create(batch=batch, user=user, token_hash=_token_hash(token), expires_at=batch.expires_at)
    return token


# ── email ───────────────────────────────────────────────────────────────────

def _send(subject, template, ctx, to):
    msg = EmailMultiAlternatives(subject=subject, body=render_to_string(f"tickets/email/{template}.txt", ctx), to=to)
    msg.attach_alternative(render_to_string(f"tickets/email/{template}.html", ctx), "text/html")
    msg.send(fail_silently=False)


def _when(dt):
    from django.utils.dateformat import format as dformat
    return dformat(timezone.localtime(dt), "M j, g:i A")


def _note(batch, body):
    if batch.item_id:
        Comment.objects.create(item=batch.item, source=Comment.Source.SYSTEM, body=body)


def _send_requests(batch, recipients):
    site = SiteSettings.load()
    base = portal_base_url()
    for user in recipients:
        token = _new_link(batch, user)
        ctx = {"site": site, "batch": batch, "user": user, "url": f"{base}/portal/approve/{token}/"}
        _send(f"Approval needed: updates for {batch.client.name} ({batch.reference})",
              "approval_request", ctx, [user.email])


# ── actions ─────────────────────────────────────────────────────────────────

def send_for_approval(batch: PatchBatch, by_user, request=None):
    if batch.status != PatchBatch.Status.DRAFT:
        raise ApprovalError("Only a draft can be sent.")
    if not batch.hosts:
        raise ApprovalError("Add at least one computer and change before sending.")
    if not portal_base_url():
        raise ApprovalError("The client portal isn't set up (PORTAL_HOSTS), so the approval link would not work.")
    recipients = list(approvers_for(batch.client))
    if not recipients:
        raise ApprovalError(f"{batch.client.name} has no one who can approve updates. Add an approver on the client's page.")
    now = timezone.now()
    expires = now + timedelta(days=approval_days())
    if batch.window_start:
        if batch.window_start <= now:
            raise ApprovalError("The maintenance window has already started. Pick a later time.")
        expires = min(expires, batch.window_start)

    with transaction.atomic():
        if not batch.item_id:
            batch.item = Item.objects.create(
                client=batch.client, priority="M",
                title=f"Updates: {batch.title}"[:255], created_by=by_user,
                description=f"Patch batch {batch.reference} sent for client approval.")
        batch.status = PatchBatch.Status.PENDING
        batch.content_hash = batch.compute_hash()
        batch.sent_at, batch.sent_by, batch.expires_at = now, by_user, expires
        batch.save()
        _note(batch, f"{batch.reference} sent for approval to {', '.join(u.get_full_name() or u.email for u in recipients)}. "
                     f"Expires {_when(expires)}. Content hash {batch.content_hash[:12]}.")
        audit(request, "approval_sent", user=by_user, client=batch.client, batch=batch.pk,
              content_hash=batch.content_hash, recipients=[u.pk for u in recipients])
        transaction.on_commit(lambda: _send_requests(batch, recipients))
    return recipients


def resend(batch: PatchBatch, by_user, request=None):
    batch.refresh_expiry()
    if not batch.is_open_for_decision:
        raise ApprovalError("Only a batch that is waiting for approval can be resent.")
    recipients = list(approvers_for(batch.client))
    if not recipients:
        raise ApprovalError("There is no one to send it to. Add an approver on the client's page.")
    batch.links.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
    _send_requests(batch, recipients)
    audit(request, "approval_resent", user=by_user, client=batch.client, batch=batch.pk,
          recipients=[u.pk for u in recipients])
    _note(batch, f"{batch.reference} approval email sent again. Earlier links no longer work.")
    return recipients


def cancel(batch: PatchBatch, by_user, request=None):
    if batch.status not in (PatchBatch.Status.DRAFT, PatchBatch.Status.PENDING):
        raise ApprovalError("Only a draft or a batch waiting for approval can be cancelled.")
    batch.status = PatchBatch.Status.CANCELLED
    batch.save(update_fields=["status", "updated_at"])
    batch.links.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
    audit(request, "approval_cancelled", user=by_user, client=batch.client, batch=batch.pk)
    _note(batch, f"{batch.reference} cancelled by {by_user}. Any approval links stopped working.")


def locked_batch_queryset(pk):
    """The batch row, locked for the decision.

    Do NOT select_related the nullable ``item`` here: PostgreSQL refuses
    ``FOR UPDATE`` on the nullable side of an outer join ("FOR UPDATE cannot be
    applied to the nullable side of an outer join"), which made every approve /
    decline fail on the real database while SQLite tests stayed green. ``client``
    is a required FK (inner join), so it is safe to join.
    """
    return PatchBatch.objects.select_for_update().select_related("client").filter(pk=pk)


def decide(batch: PatchBatch, user, approve: bool, typed_name="", note="", via="portal", request=None,
           hosts=None, when=None):
    """Record a client approver's decision. Raises ApprovalError with a reason to show.

    ``hosts`` — the computer names the approver ticked (None means the whole request, as
    before). ``when`` — the date/time they chose for the install (None means the batch's
    own maintenance window, or as soon as approved when it has none).
    """
    with transaction.atomic():
        batch = locked_batch_queryset(batch.pk).get()
        batch.refresh_expiry()
        if not can_decide(user, batch):
            raise ApprovalError("You can't approve updates for this organization.")
        if batch.status != PatchBatch.Status.PENDING:
            raise ApprovalError(f"This request is already {batch.get_status_display().lower()}.")
        if batch.compute_hash() != batch.content_hash:
            raise ApprovalError("This request changed after it was sent. We'll send a new one.")
        if approve and not name_matches(user, typed_name):
            want = user.get_full_name()
            raise ApprovalError(f"Type your full name ({want}) to approve." if want else "Type your full name to approve.")
        now = timezone.now()
        approved_hosts, approved_start, approved_end = [], None, None
        if approve:
            names = [h.get("name") for h in batch.hosts or []]
            chosen = names if hosts is None else [str(h).strip() for h in hosts]
            picked = []
            for c in chosen:
                if c and c not in picked:
                    picked.append(c)
            if not picked:
                raise ApprovalError("Tick at least one computer to approve.")
            if any(c not in names for c in picked):
                raise ApprovalError("One of those computers is not on this request. Ask us for a new one.")
            approved_hosts = [n for n in names if n in picked]
            if when is not None:
                if timezone.is_naive(when):
                    when = timezone.make_aware(when)
                if when <= now:
                    raise ApprovalError("Pick a time in the future — that one has already passed.")
                approved_start = when
            else:
                approved_start = batch.window_start  # None -> as soon as it's approved
            if approved_start and batch.window_start and batch.window_end:
                approved_end = approved_start + (batch.window_end - batch.window_start)
        batch.status = PatchBatch.Status.APPROVED if approve else PatchBatch.Status.DECLINED
        batch.decided_at, batch.decided_by, batch.decided_via = now, user, via
        batch.decided_name = " ".join((typed_name or "").split())[:200] if approve else ""
        batch.decided_ip = None
        if request is not None:
            from .login_codes import client_ip
            batch.decided_ip = client_ip(request)
        batch.decision_note = (note or "").strip()[:2000]
        batch.approved_hosts = approved_hosts
        batch.approved_start, batch.approved_end = approved_start, approved_end
        if approve:
            batch.approved_hash = batch.content_hash
        batch.save()
        batch.links.filter(revoked_at__isnull=True).update(revoked_at=now)
        verb = "approved" if approve else "declined"
        scope = ""
        if approve:
            scope = (f" Computers: {', '.join(approved_hosts)} ({len(approved_hosts)} of {batch.host_count})."
                     f"{f' Install at {_when(approved_start)}.' if approved_start else ' Install as soon as possible.'}")
        _note(batch, f"{batch.reference} {verb} by {user.get_full_name() or user.email} via "
                     f"{'email link' if via == 'email_link' else 'portal'} at {_when(now)}"
                     f"{f' from {batch.decided_ip}' if batch.decided_ip else ''}."
                     f"{scope}"
                     f"{f' Note: {batch.decision_note}' if batch.decision_note else ''}"
                     f"{f' Approved hash {batch.approved_hash[:12]}.' if approve else ''}")
        audit(request, f"approval_{verb}", user=user, client=batch.client, batch=batch.pk, via=via,
              content_hash=batch.content_hash, typed_name=batch.decided_name,
              approved_hosts=approved_hosts, approved_start=_utc_iso(approved_start))
        transaction.on_commit(lambda: _notify_decision(batch))
    return batch


def _utc_iso(dt):
    return timezone.localtime(dt).replace(microsecond=0).isoformat() if dt else None


def _notify_decision(batch):
    site = SiteSettings.load()
    to = {u.email for u in approvers_for(batch.client)}
    if batch.decided_by and batch.decided_by.email:
        to.add(batch.decided_by.email)
    staff = {batch.sent_by.email} if batch.sent_by and batch.sent_by.email else set()
    if site.support_email:
        staff.add(site.support_email)
    ctx = {"site": site, "batch": batch, "approved": batch.status == PatchBatch.Status.APPROVED}
    subject = f"{batch.reference} {'approved' if ctx['approved'] else 'declined'}: updates for {batch.client.name}"
    if to:
        _send(subject, "approval_decided", ctx, sorted(to))
    if staff - to:
        _send(subject, "approval_decided", {**ctx, "for_staff": True}, sorted(staff - to))


def record_result(batch: PatchBatch, status: str, content_hash: str, note=""):
    """Installer reports back. Only for approved batches whose hash matches what was approved."""
    allowed = {"applied": PatchBatch.Status.APPLIED, "verified": PatchBatch.Status.VERIFIED,
               "failed": PatchBatch.Status.FAILED}
    if status not in allowed:
        raise ApprovalError("status must be applied, verified or failed.")
    if batch.status not in (PatchBatch.Status.APPROVED, PatchBatch.Status.APPLIED):
        raise ApprovalError(f"Batch is {batch.status}; results can only be reported for approved batches.")
    if not batch.approved_hash or content_hash != batch.approved_hash:
        raise ApprovalError("content_hash doesn't match the approved content. Don't install; ask for a new approval.")
    batch.status = allowed[status]
    batch.result_at = timezone.now()
    batch.result_note = (note or "")[:4000]
    batch.save(update_fields=["status", "result_at", "result_note", "updated_at"])
    _note(batch, f"{batch.reference} reported {batch.get_status_display().lower()}."
                 f"{f' {batch.result_note}' if batch.result_note else ''}")
    audit(None, f"approval_result_{status}", client=batch.client, batch=batch.pk)
    return batch
