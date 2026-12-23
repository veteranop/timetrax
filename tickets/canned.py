"""Canned reports: fixed, database-only reports with no AI involved.

Each report is a function that takes (user, params) and returns columns + rows. Every
report starts from Item.objects.for_user(user), so tenant scoping is the same as the rest
of the app. Reports marked operator_only return nothing for anyone else.

The same registry backs the web pages (/reports/canned/<slug>/), the CSV downloads and
the REST API (/api/v1/reports/<slug>/), so the three can never disagree.
"""

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable

from django.db.models import Max, Sum
from django.utils import timezone

from .models import Client, Item, WorkNote


class ReportError(ValueError):
    """Bad report parameter (shown to the user / returned as a 400)."""


@dataclass
class Report:
    slug: str
    title: str
    description: str
    run: Callable
    operator_only: bool = False
    params: dict = field(default_factory=dict)  # name -> (type, default, help)


REGISTRY: "OrderedDict[str, Report]" = OrderedDict()


def register(slug, title, description, operator_only=False, params=None):
    def deco(fn):
        REGISTRY[slug] = Report(slug, title, description, fn, operator_only, params or {})
        return fn
    return deco


def available(user):
    return [r for r in REGISTRY.values() if user.is_operator or not r.operator_only]


def get(slug, user):
    rep = REGISTRY.get(slug)
    if rep is None or (rep.operator_only and not user.is_operator):
        return None
    return rep


def parse_params(rep, raw):
    """Validate query params against the report's declared params."""
    out = {}
    for name, (kind, default, _help) in rep.params.items():
        value = raw.get(name, default)
        if kind is int:
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ReportError(f"{name} must be a whole number")
            if not 1 <= value <= 3650:
                raise ReportError(f"{name} must be between 1 and 3650")
        out[name] = value
    return out


def execute(rep, user, raw_params=None):
    params = parse_params(rep, raw_params or {})
    columns, rows = rep.run(user, **params)
    return {"slug": rep.slug, "title": rep.title, "params": params,
            "columns": columns, "rows": rows, "generated_at": timezone.now().isoformat()}



# ── clickable ticket cells ───────────────────────────────────────────────────

TICKET_COLUMNS = {"ticket", "ticket #", "ticket number"}


def display_rows(user, result):
    """Rows for the HTML pages: any ticket-number cell carries the ticket's pk so the
    template can link straight to the ticket (the CSV/API still get plain strings).

    Only tickets the user may see (Item.objects.for_user) get a link, so a client
    never gets a link to another tenant's ticket even by number.
    """
    columns = result["columns"]
    idx = [i for i, c in enumerate(columns) if str(c).strip().lower() in TICKET_COLUMNS]
    pk_by_number = {}
    if idx:
        nums = {str(row[i]) for row in result["rows"] for i in idx if i < len(row)}
        for it in (Item.objects.for_user(user).filter(ticket_number__in=nums)
                   .only("pk", "ticket_number")):
            pk_by_number[it.ticket_number] = it.pk
    out = []
    for row in result["rows"]:
        cells = []
        for i, value in enumerate(row):
            pk = pk_by_number.get(str(value)) if i in idx else None
            cells.append({"value": value, "pk": pk})
        out.append(cells)
    return out

# ── helpers ──────────────────────────────────────────────────────────────────

def _days_since(dt):
    return (timezone.now() - dt).days if dt else None


def _month_starts(n):
    today = timezone.localdate().replace(day=1)
    months = []
    y, m = today.year, today.month
    for _ in range(n):
        months.append(date(y, m, 1))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return list(reversed(months))


def _month_end(d):
    nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


def _hours(qs):
    return qs.aggregate(h=Sum("hours"))["h"] or Decimal("0")


# ── reports ──────────────────────────────────────────────────────────────────


@register(
    "closed", "Closed tickets",
    "Tickets closed in the last N days, newest first. Click a ticket number to open it.",
    params={"days": (int, 30, "Look back this many days")},
)
def closed_tickets(user, days):
    since = timezone.now() - timedelta(days=days)
    qs = (Item.objects.for_user(user).filter(closed_at__gte=since)
          .select_related("client", "assignee").order_by("-closed_at"))
    rows = []
    for t in qs:
        rows.append([
            t.ticket_number, t.title, t.client.name, t.get_priority_display(),
            timezone.localtime(t.created_at).strftime("%Y-%m-%d"),
            timezone.localtime(t.closed_at).strftime("%Y-%m-%d"),
            str(t.total_hours),
        ])
    return ["Ticket", "Title", "Customer", "Priority", "Opened", "Closed", "Hours"], rows

@register(
    "open-aging", "Open ticket aging",
    "Every open ticket with how long it has been open, oldest first, grouped into age bands.",
)
def open_aging(user):
    bands = [(2, "0-2 days"), (7, "3-7 days"), (30, "8-30 days"), (90, "31-90 days"), (10**6, "Over 90 days")]
    rows = []
    for t in Item.objects.for_user(user).filter(status=Item.Status.OPEN).select_related("client").order_by("created_at"):
        age = _days_since(t.created_at)
        band = next(label for limit, label in bands if age <= limit)
        rows.append([t.ticket_number, t.title, t.client.name, t.get_priority_display(), age, band])
    return ["Ticket", "Title", "Customer", "Priority", "Days open", "Age band"], rows


@register(
    "stale", "Stale open tickets",
    "Open tickets with no update for a while. Good for a weekly sweep.",
    params={"days": (int, 14, "No activity for at least this many days")},
)
def stale(user, days):
    cutoff = timezone.now() - timedelta(days=days)
    qs = (Item.objects.for_user(user).filter(status=Item.Status.OPEN, updated_at__lt=cutoff)
          .select_related("client", "assignee").order_by("updated_at"))
    rows = [[t.ticket_number, t.title, t.client.name, t.get_priority_display(),
             str(t.assignee) if t.assignee else "Unassigned", _days_since(t.updated_at)] for t in qs]
    return ["Ticket", "Title", "Customer", "Priority", "Assignee", "Days since update"], rows


@register(
    "high-priority", "High-priority tickets",
    "High-priority tickets opened in the period, with how long each took to close.",
    params={"days": (int, 90, "Look back this many days")},
)
def high_priority(user, days):
    since = timezone.now() - timedelta(days=days)
    qs = (Item.objects.for_user(user).filter(priority=Item.Priority.HIGH, created_at__gte=since)
          .select_related("client").order_by("-created_at"))
    rows = []
    for t in qs:
        hours_to_close = round((t.closed_at - t.created_at).total_seconds() / 3600, 1) if t.closed_at else None
        rows.append([t.ticket_number, t.title, t.client.name, t.get_status_display(),
                     timezone.localtime(t.created_at).strftime("%Y-%m-%d"),
                     hours_to_close if hours_to_close is not None else "Still open"])
    return ["Ticket", "Title", "Customer", "Status", "Opened", "Hours to close"], rows


@register(
    "hours-by-client", "Hours by customer, by month",
    "Hours logged per customer for recent months, with billable amounts for hourly customers.",
    operator_only=True,
    params={"months": (int, 6, "Number of months, ending with this month")},
)
def hours_by_client(user, months):
    if months > 24:
        raise ReportError("months must be 24 or fewer")
    starts = _month_starts(months)
    columns = ["Customer", "Billing"] + [d.strftime("%b %Y") for d in starts] + ["Total hours", "Billable"]
    rows = []
    for c in Client.objects.order_by("name"):
        per = [_hours(WorkNote.objects.filter(item__client=c, created_at__date__gte=s,
                                              created_at__date__lte=_month_end(s))) for s in starts]
        total = sum(per, Decimal("0"))
        if not total:
            continue
        billable = (total * c.hourly_rate).quantize(Decimal("0.01")) \
            if c.billing_mode == Client.BillingMode.HOURLY and c.hourly_rate else ""
        rows.append([c.name, c.get_billing_mode_display()] + [str(h) for h in per] + [str(total), str(billable)])
    return columns, rows


@register(
    "unbilled", "Unbilled hourly work",
    "Work notes for hourly customers that haven't been put on an invoice yet.",
    operator_only=True,
)
def unbilled(user):
    qs = (WorkNote.objects.filter(invoice__isnull=True, item__client__billing_mode=Client.BillingMode.HOURLY, hours__gt=0)
          .select_related("item__client", "author").order_by("item__client__name", "created_at"))
    rows = []
    for w in qs:
        rate = w.item.client.hourly_rate
        rows.append([w.item.client.name, w.item.ticket_number, timezone.localtime(w.created_at).strftime("%Y-%m-%d"),
                     str(w.author) if w.author else "", str(w.hours),
                     str((w.hours * rate).quantize(Decimal("0.01"))) if rate else "No rate set",
                     (w.body or "")[:120]])
    return ["Customer", "Ticket", "Date", "By", "Hours", "Amount", "Note"], rows


@register(
    "hours-by-person", "Hours by person, by month",
    "Hours each person logged for recent months.",
    operator_only=True,
    params={"months": (int, 3, "Number of months, ending with this month")},
)
def hours_by_person(user, months):
    if months > 24:
        raise ReportError("months must be 24 or fewer")
    starts = _month_starts(months)
    columns = ["Person"] + [d.strftime("%b %Y") for d in starts] + ["Total"]
    people = (WorkNote.objects.filter(created_at__date__gte=starts[0]).values("author")
              .annotate(last=Max("created_at")).order_by("author"))
    from .models import User
    rows = []
    for p in people:
        who = User.objects.filter(pk=p["author"]).first()
        per = [_hours(WorkNote.objects.filter(author_id=p["author"], created_at__date__gte=s,
                                              created_at__date__lte=_month_end(s))) for s in starts]
        rows.append([str(who) if who else "Unknown"] + [str(h) for h in per] + [str(sum(per, Decimal("0")))])
    return columns, rows
