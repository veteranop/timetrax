"""Reporting queries. Everything starts from Item.objects.for_user(user), so a report
can never include another tenant's tickets."""

import statistics
from decimal import Decimal

from django.db.models import Count, Q, Sum

from .models import Client, Item, WorkNote


def build(user, start, end, client_id=None):
    """Numbers for one period (inclusive dates). Hours/amounts are left out for clients."""
    scope = Item.objects.for_user(user)
    if client_id:
        scope = scope.filter(client_id=client_id)
    show_time = not user.is_client_user

    opened = scope.filter(created_at__date__gte=start, created_at__date__lte=end)
    closed = scope.filter(closed_at__date__gte=start, closed_at__date__lte=end)

    durations = [
        (t.closed_at - t.created_at).total_seconds() / 3600
        for t in closed.only("created_at", "closed_at")
    ]
    median_close_h = statistics.median(durations) if durations else None

    by_priority = {p: 0 for p, _ in Item.Priority.choices}
    for row in opened.values("priority").annotate(n=Count("id")):
        by_priority[row["priority"]] = row["n"]

    report = {
        "opened": opened.count(),
        "closed": closed.count(),
        "open_now": scope.filter(status=Item.Status.OPEN).count(),
        "median_close_h": median_close_h,
        "by_priority": [(label, code, by_priority[code]) for code, label in Item.Priority.choices],
        "closed_tickets": closed.select_related("client").order_by("-closed_at")[:50],
        "show_time": show_time,
    }

    if show_time:
        notes = WorkNote.objects.filter(item__in=scope, created_at__date__gte=start, created_at__date__lte=end)
        report["hours"] = notes.aggregate(h=Sum("hours"))["h"] or Decimal("0")
        if user.is_operator:
            report["clients"] = _per_client(scope, start, end)
    return report


def _per_client(scope, start, end):
    rows = []
    clients = Client.objects.filter(pk__in=scope.values("client_id")).annotate(
        opened=Count("items", filter=Q(items__created_at__date__gte=start, items__created_at__date__lte=end), distinct=True),
        closed=Count("items", filter=Q(items__closed_at__date__gte=start, items__closed_at__date__lte=end), distinct=True),
        open_now=Count("items", filter=Q(items__status=Item.Status.OPEN), distinct=True),
    )
    for c in clients:
        hours = WorkNote.objects.filter(
            item__client=c, created_at__date__gte=start, created_at__date__lte=end
        ).aggregate(h=Sum("hours"))["h"] or Decimal("0")
        hourly = c.billing_mode == Client.BillingMode.HOURLY and c.hourly_rate
        rows.append({
            "client": c, "opened": c.opened, "closed": c.closed, "open_now": c.open_now,
            "hours": hours, "amount": (hours * c.hourly_rate).quantize(Decimal("0.01")) if hourly else None,
        })
    return rows


def export_rows(user, start, end, client_id=None):
    """Tickets touched in the period (opened or closed), as CSV rows."""
    scope = Item.objects.for_user(user).select_related("client", "assignee")
    if client_id:
        scope = scope.filter(client_id=client_id)
    tickets = scope.filter(
        Q(created_at__date__gte=start, created_at__date__lte=end)
        | Q(closed_at__date__gte=start, closed_at__date__lte=end)
    ).order_by("created_at")
    show_time = not user.is_client_user
    header = ["ticket", "title", "customer", "priority", "status", "opened", "closed"]
    if show_time:
        header += ["hours_total"]
    yield header
    for t in tickets:
        row = [t.ticket_number, t.title, t.client.name, t.get_priority_display(), t.get_status_display(),
               t.created_at.strftime("%Y-%m-%d %H:%M"), t.closed_at.strftime("%Y-%m-%d %H:%M") if t.closed_at else ""]
        if show_time:
            row.append(str(t.total_hours))
        yield row


def client_report(client, start, end, show_hours=False):
    """A monthly service report for one client, written for the client to read.

    Only human-facing facts: what was asked, what got done, how fast, what's still open.
    No internal notes, agent comments or billing details. Hours only if enabled.
    """
    scope = Item.objects.filter(client=client)
    opened = scope.filter(created_at__date__gte=start, created_at__date__lte=end)
    closed = scope.filter(closed_at__date__gte=start, closed_at__date__lte=end).order_by("closed_at")
    still_open = scope.filter(status=Item.Status.OPEN).order_by("-priority", "created_at")

    durations = [(t.closed_at - t.created_at).total_seconds() / 3600 for t in closed]
    by_priority = {p: 0 for p, _ in Item.Priority.choices}
    for row in opened.values("priority").annotate(n=Count("id")):
        by_priority[row["priority"]] = row["n"]

    report = {
        "client": client,
        "opened": opened.count(),
        "resolved": len(durations),
        "open_now": still_open.count(),
        "median_resolve_h": statistics.median(durations) if durations else None,
        "high_resolved": closed.filter(priority=Item.Priority.HIGH).count(),
        "by_priority": [(label, code, by_priority[code]) for code, label in Item.Priority.choices],
        "resolved_tickets": list(closed),
        "open_tickets": list(still_open[:25]),
        "show_hours": show_hours,
    }
    if show_hours:
        report["hours"] = WorkNote.objects.filter(
            item__client=client, created_at__date__gte=start, created_at__date__lte=end
        ).aggregate(h=Sum("hours"))["h"] or Decimal("0")
    return report
