"""Network guard for the REST API.

When API_ALLOWED_NETWORKS is set, any request to /api/ from an address outside those
networks gets a 404 before it reaches a view, so the API isn't visible from the internet
even if the reverse proxy is misconfigured. Pair it with a proxy/firewall rule (docs/API.md).

The client address is REMOTE_ADDR, except when the request comes from a trusted proxy
(TRUSTED_PROXIES, default loopback), in which case the right-most X-Forwarded-For entry
that isn't itself a trusted proxy is used. Headers from anyone else are ignored, so they
can't be spoofed to get in.
"""

import ipaddress

from django.conf import settings
from django.http import JsonResponse


def _nets(values):
    out = []
    for v in values:
        v = v.strip()
        if v:
            out.append(ipaddress.ip_network(v, strict=False))
    return out


def client_ip(request, trusted):
    remote = request.META.get("REMOTE_ADDR", "")
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return None
    if not any(addr in n for n in trusted):
        return addr
    chain = [h.strip() for h in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if h.strip()]
    for hop in reversed(chain):
        try:
            hop_addr = ipaddress.ip_address(hop)
        except ValueError:
            return None
        if not any(hop_addr in n for n in trusted):
            return hop_addr
    return addr


class ApiNetworkGuard:
    def __init__(self, get_response):
        self.get_response = get_response
        self.allowed = _nets(getattr(settings, "API_ALLOWED_NETWORKS", []))
        self.trusted = _nets(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1/32", "::1/128"]))

    def __call__(self, request):
        path = request.path
        if path.startswith("/api/"):
            if self.allowed:
                ip = client_ip(request, self.trusted)
                if ip is None or not any(ip in n for n in self.allowed):
                    return JsonResponse({"error": {"code": "not_found", "message": "Not found."}}, status=404)
            response = self.get_response(request)
            if not path.startswith("/api/v1/"):
                response["Deprecation"] = "true"
                response["Link"] = '</api/v1/>; rel="successor-version"'
            return response
        return self.get_response(request)
