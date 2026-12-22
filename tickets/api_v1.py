"""TimeTrax REST API, version 1.

Conventions (also in docs/API.md and the OpenAPI document at /api/v1/openapi.json):

- Auth: ``Authorization: Bearer <TIMETRAX_API_KEY>`` on every request except the index
  and the OpenAPI document. The key is an integration credential with operator access.
- JSON in, JSON out. Lists return ``{"data": [...], "meta": {"total", "limit", "offset"}}``;
  single objects return ``{"data": {...}}``.
- Errors always return ``{"error": {"code": "...", "message": "...", "fields": {...}}}``
  with a matching HTTP status (400, 401, 404, 405).
- Timestamps are ISO 8601 with offset. Priorities are ``H``/``M``/``L``.

No DRF dependency on purpose: the surface is small and this keeps the app light.
"""

import hmac
import json
import os
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import canned
from .models import AuditEvent, Client, Comment, Item, PatchBatch, User, WorkNote

API_VERSION = "1.0.0"
MAX_LIMIT = 200


class ApiPrincipal:
    """Who the API key acts as: a trusted integration with operator-level scope."""
    is_authenticated = True
    is_operator = True
    is_client_user = False
    is_superuser = False
    role = User.Role.OPERATOR
    client_id = None


class ApiError(Exception):
    def __init__(self, status, code, message, fields=None):
        super().__init__(message)
        self.status, self.code, self.message, self.fields = status, code, message, fields or {}


def _error(status, code, message, fields=None):
    body = {"error": {"code": code, "message": message}}
    if fields:
        body["error"]["fields"] = fields
    return JsonResponse(body, status=status)


def _key_ok(request):
    key = os.environ.get("TIMETRAX_API_KEY", "")
    if not key:
        return False
    return hmac.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {key}".encode())


def endpoint(*methods, auth=True):
    """Method check, auth, JSON body parsing and uniform error handling."""
    def deco(fn):
        @csrf_exempt
        @wraps(fn)
        def wrapper(request, *args, **kwargs):
            if request.method not in methods:
                resp = _error(405, "method_not_allowed", f"Use {', '.join(methods)}.")
                resp["Allow"] = ", ".join(methods)
                return resp
            if auth and not _key_ok(request):
                return _error(401, "unauthorized", "Send 'Authorization: Bearer <TIMETRAX_API_KEY>'.")
            request.principal = ApiPrincipal()
            request.json = {}
            if request.method in ("POST", "PATCH"):
                try:
                    request.json = json.loads(request.body or b"{}")
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return _error(400, "invalid_json", "Request body must be valid JSON.")
                if not isinstance(request.json, dict):
                    return _error(400, "invalid_json", "Request body must be a JSON object.")
            try:
                return fn(request, *args, **kwargs)
            except ApiError as e:
                return _error(e.status, e.code, e.message, e.fields)
        return wrapper
    return deco


# ── serializers ──────────────────────────────────────────────────────────────

def _iso(dt):
    return dt.isoformat() if dt else None


def ticket_json(t):
    return {
        "id": t.id,
        "ticket_number": t.ticket_number,
        "title": t.title,
        "description": t.description,
        "status": t.status,
        "priority": t.priority,
        "client": {"id": t.client_id, "name": t.client.name},
        "assignee": t.assignee.username if t.assignee else None,
        "created_by": t.created_by.username if t.created_by else None,
        "created_at": _iso(t.created_at),
        "updated_at": _iso(t.updated_at),
        "closed_at": _iso(t.closed_at),
        "total_hours": f"{t.total_hours:.2f}",
        "url": f"/ticket/{t.id}/",
    }


def comment_json(c):
    return {"id": c.id, "ticket_id": c.item_id, "body": c.body, "source": c.source,
            "author": c.author.username if c.author else None, "created_at": _iso(c.created_at)}


def worknote_json(w):
    return {"id": w.id, "ticket_id": w.item_id, "body": w.body, "hours": f"{w.hours:.2f}",
            "author": w.author.username if w.author else None, "invoiced": w.invoice_id is not None,
            "created_at": _iso(w.created_at)}


def client_json(c):
    return {"id": c.id, "name": c.name, "billing_mode": c.billing_mode,
            "contact_name": c.contact_name, "contact_email": c.contact_email}


# ── helpers ──────────────────────────────────────────────────────────────────

def _page(request, qs, serialize):
    try:
        limit = min(max(int(request.GET.get("limit", 50)), 1), MAX_LIMIT)
        offset = max(int(request.GET.get("offset", 0)), 0)
    except ValueError:
        raise ApiError(400, "invalid_parameter", "limit and offset must be whole numbers.")
    total = qs.count()
    return JsonResponse({"data": [serialize(o) for o in qs[offset:offset + limit]],
                         "meta": {"total": total, "limit": limit, "offset": offset}})


def _get_ticket(pk):
    t = Item.objects.select_related("client", "assignee", "created_by").filter(pk=pk).first()
    if not t:
        raise ApiError(404, "not_found", f"Ticket {pk} not found.")
    return t


def _user(username, field):
    if username in (None, ""):
        return None
    u = User.objects.filter(username=username).first()
    if not u:
        raise ApiError(400, "validation_error", "Unknown user.", {field: f"No user named '{username}'."})
    return u


def _priority(value, field="priority"):
    p = str(value).upper()
    if p not in Item.Priority.values:
        raise ApiError(400, "validation_error", "Invalid priority.", {field: "Use H, M or L."})
    return p


# ── endpoints ────────────────────────────────────────────────────────────────

@endpoint("GET", auth=False)
def index(request):
    return JsonResponse({"data": {
        "name": "TimeTrax API", "version": API_VERSION,
        "docs": "/api/v1/openapi.json",
        "endpoints": ["/api/v1/tickets/", "/api/v1/tickets/{id}/", "/api/v1/tickets/{id}/comments/",
                      "/api/v1/tickets/{id}/worklog/", "/api/v1/clients/", "/api/v1/clients/{id}/",
                      "/api/v1/reports/", "/api/v1/reports/{slug}/", "/api/v1/patch-batches/",
                      "/api/v1/patch-batches/{id}/", "/api/v1/patch-batches/{id}/result/"],
    }})


@endpoint("GET", auth=False)
def openapi(request):
    from .openapi import spec
    return JsonResponse(spec())


@endpoint("GET", "POST")
def tickets(request):
    if request.method == "GET":
        qs = Item.objects.select_related("client", "assignee", "created_by").order_by("-updated_at")
        g = request.GET
        if g.get("status"):
            if g["status"] not in Item.Status.values:
                raise ApiError(400, "invalid_parameter", "status must be open or closed.")
            qs = qs.filter(status=g["status"])
        if g.get("priority"):
            qs = qs.filter(priority=_priority(g["priority"]))
        if g.get("client_id"):
            qs = qs.filter(client_id=g["client_id"])
        if g.get("assignee"):
            qs = qs.filter(assignee__username=g["assignee"])
        if g.get("q"):
            qs = qs.filter(Q(title__icontains=g["q"]) | Q(ticket_number__iexact=g["q"]) | Q(description__icontains=g["q"]))
        if g.get("updated_since"):
            try:
                since = datetime.fromisoformat(g["updated_since"].replace("Z", "+00:00"))
            except ValueError:
                raise ApiError(400, "invalid_parameter", "updated_since must be an ISO 8601 timestamp.")
            if timezone.is_naive(since):
                since = timezone.make_aware(since)
            qs = qs.filter(updated_at__gte=since)
        return _page(request, qs, ticket_json)

    b = request.json
    errors = {}
    if not str(b.get("title", "")).strip():
        errors["title"] = "Required."
    client = Client.objects.filter(pk=b.get("client_id")).first() if str(b.get("client_id", "")).isdigit() else None
    if not client:
        errors["client_id"] = "Required, and must be an existing client id."
    if errors:
        raise ApiError(400, "validation_error", "Fix the listed fields.", errors)
    item = Item.objects.create(
        client=client, title=b["title"].strip(), description=b.get("description", ""),
        priority=_priority(b.get("priority", "M")),
        assignee=_user(b.get("assignee"), "assignee"), created_by=_user(b.get("created_by"), "created_by"),
    )
    return JsonResponse({"data": ticket_json(_get_ticket(item.pk))}, status=201)


@endpoint("GET", "PATCH")
def ticket_detail(request, pk):
    t = _get_ticket(pk)
    if request.method == "GET":
        return JsonResponse({"data": ticket_json(t)})
    b = request.json
    allowed = {"title", "description", "priority", "status", "assignee", "client_id"}
    unknown = set(b) - allowed
    if unknown:
        raise ApiError(400, "validation_error", "Unknown fields.", {k: "Not editable." for k in unknown})
    if "client_id" in b:
        client = (Client.objects.filter(pk=b["client_id"]).first()
                  if str(b["client_id"]).isdigit() else None)
        if not client:
            raise ApiError(400, "validation_error", "Invalid client.",
                           {"client_id": "Must be an existing client id."})
        if client.pk != t.client_id:
            AuditEvent.objects.create(
                action="ticket_reassigned", client=client,
                detail={"item_id": t.id, "ticket_number": t.ticket_number,
                        "from_client": t.client_id, "to_client": client.pk, "via": "api_v1"},
            )
            t.client = client
    if "title" in b:
        if not str(b["title"]).strip():
            raise ApiError(400, "validation_error", "Invalid title.", {"title": "Can't be empty."})
        t.title = str(b["title"]).strip()
    if "description" in b:
        t.description = str(b["description"])
    if "priority" in b:
        t.priority = _priority(b["priority"])
    if "assignee" in b:
        t.assignee = _user(b["assignee"], "assignee")
    t.save()
    if "status" in b:
        if b["status"] == "closed" and t.status != Item.Status.CLOSED:
            t.close()
        elif b["status"] == "open" and t.status != Item.Status.OPEN:
            t.reopen()
        elif b["status"] not in Item.Status.values:
            raise ApiError(400, "validation_error", "Invalid status.", {"status": "Use open or closed."})
    return JsonResponse({"data": ticket_json(_get_ticket(pk))})


@endpoint("GET", "POST")
def ticket_comments(request, pk):
    t = _get_ticket(pk)
    if request.method == "GET":
        return _page(request, t.comments.select_related("author").order_by("created_at"), comment_json)
    b = request.json
    body = str(b.get("body", "")).strip()
    source = b.get("source", Comment.Source.HERMES)
    errors = {}
    if not body:
        errors["body"] = "Required."
    if source not in Comment.Source.values:
        errors["source"] = f"Use one of: {', '.join(Comment.Source.values)}."
    if errors:
        raise ApiError(400, "validation_error", "Fix the listed fields.", errors)
    c = Comment.objects.create(item=t, body=body, source=source, author=_user(b.get("author"), "author"))
    t.save(update_fields=["updated_at"])
    return JsonResponse({"data": comment_json(c)}, status=201)


@endpoint("GET", "POST")
def ticket_worklog(request, pk):
    t = _get_ticket(pk)
    if request.method == "GET":
        return _page(request, t.work_notes.select_related("author").order_by("created_at"), worknote_json)
    b = request.json
    try:
        hours = Decimal(str(b.get("hours", "")))
    except InvalidOperation:
        hours = None
    if hours is None or not (Decimal("0") <= hours <= Decimal("24")):
        raise ApiError(400, "validation_error", "Invalid hours.", {"hours": "A number from 0 to 24 (0.5 = 30 min)."})
    w = WorkNote.objects.create(item=t, hours=hours.quantize(Decimal("0.01")), body=str(b.get("body", "")),
                                author=_user(b.get("author"), "author"))
    t.save(update_fields=["updated_at"])
    return JsonResponse({"data": worknote_json(w)}, status=201)


@endpoint("GET")
def clients(request):
    return _page(request, Client.objects.order_by("name"), client_json)


@endpoint("GET")
def client_detail(request, pk):
    c = Client.objects.filter(pk=pk).first()
    if not c:
        raise ApiError(404, "not_found", f"Client {pk} not found.")
    return JsonResponse({"data": client_json(c)})


@endpoint("GET")
def report_list(request):
    return JsonResponse({"data": [
        {"slug": r.slug, "title": r.title, "description": r.description, "operator_only": r.operator_only,
         "params": {k: {"type": "integer", "default": d, "description": h} for k, (_t, d, h) in r.params.items()}}
        for r in canned.REGISTRY.values()
    ]})


@endpoint("GET")
def report_run(request, slug):
    rep = canned.get(slug, request.principal)
    if rep is None:
        raise ApiError(404, "not_found", f"No report named '{slug}'. See /api/v1/reports/.")
    try:
        return JsonResponse({"data": canned.execute(rep, request.principal, request.GET)})
    except canned.ReportError as e:
        raise ApiError(400, "invalid_parameter", str(e))



# ── patch batches ────────────────────────────────────────────────────────────
# Drafts in, results out. Sending for approval and approving happen only in the web app,
# by a person; this API can't do either.

def batch_json(b):
    return {
        "id": b.id, "reference": b.reference, "status": b.status,
        "client": {"id": b.client_id, "name": b.client.name},
        "ticket_number": b.item.ticket_number if b.item else None,
        "title": b.title, "summary": b.summary, "hosts": b.hosts,
        "window_start": _iso(b.window_start), "window_end": _iso(b.window_end),
        "external_ref": b.external_ref,
        "content_hash": b.content_hash or None, "approved_hash": b.approved_hash or None,
        "created_via": b.created_via, "created_at": _iso(b.created_at), "updated_at": _iso(b.updated_at),
        "sent_at": _iso(b.sent_at), "expires_at": _iso(b.expires_at),
        "decided_at": _iso(b.decided_at),
        "decided_by": (b.decided_by.get_full_name() or b.decided_by.email) if b.decided_by else None,
        "approved_hosts": b.approved_hosts or [], "approved_start": _iso(b.approved_start),
        "approved_end": _iso(b.approved_end),
        "decision_note": b.decision_note, "result_at": _iso(b.result_at), "result_note": b.result_note,
        "url": f"/approvals/{b.id}/",
    }


def _get_batch(pk):
    b = PatchBatch.objects.select_related("client", "item", "decided_by").filter(pk=pk).first()
    if not b:
        raise ApiError(404, "not_found", f"Patch batch {pk} not found.")
    return b.refresh_expiry()


def _when(value, field):
    if value in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(400, "validation_error", "Invalid timestamp.", {field: "ISO 8601 with offset."})
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


@endpoint("GET", "POST")
def patch_batches(request):
    from .approvals import validate_hosts
    if request.method == "GET":
        for b in PatchBatch.objects.filter(status=PatchBatch.Status.PENDING):
            b.refresh_expiry()
        qs = PatchBatch.objects.select_related("client", "item", "decided_by").order_by("-updated_at")
        g = request.GET
        if g.get("status"):
            if g["status"] not in PatchBatch.Status.values:
                raise ApiError(400, "invalid_parameter", f"status must be one of: {', '.join(PatchBatch.Status.values)}.")
            qs = qs.filter(status=g["status"])
        if g.get("client_id"):
            qs = qs.filter(client_id=g["client_id"])
        if g.get("external_ref"):
            qs = qs.filter(external_ref=g["external_ref"])
        if g.get("updated_since"):
            qs = qs.filter(updated_at__gte=_when(g["updated_since"], "updated_since"))
        return _page(request, qs, batch_json)

    b = request.json
    errors = {}
    client = Client.objects.filter(pk=b.get("client_id")).first() if str(b.get("client_id", "")).isdigit() else None
    if not client:
        errors["client_id"] = "Required, and must be an existing client id."
    if not str(b.get("title", "")).strip():
        errors["title"] = "Required."
    hosts, herr = validate_hosts(b.get("hosts"))
    if herr:
        errors["hosts"] = herr
    item = None
    if b.get("ticket_number"):
        item = Item.objects.filter(ticket_number=str(b["ticket_number"]).upper()).first()
        if not item or (client and item.client_id != client.pk):
            errors["ticket_number"] = "No ticket with that number for this client."
    try:
        start, end = _when(b.get("window_start"), "window_start"), _when(b.get("window_end"), "window_end")
    except ApiError as e:
        errors.update(e.fields)
        start = end = None
    if end and (not start or end <= start):
        errors["window_end"] = "Needs window_start, and must be after it."
    if errors:
        raise ApiError(400, "validation_error", "Fix the listed fields.", errors)
    batch = PatchBatch.objects.create(
        client=client, item=item, title=str(b["title"]).strip()[:200], summary=str(b.get("summary", ""))[:4000],
        hosts=hosts, window_start=start, window_end=end, external_ref=str(b.get("external_ref", ""))[:80],
        created_via="api",
    )
    return JsonResponse({"data": batch_json(_get_batch(batch.pk))}, status=201)


@endpoint("GET")
def patch_batch_detail(request, pk):
    return JsonResponse({"data": batch_json(_get_batch(pk))})


@endpoint("POST")
def patch_batch_result(request, pk):
    from .approvals import ApprovalError, record_result
    b = _get_batch(pk)
    try:
        record_result(b, str(request.json.get("status", "")), str(request.json.get("content_hash", "")),
                      str(request.json.get("note", "")))
    except ApprovalError as e:
        raise ApiError(409, "conflict", str(e))
    return JsonResponse({"data": batch_json(_get_batch(pk))})


@endpoint("POST")
def patch_batch_send(request, pk):
    """Send a draft batch to the client's approvers (the automation's autosend).

    The scanner/automation creates a draft and calls this; the email with the approval
    link goes to whoever can approve for that client. The approver still has to press
    Approve on the link - the API can neither approve nor decline.
    """
    from .approvals import ApprovalError, send_for_approval
    b = _get_batch(pk)
    try:
        recipients = send_for_approval(b, None, request)
    except ApprovalError as e:
        raise ApiError(409, "conflict", str(e))
    out = batch_json(_get_batch(pk))
    out["recipients"] = [u.email for u in recipients]
    return JsonResponse({"data": out})

