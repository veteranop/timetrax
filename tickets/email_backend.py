"""Gmail API email backend (service account + domain-wide delegation).

TimeTrax's outbound mail — password-reset links today, notifications next — rides the
same Google Workspace sender the rest of VeteranOp already uses (`scripts/gmail_send.py`):
a service account with domain-wide delegation impersonating GMAIL_SENDER
(default mark@veteranop.com). No SMTP password is involved.

Enable it in the server's .env:

    EMAIL_BACKEND=tickets.email_backend.GmailApiEmailBackend
    GMAIL_SA_KEY=/etc/timetrax/gmail_sa.json     # the service-account key file (root:timetrax 640)
    GMAIL_SENDER=mark@veteranop.com              # mailbox to send as (impersonated)
    DEFAULT_FROM_EMAIL=TimeTrax <mark@veteranop.com>

Sending goes to https://gmail.googleapis.com/gmail/v1/users/me/messages/send with a
short-lived bearer token minted from the key file (google-auth).
"""
import base64
import json
import os
import urllib.request

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


class GmailApiEmailBackend(BaseEmailBackend):
    """Django email backend that sends each EmailMessage via the Gmail API."""

    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self._token = None

    def _sender(self):
        return (
            getattr(settings, "GMAIL_SENDER", None)
            or os.environ.get("GMAIL_SENDER", "")
            or settings.DEFAULT_FROM_EMAIL
        )

    def _key_file(self):
        return getattr(settings, "GMAIL_SA_KEY", None) or os.environ.get("GMAIL_SA_KEY", "")

    def _access_token(self):
        if self._token:
            return self._token
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account

        key_file = self._key_file()
        if not key_file or not os.path.exists(key_file):
            raise RuntimeError(
                "GmailApiEmailBackend: GMAIL_SA_KEY is not set or missing (%r)" % (key_file,)
            )
        creds = service_account.Credentials.from_service_account_file(
            key_file, scopes=SCOPES, subject=self._sender()
        )
        creds.refresh(Request())
        self._token = creds.token
        return self._token

    def send_messages(self, email_messages):
        """Send each message; returns the number sent. Raises unless fail_silently."""
        sent = 0
        for msg in email_messages:
            try:
                raw = base64.urlsafe_b64encode(msg.message().as_bytes()).decode("ascii")
                req = urllib.request.Request(
                    SEND_URL,
                    method="POST",
                    data=json.dumps({"raw": raw}).encode(),
                    headers={
                        "Authorization": "Bearer " + self._access_token(),
                        "Content-Type": "application/json",
                    },
                )
                urllib.request.urlopen(req, timeout=20).read()
                sent += 1
            except Exception:
                if not self.fail_silently:
                    raise
        return sent
