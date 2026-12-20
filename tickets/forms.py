from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordResetForm
from django.db.models import Q

from .models import BackupLocation, Client, Comment, Item, SiteSettings, WorkNote


class TicketForm(forms.ModelForm):
    class Meta:
        model = Item
        fields = ["title", "description", "client", "priority", "assignee"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if user is not None and not user.is_operator:
            # Client users file tickets for their own client only and can't assign;
            # the view sets client/assignee itself, so a forged POST changes nothing.
            del self.fields["client"]
            del self.fields["assignee"]
        if not self.is_bound and not self.instance.pk:
            self.fields["priority"].initial = SiteSettings.load().default_priority


class WorkNoteForm(forms.ModelForm):
    # Body optional so you can log time-only; hours accepts any decimal.
    body = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "What did you do?"}),
    )
    hours = forms.DecimalField(
        required=False, min_value=0, max_digits=6, decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "any", "placeholder": "0.5 = 30 min"}),
    )

    class Meta:
        model = WorkNote
        fields = ["body", "hours"]

    def clean_hours(self):
        return self.cleaned_data.get("hours") or 0


class CommentForm(forms.ModelForm):
    class Meta:
        model = Comment
        fields = ["body"]
        widgets = {
            "body": forms.Textarea(attrs={"rows": 2, "placeholder": "Add a comment…"}),
        }


class SiteSettingsForm(forms.ModelForm):
    class Meta:
        model = SiteSettings
        fields = ["organization_name", "support_email", "support_phone",
                  "invoice_days_until_due", "default_priority", "client_reports_show_hours",
                  "backups_enabled", "backup_keep"]
        labels = {
            "organization_name": "Organization name",
            "support_email": "Support email",
            "support_phone": "Support phone",
            "invoice_days_until_due": "Invoice due after (days)",
            "default_priority": "Default priority for new tickets",
            "client_reports_show_hours": "Show hours on client service reports",
            "backups_enabled": "Back up the database",
            "backup_keep": "Backups to keep per location",
        }
        help_texts = {
            "organization_name": "Shown on the sign-in page and to client users.",
            "support_email": "Shown to client users on their requests.",
            "support_phone": "Shown to client users on their requests.",
            "invoice_days_until_due": "Net terms on new draft invoices in Stripe.",
            "client_reports_show_hours": "Off by default. Turn on if clients should see time spent per request.",
        }
        widgets = {
            "invoice_days_until_due": forms.NumberInput(attrs={"min": 0, "max": 120}),
            "backup_keep": forms.NumberInput(attrs={"min": 1, "max": 365}),
            "backups_enabled": forms.CheckboxInput(attrs={"role": "switch", "class": "switch"}),
            "client_reports_show_hours": forms.CheckboxInput(attrs={"role": "switch", "class": "switch"}),
        }

    def clean_backup_keep(self):
        v = self.cleaned_data["backup_keep"]
        if not 1 <= v <= 365:
            raise forms.ValidationError("Keep between 1 and 365 backups.")
        return v


class PasswordResetRequestForm(PasswordResetForm):
    """Password reset lookup by email *or* username.

    Django's stock form matches email addresses only, which is no use to someone
    who can't reach that mailbox — or never knew which address was on the
    account. Accepting the username too covers both, and the response stays
    generic whether or not anything matched (no account enumeration).
    """

    email = forms.CharField(
        label="Email or username",
        max_length=254,
        widget=forms.TextInput(attrs={
            "autofocus": True, "autocapitalize": "none", "autocomplete": "username",
            "spellcheck": "false", "size": 40,
        }),
    )

    def get_users(self, value):
        users = get_user_model().objects.filter(
            Q(email__iexact=value) | Q(username__iexact=value), is_active=True
        )
        # send_mail needs an address; accounts without one are silently skipped
        # (same generic response to the visitor).
        allow_superuser = getattr(settings, "ALLOW_SUPERUSER_EMAIL_RESET", True)
        out = []
        for u in users:
            if not (u.has_usable_password() and u.email):
                continue
            # With ALLOW_SUPERUSER_EMAIL_RESET=False a superuser gets no self-service
            # email (the view still shows the same generic "if that address is
            # registered…" page, so nothing is enumerated). Break-glass stays
            # `manage.py password_reset_link <username>`.
            if u.is_superuser and not allow_superuser:
                continue
            out.append(u)
        return out


class BackupLocationForm(forms.ModelForm):
    class Meta:
        model = BackupLocation
        fields = ["label", "path"]
        labels = {"label": "Name", "path": "Folder"}
        widgets = {
            "label": forms.TextInput(attrs={"placeholder": "Nightly on server"}),
            "path": forms.TextInput(attrs={"placeholder": "nightly"}),
        }

    def clean_path(self):
        from .backup import BackupError, resolve_local
        path = self.cleaned_data.get("path") or "local"
        try:
            resolve_local(path)
        except BackupError as e:
            raise forms.ValidationError(str(e))
        return path.strip().strip("/")


# ── Clients and their portal users (operators only) ──────────────────────────

class ClientForm(forms.ModelForm):
    class Meta:
        model = Client
        fields = ["name", "billing_mode", "hourly_rate", "contact_name", "contact_email", "contact_phone",
                  "patch_day", "patch_time", "stripe_subscription_id", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}
        labels = {"contact_name": "Main contact", "contact_email": "Contact email",
                  "contact_phone": "Contact phone", "stripe_subscription_id": "Stripe subscription id"}


class PortalUserForm(forms.Form):
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150)
    email = forms.EmailField(help_text="They sign in to the portal with this address.")
    can_approve_changes = forms.BooleanField(
        required=False, label="Can approve updates",
        help_text="Gets patch approval emails and can approve or decline them.")
    send_welcome = forms.BooleanField(
        required=False, initial=True, label="Email them a welcome message",
        help_text="Tells them the portal address and how to sign in. No password is sent.")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if get_user_model().objects.filter(email__iexact=email, is_active=True).exists():
            raise forms.ValidationError("Someone already uses this address. Each person needs their own.")
        return email


class PatchBatchForm(forms.Form):
    """Staff form for a draft batch. Changes are typed as a simple list (see approvals.parse_hosts_text)."""
    client = forms.ModelChoiceField(queryset=None)
    ticket_number = forms.CharField(required=False, max_length=12, label="Ticket number",
                                    help_text="Optional. Leave empty to open a ticket when you send it.")
    title = forms.CharField(max_length=200, help_text="What the client sees first, e.g. December security updates.")
    summary = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}),
                              help_text="Plain language: what these fix and why now.")
    window_start = forms.DateTimeField(required=False, label="Window starts",
                                       widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
                                       input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"])
    window_end = forms.DateTimeField(required=False, label="Window ends",
                                     widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
                                     input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"])
    hosts_text = forms.CharField(
        label="Computers and changes", widget=forms.Textarea(attrs={"rows": 10, "class": "mono",
            "placeholder": "Front desk PC | Workstation [restart]\n- Windows security update (December)\n- Microsoft Edge 131 to 132\nExam room 2 PC\n- Google Chrome 131 to 132"}),
        help_text="One computer per line, its changes underneath starting with '-'. Add [restart] if it will restart.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["client"].queryset = Client.objects.order_by("name")

    def clean(self):
        from .approvals import parse_hosts_text
        data = super().clean()
        hosts, errors = parse_hosts_text(data.get("hosts_text", ""))
        if errors:
            self.add_error("hosts_text", errors)
        elif not hosts:
            self.add_error("hosts_text", "Add at least one computer.")
        data["hosts"] = hosts
        start, end = data.get("window_start"), data.get("window_end")
        if end and not start:
            self.add_error("window_start", "Set a start time too.")
        if start and end and end <= start:
            self.add_error("window_end", "Must be after the start.")
        num = (data.get("ticket_number") or "").strip().upper()
        data["item"] = None
        if num:
            item = Item.objects.filter(ticket_number=num).first()
            if not item:
                self.add_error("ticket_number", "No ticket with that number.")
            elif data.get("client") and item.client_id != data["client"].pk:
                self.add_error("ticket_number", "That ticket belongs to a different client.")
            data["item"] = item
        return data
