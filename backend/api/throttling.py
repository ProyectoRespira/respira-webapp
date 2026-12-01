"""Rate limits counted per real client IP.

DRF's ``SimpleRateThrottle.get_ident`` keys anonymous callers by
``X-Forwarded-For`` when the header is present and ``NUM_PROXIES`` is unset —
the *whole* header, as sent. nginx builds that header with
``$proxy_add_x_forwarded_for``, which appends the real address to whatever the
client sent, so a caller who puts a different made-up address in front on
every request gets a fresh bucket every time and is never throttled.

``backend.client_ip.get_client_ip`` is the project's answer to "who is this
caller": the ``X-Real-IP`` nginx overwrites, behind the proxy, and
``REMOTE_ADDR`` otherwise. Axes already counts failed logins by it; the
throttles that guard the public endpoints sending mail use it too.
"""

from rest_framework.throttling import ScopedRateThrottle

from backend.client_ip import get_client_ip


class ClientIPScopedRateThrottle(ScopedRateThrottle):
    """``ScopedRateThrottle`` keyed by the real client IP, not the raw XFF.

    Rates are still read from ``DEFAULT_THROTTLE_RATES`` by ``throttle_scope``
    (the class attribute ``THROTTLE_RATES`` is the one DRF already holds, so
    tests patching ``ScopedRateThrottle.THROTTLE_RATES`` reach it as well).
    """

    def get_ident(self, request):
        return get_client_ip(request)
