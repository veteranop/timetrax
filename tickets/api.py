"""n8n / Hermes webhook API for TimeTrax — ticket CRUD over plain JSON.

No DRF dependency. Auth via shared API key in Authorization header.
Supports everything n8n needs to auto-create/close/comment on tickets.
"""

import hmac
import json
import os

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .models import AuditEvent, Client, Comment, Item, User


# ── Auth ────────────────────────────────────────────────────────────────────



def _auth_ok(request) -> bool:
    """Bearer token in Authorization header matches TIMETRAX_API_KEY."""
    key = os.environ.get("TIMETRAX_API_KEY", "")  # read per request, not frozen at import
    if not key:
        return False
    auth = request.headers.get("Authorization", "")
    # Constant-time compare so the key can't be recovered by timing responses.
    return hmac.compare_digest(auth.encode(), f"Bearer {key}".encode())


def _unauthorized():
    return JsonResponse({"error": "Unauthorized — set TIMETRAX_API_KEY env var and send Bearer token"}, status=401)


# ── Helpers ─────────────────────────────────────────────────────────────────

def _item_json(item: Item) -> dict:
    return {
        "id": item.id,
        "ticket_number": item.ticket_number,
        "title": item.title,
        "description": item.description,
        "status": item.status,
        "priority": item.priority,
        "client": {"id": item.client_id, "name": item.client.name},
        "assignee": item.assignee.username if item.assignee else None,
        "created_by": item.created_by.username if item.created_by else None,
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
        "closed_at": item.closed_at.isoformat() if item.closed_at else None,
        "total_hours": float(item.total_hours),
    }


def _client_json(client: Client) -> dict:
    return {
        "id": client.id,
        "name": client.name,
        "billing_mode": client.billing_mode,
        "contact_name": client.contact_name,
        "contact_email": client.contact_email,
    }


def _comment_json(comment: Comment) -> dict:
    return {
        "id": comment.id,
        "body": comment.body,
        "source": comment.source,
        "author": comment.author.username if comment.author else None,
        "created_at": comment.created_at.isoformat(),
    }


# ── Endpoints ───────────────────────────────────────────────────────────────


@csrf_exempt
@require_http_methods(["GET", "POST"])
def tickets(request):
    """GET /api/tickets/ — list tickets (filter: ?status=open&client_id=1)
    POST /api/tickets/ — create a ticket"""
    if not _auth_ok(request):
        return _unauthorized()

    if request.method == "GET":
        items = Item.objects.select_related("client", "assignee").all()
        status = request.GET.get("status")
        if status:
            items = items.filter(status=status)
        client_id = request.GET.get("client_id")
        if client_id:
            items = items.filter(client_id=client_id)
        priority = request.GET.get("priority")
        if priority:
            items = items.filter(priority=priority.upper())
        # Pagination (2026-12-19): this used to be a hard [:100] slice, which
        # silently hid 109 of 209 open tickets from API callers. Default limit
        # is now 500 (max 2000) and callers can page with ?limit=&offset=.
        try:
            limit = int(request.GET.get("limit", 500))
        except (TypeError, ValueError):
            limit = 500
        limit = max(1, min(limit, 2000))
        try:
            offset = int(request.GET.get("offset", 0))
        except (TypeError, ValueError):
            offset = 0
        offset = max(0, offset)
        total = items.count()
        page = items[offset:offset + limit]
        return JsonResponse({
            "tickets": [_item_json(i) for i in page],
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(page) < total,
        })

    # POST — create ticket
    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    client = Client.objects.filter(id=body.get("client_id")).first()
    if not client:
        return JsonResponse({"error": "client_id is required and must exist"}, status=400)

    assignee = None
    if body.get("assignee"):
        assignee = User.objects.filter(username=body["assignee"]).first()

    created_by = None
    if body.get("created_by"):
        created_by = User.objects.filter(username=body["created_by"]).first()

    item = Item.objects.create(
        client=client,
        title=body.get("title", ""),
        description=body.get("description", ""),
        priority=body.get("priority", "M"),
        status=body.get("status", "open"),
        assignee=assignee,
        created_by=created_by,
    )
    return JsonResponse(_item_json(item), status=201)


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
def ticket_detail(request, pk):
    """GET /api/tickets/<id>/ — get ticket
    PATCH /api/tickets/<id>/ — update (close, reassign, change priority)"""
    if not _auth_ok(request):
        return _unauthorized()

    try:
        item = Item.objects.select_related("client", "assignee").get(pk=pk)
    except Item.DoesNotExist:
        return JsonResponse({"error": "Ticket not found"}, status=404)

    if request.method == "GET":
        return JsonResponse(_item_json(item))

    # PATCH
    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if "title" in body:
        item.title = body["title"]
    if "description" in body:
        item.description = body["description"]
    if "priority" in body:
        item.priority = body["priority"].upper()
    if "status" in body:
        if body["status"] == "closed" and item.status != "closed":
            item.close()
        elif body["status"] == "open" and item.status != "open":
            item.reopen()
        else:
            item.status = body["status"]
    if "assignee" in body:
        item.assignee = User.objects.filter(username=body["assignee"]).first()
    if "client_id" in body:
        target = Client.objects.filter(id=body["client_id"]).first()
        if not target:
            return JsonResponse({"error": "client_id must exist"}, status=400)
        if target.pk != item.client_id:
            AuditEvent.objects.create(
                action="ticket_reassigned", client=target,
                detail={"item_id": item.id, "ticket_number": item.ticket_number,
                        "from_client": item.client_id, "to_client": target.id, "via": "api"},
            )
            item.client = target
    item.save()
    return JsonResponse(_item_json(item))


@csrf_exempt
@require_http_methods(["GET", "POST"])
def add_comment(request, pk):
    """GET /api/tickets/<id>/comments/ — list comments (new, resolves API gap)
    POST /api/tickets/<id>/comments/ — add a comment (Hermes logs here)"""
    if not _auth_ok(request):
        return _unauthorized()

    try:
        item = Item.objects.get(pk=pk)
    except Item.DoesNotExist:
        return JsonResponse({"error": "Ticket not found"}, status=404)

    if request.method == "GET":
        comments = Comment.objects.filter(item=item).order_by("created_at")
        return JsonResponse({"comments": [_comment_json(c) for c in comments]})

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    author = None
    if body.get("author"):
        author = User.objects.filter(username=body["author"]).first()

    comment = Comment.objects.create(
        item=item,
        author=author,
        body=body.get("body", ""),
        source=body.get("source", "hermes"),
    )
    return JsonResponse(_comment_json(comment), status=201)


@csrf_exempt
@require_http_methods(["GET"])
def clients(request):
    """GET /api/clients/ — list all clients"""
    if not _auth_ok(request):
        return _unauthorized()
    return JsonResponse({"clients": [_client_json(c) for c in Client.objects.all()]})
