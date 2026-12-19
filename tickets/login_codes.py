"""Passwordless sign-in for client users: a 6-digit code sent by email.

Rules
- Only active client users with a client can sign in this way. Operators and contractors
  never can (they use the staff sign-in on the VPN).
- The response to "send me a code" is identical whether or not the address exists, so the
  page can't be used to find out who is a client.
- Codes: 6 digits, single use, PORTAL_CODE_MINUTES to live (default 10), PORTAL_CODE_ATTEMPTS
  wrong guesses (default 5), only a keyed hash is stored, a new request cancels older codes.
- Rate limits, counted in the audit log so they hold across worker processes: per address
  (PORTAL_CODES_PER_EMAIL_HOUR, default 5) and per IP (PORTAL_CODES_PER_IP_HOUR, default 20).
"""

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils import timezone

from .models import AuditEvent, LoginCode, SiteSettings, User


def _setting(name, default):
    return int(getattr(settings, name, default))


def code_minutes():
    return _setting("PORTAL_CODE_MINUTES", 10)


def email_key(email: str) -> str:
    """A keyed hash of a normalized address, for rate limiting without storing the address."""
    norm = (email or "").strip().lower()
    return hmac.new(settings.SECRET_KEY.encode(), b"email:" + norm.encode(), hashlib.sha256).hexdigest()[:32]


def _hash_code(user_id: int, code: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f"code:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def client_ip(request):
    from .middleware import client_ip as _ip, _nets
    ip = _ip(request, _nets(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1/32", "::1/128"])))
    return str(ip) if ip else None


def audit(request, action, user=None, client=None, **detail):
    AuditEvent.objects.create(
        action=action, user=user, client=client or (getattr(user, "client", None) if user else None),
        ip=client_ip(request) if request else None,
        user_agent=(request.META.get("HTTP_USER_AGENT", "")[:200] if request else ""),
        detail=detail,
    )


def rate_limited(request, key: str) -> bool:
    since = timezone.now() - timedelta(hours=1)
    recent = AuditEvent.objects.filter(action="portal_code_requested", created_at__gte=since)
    if recent.filter(detail__email_key=key).count() >= _setting("PORTAL_CODES_PER_EMAIL_HOUR", 5):
        return True
    ip = client_ip(request)
    if ip and recent.filter(ip=ip).count() >= _setting("PORTAL_CODES_PER_IP_HOUR", 20):
        return True
    return False


def portal_user_for(email: str):
    email = (email or "").strip()
    if not email:
        return None
    matches = list(User.objects.filter(email__iexact=email, is_active=True, role=User.Role.CLIENT,
                                       client__isnull=False, is_staff=False, is_superuser=False)[:2])
    return matches[0] if len(matches) == 1 else None  # ambiguous addresses never get a code


def issue_code(request, email: str):
    """Send a code if the address belongs to a portal user. Returns the user or None.
    Callers must respond the same way either way."""
    key = email_key(email)
    user = portal_user_for(email)
    audit(request, "portal_code_requested", user=user, email_key=key, matched=bool(user))
    if not user:
        return None
    now = timezone.now()
    LoginCode.objects.filter(user=user, used_at__isnull=True).update(used_at=now)  # cancel older codes
    code = f"{secrets.randbelow(10**6):06d}"
    LoginCode.objects.create(user=user, code_hash=_hash_code(user.pk, code),
                             expires_at=now + timedelta(minutes=code_minutes()))
    site = SiteSettings.load()
    ctx = {"code": code, "minutes": code_minutes(), "site": site, "user": user}
    send_mail(
        subject=f"Your {site.organization_name} sign-in code",
        message=render_to_string("tickets/portal/email_code.txt", ctx),
        html_message=render_to_string("tickets/portal/email_code.html", ctx),
        from_email=None, recipient_list=[user.email], fail_silently=False,
    )
    return user


def verify_code(request, user_id, code: str):
    """Returns the user if the code is right; records the attempt either way."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    now = timezone.now()
    lc = (LoginCode.objects.filter(user_id=user_id, used_at__isnull=True, expires_at__gt=now)
          .select_related("user").first()) if user_id else None
    if lc is None:
        audit(request, "portal_code_failed", reason="no_active_code")
        return None
    max_attempts = _setting("PORTAL_CODE_ATTEMPTS", 5)
    if lc.attempts >= max_attempts:
        audit(request, "portal_code_failed", user=lc.user, reason="too_many_attempts")
        return None
    if len(code) == 6 and hmac.compare_digest(lc.code_hash, _hash_code(lc.user_id, code)):
        lc.used_at = now
        lc.save(update_fields=["used_at"])
        user = lc.user
        if not (user.is_active and user.is_client_user and user.client_id):
            audit(request, "portal_code_failed", user=user, reason="not_a_portal_user")
            return None
        return user
    lc.attempts += 1
    if lc.attempts >= max_attempts:
        lc.used_at = now  # burn it
    lc.save(update_fields=["attempts", "used_at"])
    audit(request, "portal_code_failed", user=lc.user, reason="wrong_code", attempt=lc.attempts)
    return None
