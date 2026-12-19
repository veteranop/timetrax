"""Print a one-time password-reset link for a user.

The break-glass path for an admin the email flow can't reach (no mailbox
access, or no SMTP configured yet): run this on the server, open the printed
URL in a browser on the VPN, and choose a new password.
"""

import os

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode


class Command(BaseCommand):
    help = ("Print a one-time password-reset link for a user (admin break-glass when "
            "the email flow isn't reachable). Opens the normal set-password form.")

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument(
            "--base-url",
            default=os.environ.get("TIMETRAX_BASE_URL", "https://10.88.0.10"),
            help="Base URL of the app (default: $TIMETRAX_BASE_URL or https://10.88.0.10)",
        )

    def handle(self, *args, **opts):
        UserModel = get_user_model()
        user = UserModel.objects.filter(username__iexact=opts["username"]).first()
        if not user:
            raise CommandError(f"No user named {opts['username']!r}.")
        if not user.is_active:
            raise CommandError(f"User {user.username!r} is inactive — reactivate them first.")
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        url = opts["base_url"].rstrip("/") + reverse(
            "password_reset_confirm", kwargs={"uidb64": uid, "token": token}
        )
        hours = getattr(settings, "PASSWORD_RESET_TIMEOUT", 259200) // 3600
        self.stdout.write(
            f"Password reset link for {user.username} (valid {hours}h, single use):"
        )
        self.stdout.write(url)
