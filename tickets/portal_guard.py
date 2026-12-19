"""The public portal host (e.g. portal.veteranop.com) serves client pages and nothing else.

On a host listed in PORTAL_HOSTS:
- only /portal/..., /static/... and / (redirects to /portal/) are served; every other path
  (staff pages, /admin, /api, /settings, billing, password reset) is a 404
- a signed-in account that isn't a client user is signed out on the spot, so an operator
  account can't be used from the internet even with a valid session or stolen password

Everywhere else (the VPN address) nothing changes.
"""

from django.conf import settings
from django.contrib.auth import logout
from django.http import HttpResponseNotFound, HttpResponseRedirect

ALLOWED_PREFIXES = ("/portal/", "/static/")


def is_portal_host(request) -> bool:
    hosts = {h.lower() for h in getattr(settings, "PORTAL_HOSTS", [])}
    if not hosts:
        return False
    return request.get_host().split(":")[0].lower() in hosts


class PortalHostGuard:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not is_portal_host(request):
            return self.get_response(request)
        request.is_portal = True
        if request.path == "/":
            return HttpResponseRedirect("/portal/")
        if not request.path.startswith(ALLOWED_PREFIXES):
            return HttpResponseNotFound("<h1>Not found</h1>")
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and not user.is_client_user:
            logout(request)
            return HttpResponseRedirect("/portal/login/")
        return self.get_response(request)
