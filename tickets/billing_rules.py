"""TimeTrax billing rules — PURE module (no Django, no I/O).

Vendored into the TimeTrax app so the app's own billing page classifies time with the
SAME rules that drive the internal billing view and the client-facing report:
  * scripts/timetrax_billing_view.py   — the monthly invoicing view
  * scripts/kdpi_report/...            — what the client reads

`Projects/scripts/billing_rules.py` is now a thin re-export of THIS file, so there is
exactly one copy of the rules. Edit them here.

RULES (Mark, 2026-09-27) — see billing_rules constants below: pre-signature work never
bills; StudioFire work is free forever; VENDOR TOOLING is never billable; clock stops are
tracked-not-billed; hourly work draws the monthly pool first.
"""
from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

# --- facts about the agreement ------------------------------------------------
# Source: the DocuSign completion email (the only authoritative record):
#   "Wed, 16 Sep 2026 20:35:23 +0000  Completed: ...Drop-in-Radio-...-SOW-2026-08-r2.pdf"
# NOTE the +0000: this is UTC (14:35 MDT). Reading it as local shifts the billable
# window by 6 hours and wrongly captures the 16 Sep SOW close-out.
CONTRACT_SIGNED_UTC = dt.datetime(2026, 9, 16, 20, 35, 23, tzinfo=dt.timezone.utc)

POOL_HOURS = Decimal("5")            # included each month
RATE_STANDARD = Decimal("75")        # signed SOW overage — the DEFAULT
RATE_EMERGENCY = Decimal("120")      # only on Mark's explicit call
EMERGENCY_MIN = Decimal("2")         # 2-hour minimum dispatch
HALF = Decimal("0.5")

EMERGENCY_MARKER = "EMERGENCY CALL WORK"
VENDOR_TOOLING_MARKER = "VENDOR TOOLING"

# Mark can stop the billing clock mid-job ("stop the clock as of 1200"). Notes after that
# point keep their hours — the time is real and the record stays honest — but they do not
# bill. Prefix-matched, so the marker may carry the detail, e.g.
# "NON-BILLABLE (CLOCK STOPPED 1200 BY MARK - 2026-09-29)".
CLOCK_STOPPED_MARKER = "NON-BILLABLE (CLOCK STOPPED"

# StudioFire is non-billable. Matched on the TITLE only: matching the description
# once tagged #229 (a genuine station-off-air incident) as non-billable.
STUDIOFIRE_TITLE_MARKERS = ("studiofire", "john-feedback-batch", "release deploy")
HELPDESK_TITLE_MARKERS = ("printer is down", "desktop support", "personal vpn",
                          "manage-it", "personal vps")


# --- primitives ---------------------------------------------------------------
def as_utc(value):
    """Normalise a datetime (naive treated as UTC) — DB rows can come back naive."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value[:19])
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def round_up_half(hours) -> Decimal:
    """Every session rounds UP to the next half hour. 31 min → 1.0 hr."""
    if hours is None:
        return Decimal("0")
    h = Decimal(str(hours))
    return Decimal("0") if h <= 0 else (h / HALF).to_integral_value(
        rounding="ROUND_CEILING") * HALF


# --- automation is tracked in 0.05h steps, NOT the half-hour floor ------------
# Mark, 2026-12-22: "get rid of the .5 minimum for anything automated - track it
# to the .05 hour for automation". Watcher / cron / Ticket-Manager runs are minutes
# of machine time, not client sessions: a 3-minute cycle that logged 0.5h inflated a
# quarter of the Sep–Dec billing. Detected from the note body so the ordinary
# half-hour session rule is untouched for human work.
AUTOMATION_BODY_RE = re.compile(
    r"\b(cron|automated|auto-reply|ticket manager|review cycle|watch run|watcher"
    r"|kdpi-john-watch|scheduled)\b", re.I)
AUTOMATION_STEP = Decimal("0.05")


def is_automated(body) -> bool:
    """True when the note body says this run was a cron/watcher/agent cycle."""
    return bool(AUTOMATION_BODY_RE.search(str(body or "")))


def round_up_automated(hours) -> Decimal:
    """Automated runs round UP to the next 0.05h (min 0.05h), never to 0.5h."""
    if hours is None:
        return Decimal("0")
    h = Decimal(str(hours))
    if h <= 0:
        return Decimal("0")
    step = (h / AUTOMATION_STEP).to_integral_value(rounding="ROUND_CEILING") * AUTOMATION_STEP
    return step.quantize(Decimal("0.01"))


def is_pre_signature(created_at) -> bool:
    """Pre-contract work is NEVER billable, whatever else it looks like."""
    ts = as_utc(created_at)
    return bool(ts and ts < CONTRACT_SIGNED_UTC)


def is_vendor_tooling(body) -> bool:
    """VeteranOp's own automation/infrastructure — never billable to the client."""
    return VENDOR_TOOLING_MARKER.lower() in str(body or "").lower()


def is_not_billed(body) -> bool:
    """A note explicitly marked non-billable by a correction pass."""
    b = str(body or "").lower()
    return "non-billable (pre-signature" in b


def is_clock_stopped(body) -> bool:
    """Mark stopped the clock on a job at a stated time; later work is tracked, not billed.

    Distinct from is_not_billed, which means "this predates the signature". Here the work is
    in-contract and real — Mark has simply drawn the billing line earlier than the work
    stopped. Kept as its own predicate so the reason stays legible in reports instead of
    being flattened into the pre-signature bucket.
    """
    return CLOCK_STOPPED_MARKER.lower() in str(body or "").lower()


def is_emergency(body) -> bool:
    """Only when Mark declares it — after-hours work is NOT automatically emergency."""
    return EMERGENCY_MARKER.lower() in str(body or "").lower()


def classify_title(title) -> str:
    """contract | studiofire | out_of_scope.

    NOTE the spelling: "studiofire", not "nonbillable_studiofire". billability() has always
    returned "studiofire"; the older "nonbillable_" prefix survived here and the two names
    for one concept caused a real KeyError in the billing view (2026-09-29). One vocabulary.
    """
    t = str(title or "").lower()
    if any(m in t for m in STUDIOFIRE_TITLE_MARKERS):
        return "studiofire"
    if any(m in t for m in HELPDESK_TITLE_MARKERS):
        return "out_of_scope"
    return "contract"


def billability(title, created_at, body, hours) -> str:
    """The single verdict for one time entry.

    Returns one of: billable | pre_signature | vendor_tooling | studiofire | out_of_scope
    Precedence matters: the signature gate comes first, then vendor tooling, then an explicit
    clock-stop, then the ordinary title-based classification.
    """
    if is_pre_signature(created_at) or is_not_billed(body):
        return "pre_signature"
    if is_vendor_tooling(body):
        return "vendor_tooling"
    if is_clock_stopped(body):
        return "out_of_scope"
    kind = classify_title(title)
    if kind == "studiofire":
        return "studiofire"
    if kind == "out_of_scope":
        return "out_of_scope"
    return "billable"


def pool_position(billable_hours) -> dict:
    """Where the client stands against the included monthly hours."""
    b = Decimal(str(billable_hours or 0))
    used = min(b, POOL_HOURS)
    return {
        "included": POOL_HOURS,
        "used": used,
        "remaining": max(Decimal("0"), POOL_HOURS - used),
        "overage_hours": max(Decimal("0"), b - POOL_HOURS),
        "overage_amount": (max(Decimal("0"), b - POOL_HOURS) * RATE_STANDARD),
        "unused": POOL_HOURS - used,
    }
