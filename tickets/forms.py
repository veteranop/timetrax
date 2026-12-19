from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordResetForm
from django.db.models import Q

from .models import BackupLocation, Comment, Item, SiteSettings, WorkNote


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
