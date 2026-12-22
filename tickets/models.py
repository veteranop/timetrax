from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import IntegrityError, models, transaction
from django.db.models import Sum
from django.utils import timezone


class User(AbstractUser):
    """Custom user so we can grow roles + Google SSO without a painful migration."""

    class Role(models.TextChoices):
        OPERATOR = "operator", "Operator"       # Mark / staff
        CONTRACTOR = "contractor", "Contractor"  # added to specific work
        CLIENT = "client", "Client"             # submits/views their own tickets

    role = models.CharField(
        max_length=20, choices=Role.choices, default=Role.OPERATOR
    )
    # The tenant a client user belongs to. Required for role=client, unused otherwise.
    client = models.ForeignKey(
        "Client", on_delete=models.PROTECT, null=True, blank=True, related_name="users",
        help_text="Required for client users: the only customer whose tickets they can see.",
    )
    # Client users only: may approve or decline patch batches for their client.
    can_approve_changes = models.BooleanField(
        default=False,
        help_text="Client users: receives patch approval requests and can approve or decline them.",
    )

    def __str__(self):
        return self.get_full_name() or self.username

    def clean(self):
        from django.core.exceptions import ValidationError
        super().clean()
        if self.role == self.Role.CLIENT and not self.client_id:
            raise ValidationError({"client": "Client users must belong to a client."})

    @property
    def is_operator(self) -> bool:
        """Sees and manages everything (staff and superusers count as operators)."""
        return bool(self.is_superuser or self.is_staff or self.role == self.Role.OPERATOR)

    @property
    def is_client_user(self) -> bool:
        return self.role == self.Role.CLIENT and not (self.is_superuser or self.is_staff)


class Client(models.Model):
    """A billable relationship. Billing mode drives whether logged time is billable."""

    class BillingMode(models.TextChoices):
        CONTRACT = "contract", "Contract / retainer"  # e.g. Ascend — time informational
        HOURLY = "hourly", "Hourly"                    # e.g. Drop-in Radio — time billable

    name = models.CharField(max_length=200, unique=True)
    billing_mode = models.CharField(
        max_length=20, choices=BillingMode.choices, default=BillingMode.HOURLY
    )
    hourly_rate = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Only used when billing mode is Hourly.",
    )

    # Point of contact
    contact_name = models.CharField(max_length=200, blank=True)
    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(max_length=40, blank=True)

    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # Usual patching window for this client: suggested as the default answer time on the
    # approval page (e.g. Tuesdays 8:00 PM). The approver can always pick another time.
    patch_day = models.PositiveSmallIntegerField(
        null=True, blank=True, choices=[(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"),
                                         (4, "Friday"), (5, "Saturday"), (6, "Sunday")],
        help_text="Usual patching day — suggested when a client approves updates.")
    patch_time = models.TimeField(null=True, blank=True,
                                  help_text="Usual patching time — suggested when a client approves updates.")

    # Stripe Customer id, cached on first invoice (like Cellfire caches it in Firebase).
    stripe_customer_id = models.CharField(max_length=40, blank=True, editable=False)

    # For clients on a Stripe subscription (e.g. Ascend's monthly retainer). Recorded
    # here so TimeTrax knows they're on a recurring plan; you set up the subscription in
    # Stripe and paste its id (sub_...). Subscription clients are exempt from hourly runs.
    stripe_subscription_id = models.CharField(
        max_length=40, blank=True,
        help_text="Stripe subscription id (sub_…) for clients on a recurring plan.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def stripe_subscription_url(self) -> str:
        """Deep-link to the client's subscription in the Stripe dashboard, if set."""
        if not self.stripe_subscription_id:
            return ""
        return f"{settings.STRIPE_DASHBOARD_BASE}/subscriptions/{self.stripe_subscription_id}"


class ItemQuerySet(models.QuerySet):
    def for_user(self, user):
        """The tenant boundary. Every UI query for tickets goes through here.

        Operators see everything; contractors see tickets assigned to them; client users
        see only their own client's tickets. Anyone else (or a client user with no client)
        sees nothing.
        """
        if not getattr(user, "is_authenticated", False):
            return self.none()
        if user.is_operator:
            return self
        if user.role == User.Role.CONTRACTOR:
            return self.filter(assignee=user)
        if user.role == User.Role.CLIENT and user.client_id:
            return self.filter(client_id=user.client_id)
        return self.none()


class Item(models.Model):
    """Unified ticket = task. Stays open/closed only; can live a long time."""

    objects = ItemQuerySet.as_manager()

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    class Priority(models.TextChoices):
        HIGH = "H", "High"
        MEDIUM = "M", "Medium"
        LOW = "L", "Low"

    # Human-readable id: <Priority><YY><JJJ><NN>, e.g. H2700101
    # = High + year 27 + Julian day 001 + 1st High ticket that day.
    # Assigned once at creation and never changes.
    ticket_number = models.CharField(
        max_length=8, unique=True, null=True, blank=True, editable=False
    )
    priority = models.CharField(
        max_length=1, choices=Priority.choices, default=Priority.MEDIUM
    )

    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.OPEN
    )

    client = models.ForeignKey(
        Client, on_delete=models.PROTECT, related_name="items"
    )
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="assigned_items",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="created_items",
    )

    # Obsidian-style backlinks: any item can relate to any other.
    related = models.ManyToManyField("self", blank=True)

    # Operator override for billing classification (Mark, 2026-12-22: "click the
    # billable/non-billable"). Blank = classify each worknote with billing_rules
    # (StudioFire free, VENDOR TOOLING, pre-signature, clock stop…). Set here, the
    # whole ticket's time follows the click — a chatter ticket that took no action,
    # or a job that turned out to be billable after all.
    class Billability(models.TextChoices):
        AUTO = "", "Auto (rules)"
        BILLABLE = "billable", "Billable"
        NON_BILLABLE = "non_billable", "Non-billable"

    billing_override = models.CharField(
        max_length=16, choices=Billability.choices, blank=True, default="",
        help_text="Operator override: force this ticket's time billable or non-billable. "
                  "Blank = let billing_rules classify each note.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"{self.ticket_number or f'#{self.pk}'} {self.title}"

    def _generate_ticket_number(self) -> str:
        """<Priority><YY><JJJ><NN>, counter resets per priority per local day."""
        now = timezone.localtime()
        prefix = f"{self.priority}{now.year % 100:02d}{now.timetuple().tm_yday:03d}"
        last = (
            Item.objects.filter(ticket_number__startswith=prefix)
            .order_by("-ticket_number")
            .first()
        )
        seq = (int(last.ticket_number[-2:]) + 1) if last else 1
        return f"{prefix}{seq:02d}"

    def save(self, *args, **kwargs):
        # Allocate the ticket number once, retrying on the rare same-day race.
        if not self.ticket_number:
            for _ in range(10):
                self.ticket_number = self._generate_ticket_number()
                try:
                    with transaction.atomic():
                        return super().save(*args, **kwargs)
                except IntegrityError:
                    self.ticket_number = None
            raise IntegrityError("Could not allocate a unique ticket number")
        return super().save(*args, **kwargs)

    @property
    def total_hours(self) -> Decimal:
        """Sum of all work-note hours logged against this item."""
        return self.work_notes.aggregate(total=Sum("hours"))["total"] or Decimal("0")

    @property
    def is_billable(self) -> bool:
        return self.client.billing_mode == Client.BillingMode.HOURLY

    def close(self):
        self.status = self.Status.CLOSED
        self.closed_at = timezone.now()
        self.save(update_fields=["status", "closed_at", "updated_at"])

    def reopen(self):
        self.status = self.Status.OPEN
        self.closed_at = None
        self.save(update_fields=["status", "closed_at", "updated_at"])


class WorkNote(models.Model):
    """The billable logging unit: what was done + hours. Summed on close."""

    item = models.ForeignKey(
        Item, on_delete=models.CASCADE, related_name="work_notes"
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    body = models.TextField()
    hours = models.DecimalField(
        max_digits=6, decimal_places=2, default=Decimal("0"),
        help_text="Decimal hours: 0.5 = 30 min, 0.25 = 15 min, 1.75 = 1h45m.",
    )
    # Set once this note's hours land on a Stripe invoice — the guard against
    # double-billing. SET_NULL so voiding an invoice frees its hours to rebill.
    invoice = models.ForeignKey(
        "Invoice", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="work_notes",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.hours}h on {self.item} by {self.author}"


class Invoice(models.Model):
    """A monthly billing run: an hourly client's unbilled hours gathered into one
    Stripe invoice (created as a DRAFT for operator review before sending)."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        OPEN = "open", "Sent / open"
        PAID = "paid", "Paid"
        VOID = "void", "Void"
        UNCOLLECTIBLE = "uncollectible", "Uncollectible"

    client = models.ForeignKey(
        Client, on_delete=models.PROTECT, related_name="invoices"
    )
    stripe_invoice_id = models.CharField(max_length=40, unique=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT
    )
    period_start = models.DateField()
    period_end = models.DateField()
    total_hours = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0"))
    amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0"),
        help_text="Invoice total in dollars (hours × client rate).",
    )
    hosted_invoice_url = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Invoice {self.stripe_invoice_id} · {self.client} · ${self.amount}"

    @property
    def dashboard_url(self) -> str:
        """Deep-link to review/finalize this draft in the Stripe dashboard."""
        return f"{settings.STRIPE_DASHBOARD_BASE}/invoices/{self.stripe_invoice_id}"


class Comment(models.Model):
    """Discussion + event history. Hermes writes here; no hours attached."""

    class Source(models.TextChoices):
        HUMAN = "human", "Human"
        HERMES = "hermes", "Hermes"
        SYSTEM = "system", "System"

    item = models.ForeignKey(
        Item, on_delete=models.CASCADE, related_name="comments"
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    source = models.CharField(
        # 32, not 10: the live data carries historical source tags longer than 10 chars
        # (inbox-monitor, cyber-officer, infidel-manager…). Widened in 0010 so the
        # SQLite→Postgres import keeps the provenance instead of truncating it.
        max_length=32, choices=Source.choices, default=Source.HUMAN
    )
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.get_source_display()} comment on {self.item}"


class SiteSettings(models.Model):
    """Single-row app settings, edited by the admin on /settings/."""

    organization_name = models.CharField(max_length=120, default="VeteranOp")
    support_email = models.EmailField(blank=True)
    support_phone = models.CharField(max_length=40, blank=True)
    invoice_days_until_due = models.PositiveSmallIntegerField(
        default=14, help_text="Net terms on draft Stripe invoices."
    )
    default_priority = models.CharField(
        max_length=1, choices=Item.Priority.choices, default=Item.Priority.MEDIUM
    )
    backups_enabled = models.BooleanField(
        default=False, help_text="Allow database backups from this page and the nightly job."
    )
    backup_keep = models.PositiveSmallIntegerField(
        default=14, help_text="How many backups to keep in each location; older ones are deleted."
    )
    client_reports_show_hours = models.BooleanField(
        default=False, help_text="Include hours worked on monthly service reports clients can see."
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, editable=False
    )

    class Meta:
        verbose_name = "site settings"
        verbose_name_plural = "site settings"

    def __str__(self):
        return "Site settings"

    def save(self, *args, **kwargs):
        self.pk = 1  # always one row
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(
            pk=1, defaults={"invoice_days_until_due": getattr(settings, "INVOICE_DAYS_UNTIL_DUE", 14)}
        )
        return obj


class BackupLocation(models.Model):
    """Where database backups are written. Only server folders exist today; cloud kinds are
    reserved so Google Drive / OneDrive can be added later without changing the UI."""

    class Kind(models.TextChoices):
        LOCAL = "local", "Folder on the server"
        GDRIVE = "gdrive", "Google Drive"
        ONEDRIVE = "onedrive", "OneDrive"

    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.LOCAL)
    label = models.CharField(max_length=80)
    path = models.CharField(max_length=255, blank=True,
                            help_text="For server folders: a folder name inside the backup root.")
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return self.label


class BackupRun(models.Model):
    """One backup attempt to one location: the audit trail shown in Settings."""

    class Status(models.TextChoices):
        OK = "ok", "Succeeded"
        FAILED = "failed", "Failed"

    location = models.ForeignKey(BackupLocation, on_delete=models.SET_NULL, null=True, related_name="runs")
    location_label = models.CharField(max_length=80)
    trigger = models.CharField(max_length=20)  # "manual" or "scheduled"
    started_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices)
    filename = models.CharField(max_length=255, blank=True)
    size_bytes = models.BigIntegerField(default=0)
    encrypted = models.BooleanField(default=False)
    error = models.TextField(blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]


class AuditEvent(models.Model):
    """Append-only record of security-relevant actions (portal sign-ins, client requests,
    replies). The app never edits or deletes these rows."""

    action = models.CharField(max_length=40, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    client = models.ForeignKey("Client", on_delete=models.SET_NULL, null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=200, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.action} {self.user or ''}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValueError("Audit events are append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Audit events are append-only.")


class LoginCode(models.Model):
    """A one-time sign-in code emailed to a client user. Only a keyed hash is stored."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="login_codes")
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


def canonical_hash(payload) -> str:
    """sha256 of a canonical JSON rendering (sorted keys, no whitespace)."""
    import hashlib
    import json
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _utc_iso(dt):
    import datetime as _dt
    return dt.astimezone(_dt.timezone.utc).isoformat() if dt else None


class PatchBatch(models.Model):
    """A set of updates for one client that needs a client approver's OK before it is installed.

    Once sent for approval the content is frozen: ``content_hash`` covers the client, title,
    summary, hosts/changes and the maintenance window. An approval records the hash that was
    shown, and whoever applies the batch must check it still matches (VulnShield does).
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING = "pending", "Waiting for approval"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled"
        APPLIED = "applied", "Installed"
        VERIFIED = "verified", "Installed and verified"
        FAILED = "failed", "Install failed"

    FROZEN = ("client_id", "title", "summary", "hosts", "window_start", "window_end")

    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="patch_batches")
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True, related_name="patch_batches",
                             help_text="Ticket this batch belongs to. One is opened when it's sent, if empty.")
    title = models.CharField(max_length=200)
    summary = models.TextField(blank=True, help_text="Plain language: what these updates fix and why now.")
    # [{"name": "Front desk PC", "role": "Workstation", "reboot": true,
    #   "changes": ["Windows security update (December)", "Microsoft Edge 131 to 132"]}]
    hosts = models.JSONField(default=list)
    window_start = models.DateTimeField(null=True, blank=True)
    window_end = models.DateTimeField(null=True, blank=True)
    external_ref = models.CharField(max_length=80, blank=True, help_text="Id in the scanner (e.g. VulnShield).")

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT, db_index=True)
    content_hash = models.CharField(max_length=64, blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_via = models.CharField(max_length=10, default="staff")  # staff | api
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+")
    expires_at = models.DateTimeField(null=True, blank=True)

    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    decided_name = models.CharField(max_length=200, blank=True)  # name typed as the signature
    decided_via = models.CharField(max_length=12, blank=True)    # email_link | portal
    decided_ip = models.GenericIPAddressField(null=True, blank=True)
    decision_note = models.TextField(blank=True)
    approved_hash = models.CharField(max_length=64, blank=True)
    # What the approver actually agreed to: a subset of the hosts on the batch (names from
    # hosts[]) and the time they chose to have it installed. Empty on a declined batch.
    approved_hosts = models.JSONField(default=list, blank=True)
    approved_start = models.DateTimeField(null=True, blank=True)
    approved_end = models.DateTimeField(null=True, blank=True)

    result_at = models.DateTimeField(null=True, blank=True)
    result_note = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.reference} {self.title}"

    @property
    def reference(self):
        return f"PB-{self.pk:04d}" if self.pk else "PB-new"

    def content(self):
        return {
            "client_id": self.client_id, "title": self.title, "summary": self.summary, "hosts": self.hosts,
            # UTC so the hash is the same before and after a database round trip.
            "window_start": _utc_iso(self.window_start),
            "window_end": _utc_iso(self.window_end),
        }

    def compute_hash(self):
        return canonical_hash(self.content())

    @property
    def is_frozen(self):
        return self.status != self.Status.DRAFT

    @property
    def is_open_for_decision(self):
        return self.status == self.Status.PENDING and not self.is_past_expiry

    @property
    def is_past_expiry(self):
        return bool(self.expires_at and timezone.now() >= self.expires_at)

    @property
    def host_count(self):
        return len(self.hosts or [])

    @property
    def change_count(self):
        return sum(len(h.get("changes") or []) for h in self.hosts or [])

    @property
    def reboot_count(self):
        return sum(1 for h in self.hosts or [] if h.get("reboot"))

    @property
    def approved_host_objs(self):
        """The hosts the approver agreed to. Older approvals (before scope was recorded) mean all."""
        names = self.approved_hosts or []
        if not names:
            return list(self.hosts or [])
        keep = set(names)
        return [h for h in self.hosts or [] if h.get("name") in keep]

    @property
    def approved_host_count(self):
        return len(self.approved_host_objs)

    def save(self, *args, **kwargs):
        # Frozen content can't change after sending: the approval would no longer match.
        if self.pk and self.content_hash and self.is_frozen and self.compute_hash() != self.content_hash:
            raise ValueError("This batch was sent for approval; its contents can't be changed. Cancel it and make a new one.")
        super().save(*args, **kwargs)

    def refresh_expiry(self):
        """Lazily mark a pending batch expired once its deadline passes."""
        if self.status == self.Status.PENDING and self.is_past_expiry:
            self.status = self.Status.EXPIRED
            self.save(update_fields=["status", "updated_at"])
            self.links.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        return self


class ApprovalLink(models.Model):
    """A per-recipient review link emailed for one batch. Only a keyed hash of the token is kept.

    Opening the link shows that one batch and nothing else; it does not sign the person in to
    the portal. Links die when the batch is decided, cancelled or expires.
    """

    batch = models.ForeignKey(PatchBatch, on_delete=models.CASCADE, related_name="links")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="approval_links")
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    first_opened_at = models.DateTimeField(null=True, blank=True)
    open_count = models.PositiveIntegerField(default=0)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_live(self):
        return self.revoked_at is None and timezone.now() < self.expires_at
