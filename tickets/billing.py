"""Stripe billing for TimeTrax.

Turns logged, billable hours into Stripe invoices. Design (decided 2026-07-14):

- **Monthly billing run:** gather an hourly client's unbilled hours for a period
  into ONE invoice.
- **Draft, operator reviews:** invoices are created as DRAFTS (``auto_advance=False``).
  Mark reviews in the Stripe dashboard and sends — nothing reaches a client unseen.
- **Retainers billed separately:** contract/retainer clients (e.g. Ascend) are a fixed
  recurring charge; their hours stay informational and are NOT invoiced per-hour here.

All calls are OUTBOUND HTTPS to Stripe — no webhooks/public URL needed, so this runs
fine on a local-only install. (Hearing back "invoice paid" would need webhooks later.)
"""

from collections import defaultdict
from decimal import Decimal

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import Sum

from .models import Client, Invoice, WorkNote, SiteSettings
from . import billing_rules as br


class BillingError(Exception):
    """A user-facing billing problem (show the message; don't 500)."""


# billing_rules.billability() verdicts. Only "billable" is invoiced; every other
# verdict is tracked-but-not-billed (StudioFire is free for the station forever,
# VENDOR TOOLING is VeteranOp's own cost, pre-signature work predates the SOW).
VERDICT_LABELS = {
    "billable": "Billable",
    "studiofire": "StudioFire (free forever)",
    "vendor_tooling": "Vendor tooling",
    "out_of_scope": "Out of scope / clock stopped",
    "pre_signature": "Pre-signature",
    "manual_nonbillable": "Marked non-billable",
}
BILLABLE = "billable"


def note_verdict(note) -> str:
    """One verdict for a worknote: the operator's per-ticket click, else billing_rules.

    Item.billing_override (set from the ticket page) wins over the automatic
    classification: "non_billable" parks a chatter ticket that took no action,
    "billable" bills a job the rules would otherwise exclude. Blank = rules.
    """
    override = getattr(note.item, "billing_override", "") or ""
    if override == "billable":
        return "billable"
    if override == "non_billable":
        return "manual_nonbillable"
    return br.billability(note.item.title, note.created_at, note.body, note.hours)


def classified_unbilled(client, period_start, period_end):
    """Unbilled notes for a period split into (billable, nonbillable).

    Each entry is (note, verdict). The invoice only ever bills the billable list —
    an hourly client must never be charged for StudioFire / vendor-tooling / pre-contract
    time (a naive "all hours x rate" draft billed $1,492.50 of StudioFire work to
    Drop-in Radio on 2026-12-22, which is what prompted this).
    """
    billable, nonbillable = [], []
    for n in unbilled_worknotes(client, period_start, period_end):
        v = note_verdict(n)
        (billable if v == BILLABLE else nonbillable).append((n, v))
    return billable, nonbillable


def _stripe():
    key = settings.STRIPE_SECRET_KEY
    if not key:
        raise BillingError(
            "No Stripe key configured. Add STRIPE_SECRET_KEY to your .env "
            "(copy .env.example), then restart the server."
        )
    stripe.api_key = key
    return stripe


def unbilled_worknotes(client, period_start, period_end):
    """Not-yet-invoiced worknotes for a client, logged within [start, end]."""
    return (
        WorkNote.objects
        .filter(
            item__client=client,
            invoice__isnull=True,
            created_at__date__gte=period_start,
            created_at__date__lte=period_end,
        )
        .select_related("item")
        .order_by("item__ticket_number", "created_at")
    )


def logged_hours(client, period_start, period_end):
    """Total hours logged for a client in a period, regardless of billing status.
    Used to show subscription/retainer clients' tracked (informational) time."""
    return (
        WorkNote.objects
        .filter(
            item__client=client,
            created_at__date__gte=period_start,
            created_at__date__lte=period_end,
        )
        .aggregate(t=Sum("hours"))["t"] or Decimal("0")
    )


def preview_client(client, period_start, period_end):
    """Dashboard summary for one client — hours + amount, no Stripe calls.

    Classification-aware: ``hours`` is everything unbilled, ``billable_hours`` is what
    the invoice would actually use, and the non-billable remainder is broken out by
    verdict so the operator can see WHY an hour is not being billed.
    """
    billable, nonbillable = classified_unbilled(client, period_start, period_end)
    all_notes = unbilled_worknotes(client, period_start, period_end)
    hours = all_notes.aggregate(t=Sum("hours"))["t"] or Decimal("0")
    billable_hours = sum((n.hours for n, _ in billable), Decimal("0"))
    skipped = {}
    for n, v in nonbillable:
        skipped.setdefault(v, {"label": VERDICT_LABELS.get(v, v), "hours": Decimal("0"), "count": 0})
        skipped[v]["hours"] += n.hours
        skipped[v]["count"] += 1
    rate = client.hourly_rate or Decimal("0")
    return {
        "client": client,
        "hours": hours,
        "billable_hours": billable_hours,
        "nonbillable_hours": hours - billable_hours,
        "skipped": skipped,
        "rate": rate,
        "amount": (billable_hours * rate).quantize(Decimal("0.01")),
        "note_count": all_notes.count(),
        "billable_count": len(billable),
        "has_rate": bool(client.hourly_rate),
    }


def _as_data(listing):
    """Stripe list results are dict-like OR objects — normalise to a plain list."""
    return listing.get("data") if isinstance(listing, dict) else listing.data


def _field(obj, key, default=None):
    """Read one field off a Stripe object OR a plain dict.

    stripe>=13 StripeObject has no ``.get()``: ``obj.get`` falls into
    ``__getattr__`` → ``__getitem__`` and raises ``AttributeError: get``
    (this broke create_draft_invoice after the Stripe SDK upgrade).
    """
    if isinstance(obj, dict):
        return obj.get(key, default)
    if hasattr(obj, "to_dict"):
        try:
            return (obj.to_dict() or {}).get(key, default)
        except Exception:
            pass
    try:
        return obj[key]
    except Exception:
        return getattr(obj, key, default)


def sync_client_to_stripe(client):
    """Bond a TimeTrax Client to a Stripe Customer and push its name/email.

    TimeTrax is the source of truth → Stripe mirrors it. Dedups carefully so a
    'marriage' never creates a duplicate customer: it reuses the customer behind
    a linked subscription, or an existing customer matched by email, before
    creating a new one. Returns an action string for reporting.
    """
    s = _stripe()

    # 1) Already linked → push current name/email to Stripe.
    if client.stripe_customer_id:
        s.Customer.modify(
            client.stripe_customer_id,
            name=client.name,
            email=client.contact_email or None,
        )
        return "updated"

    # 2) On a subscription but not linked → adopt THAT subscription's customer
    #    (creating a new one would orphan the subscription — e.g. Ascend).
    if client.stripe_subscription_id:
        sub = s.Subscription.retrieve(client.stripe_subscription_id)
        customer_id = sub.get("customer") if isinstance(sub, dict) else sub.customer
        if customer_id:
            client.stripe_customer_id = customer_id
            client.save(update_fields=["stripe_customer_id"])
            s.Customer.modify(customer_id, name=client.name, email=client.contact_email or None)
            return "linked via subscription"

    # 3) Match an existing customer by email before creating a fresh one.
    if client.contact_email:
        found = _as_data(s.Customer.list(email=client.contact_email, limit=1))
        if found:
            cust = found[0]
            customer_id = cust.id if hasattr(cust, "id") else cust["id"]
            client.stripe_customer_id = customer_id
            client.save(update_fields=["stripe_customer_id"])
            s.Customer.modify(customer_id, name=client.name)
            return "linked by email"

    # 4) No match → create a new customer.
    customer = s.Customer.create(
        name=client.name,
        email=client.contact_email or None,
        metadata={"timetrax_client_id": client.id},
    )
    client.stripe_customer_id = customer.id
    client.save(update_fields=["stripe_customer_id"])
    return "created"


def sync_all_clients():
    """Reconcile every client with Stripe (the manual re-sync). Returns
    ({action: count}, [errors])."""
    from collections import Counter

    _stripe()  # fail fast with a clean message if no key
    counts, errors = Counter(), []
    for c in Client.objects.all():
        try:
            counts[sync_client_to_stripe(c)] += 1
        except Exception as e:  # one bad client shouldn't abort the whole run
            errors.append(f"{c.name}: {e}")
    return dict(counts), errors


def get_or_create_customer(client):
    """Return the client's Stripe Customer id, bonding it (with dedup) on first use."""
    if not client.stripe_customer_id:
        sync_client_to_stripe(client)
    return client.stripe_customer_id


def create_draft_invoice(client, period_start, period_end, user=None):
    """Gather one client's unbilled hours in a period into a DRAFT Stripe invoice.

    Returns the local Invoice. Raises BillingError for anything the operator
    should just read and fix (no rate, no hours, wrong billing mode).
    """
    if client.billing_mode != Client.BillingMode.HOURLY:
        raise BillingError(
            f"{client} is a {client.get_billing_mode_display()} client — "
            "retainers are billed as a fixed recurring charge, not per-hour."
        )
    if not client.hourly_rate:
        raise BillingError(f"{client} has no hourly rate set (add one in the admin).")

    billable, nonbillable = classified_unbilled(client, period_start, period_end)
    if not billable:
        if nonbillable:
            skipped = ", ".join(
                f"{VERDICT_LABELS.get(v, v)} {sum((n.hours for n, vv in nonbillable if vv == v), Decimal('0'))}h"
                for v in {v for _, v in nonbillable}
            )
            raise BillingError(
                f"No billable hours for {client} in that period — all unbilled time is "
                f"non-billable ({skipped})."
            )
        raise BillingError(f"No unbilled hours for {client} in that period.")
    notes = [n for n, _ in billable]
    skipped_note_count = len(nonbillable)
    skipped_hours = sum((n.hours for n, _ in nonbillable), Decimal("0"))

    s = _stripe()
    customer_id = get_or_create_customer(client)
    rate = client.hourly_rate

    # One invoice line per ticket = tidy for the client.
    by_item = defaultdict(list)
    for n in notes:
        by_item[n.item].append(n)

    # Create the draft first, then attach line items to it explicitly.
    invoice = s.Invoice.create(
        customer=customer_id,
        collection_method="send_invoice",
        days_until_due=SiteSettings.load().invoice_days_until_due,
        auto_advance=False,  # stay a DRAFT — operator reviews & sends
        pending_invoice_items_behavior="exclude",
        metadata={
            "timetrax_client_id": client.id,
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
        },
    )

    total_hours = Decimal("0")
    for item, item_notes in by_item.items():
        item_hours = sum((n.hours for n in item_notes), Decimal("0"))
        total_hours += item_hours
        amount_cents = int((item_hours * rate * 100).quantize(Decimal("1")))
        description = (
            f"{item.ticket_number} — {item.title} "
            f"({item_hours}h @ ${rate}/hr)"
        )[:250]
        s.InvoiceItem.create(
            customer=customer_id,
            invoice=invoice.id,
            amount=amount_cents,
            currency="usd",
            description=description,
            metadata={"timetrax_item_id": item.id},
        )

    amount = (total_hours * rate).quantize(Decimal("0.01"))

    # Persist locally + stamp the worknotes invoiced, atomically. This is the
    # guard against ever billing the same hours twice.
    with transaction.atomic():
        local = Invoice.objects.create(
            client=client,
            stripe_invoice_id=invoice.id,
            status=Invoice.Status.DRAFT,
            period_start=period_start,
            period_end=period_end,
            total_hours=total_hours,
            amount=amount,
            hosted_invoice_url=_field(invoice, "hosted_invoice_url") or "",
            created_by=user,
        )
        WorkNote.objects.filter(pk__in=[n.pk for n in notes]).update(invoice=local)

    # Reported by the caller so the operator is told what was left out, not just
    # what was billed (non-billable notes stay unbilled — they are never stamped).
    local.skipped_note_count = skipped_note_count
    local.skipped_hours = skipped_hours
    return local
