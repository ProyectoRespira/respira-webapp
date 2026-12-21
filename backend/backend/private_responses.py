"""Keep private responses out of every cache but the caller's own (#355).

Institutional data — a sensor's readings, the panel's alerts, a PDF report, the
caller's email — is answered per session. A shared cache in between (a CDN, a
corporate proxy, a future nginx ``proxy_cache``) that stored one of those
responses could serve it to the next visitor of the same URL, and a browser
cache could serve it after logout. So every private response says, whatever
view produced it and whatever its status:

* ``Cache-Control: private, no-store`` — no cache, shared or not, keeps a copy.
  It *replaces* any Cache-Control a view set rather than merging with it, so a
  stray ``max-age`` cannot survive next to it.
* ``Vary: Cookie, Authorization`` — for any cache that ignores ``no-store``,
  the response belongs to the credentials that asked for it.

One middleware decides which responses those are, two ways:

* **By path.** Everything under ``settings.PRIVATE_RESPONSE_PATH_PREFIXES``
  (``/api/institution/``, ``/api/action-logs/``, ``/api/auth/`` ...). This is
  what covers a new endpoint added under one of them with no extra step, and
  the responses no view produced: a 404 for an unknown sub-path, a 403 from
  authentication, a 500.
* **By view**, for a private endpoint outside those prefixes: decorate a
  function view with ``@private_response`` or add ``PrivateResponseMixin`` to
  a class-based (DRF or Django) view.

Public endpoints are untouched: their responses keep whatever caching they had.
"""

from collections.abc import Callable
from typing import Any, TypeVar

from django.conf import settings
from django.http import HttpRequest, HttpResponseBase
from django.utils.cache import patch_vary_headers

PRIVATE_CACHE_CONTROL = "private, no-store"
PRIVATE_VARY = ("Cookie", "Authorization")

# The attribute a view (function, or the class behind `as_view()`) carries to
# opt in, and the one the middleware leaves on the request once it has seen it.
_VIEW_FLAG = "private_response"
_REQUEST_FLAG = "_private_response"

ViewT = TypeVar("ViewT", bound=Callable[..., Any])


def mark_private(response: HttpResponseBase) -> HttpResponseBase:
    """Stamp ``response`` with the private caching headers."""
    response["Cache-Control"] = PRIVATE_CACHE_CONTROL
    # An `Expires` in the future would contradict `no-store` for an HTTP/1.0
    # cache, which reads only that header.
    if "Expires" in response:
        del response["Expires"]
    patch_vary_headers(response, PRIVATE_VARY)
    return response


def private_response(view: ViewT) -> ViewT:
    """Mark a function view as private, wherever its URL lives."""
    setattr(view, _VIEW_FLAG, True)
    return view


class PrivateResponseMixin:
    """Mark a class-based view (DRF ``APIView``/viewset or Django) as private.

    Read from the class that ``as_view()`` was called on, so it holds for
    every action of a viewset, including the error responses DRF renders.
    """

    private_response = True


def _view_is_private(view_func: Callable[..., Any]) -> bool:
    if getattr(view_func, _VIEW_FLAG, False):
        return True
    # DRF's `as_view()` exposes the class as `cls`, Django's as `view_class`.
    view_class = getattr(view_func, "cls", None) or getattr(
        view_func, "view_class", None
    )
    return bool(getattr(view_class, _VIEW_FLAG, False))


def path_is_private(path: str) -> bool:
    """Whether ``path`` falls under one of the private prefixes.

    A prefix covers its sub-paths and also the bare segment followed by a
    format suffix: DRF's router serves ``/api/institution/`` as
    ``/api/institution.json`` too, which a plain ``startswith`` on
    ``/api/institution/`` would let through.
    """
    for prefix in settings.PRIVATE_RESPONSE_PATH_PREFIXES:
        stem = prefix.rstrip("/")
        if path == stem or path.startswith((stem + "/", stem + ".")):
            return True
    return False


class PrivateResponseMiddleware:
    """Apply :func:`mark_private` to every private response."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        response = self.get_response(request)
        if getattr(request, _REQUEST_FLAG, False) or path_is_private(request.path_info):
            mark_private(response)
        return response

    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., Any],
        view_args: Any,
        view_kwargs: Any,
    ) -> None:
        if _view_is_private(view_func):
            setattr(request, _REQUEST_FLAG, True)
        return None
