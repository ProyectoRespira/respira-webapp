"""Shared OpenAPI (drf-spectacular) pieces for the institutional panel API.

Schema-only: nothing here runs on a request. The error responses are declared
once so every panel endpoint describes the same failure the same way, and so
the descriptions stay true to what DRF actually answers with this project's
settings:

- No ``401``. DRF's default authenticators are session first, then basic, and
  the first one decides the challenge; ``SessionAuthentication`` has none, so
  a request without a session is refused with ``403`` like any other denial.
- Errors raised by DRF carry ``{"detail": "..."}``; validation errors are an
  object keyed by field (``non_field_errors`` for whole-payload ones).
"""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiResponse
from rest_framework import serializers

PANEL_TAG = "Institutional Dashboard"


class ErrorDetailSerializer(serializers.Serializer):
    """The body DRF sends for a refused request (403, 404, 429)."""

    detail = serializers.CharField()


FORBIDDEN = OpenApiResponse(
    ErrorDetailSerializer,
    description=(
        "No session, or the account is not linked to an institution. "
        "Session authentication answers 403 rather than 401 when there is no "
        "session. The endpoints that also take the mobile app's token answer "
        "401 instead, but only to a request that sent `Authorization: Token` "
        "with an unknown, revoked or expired token."
    ),
    examples=[
        OpenApiExample(
            "Not logged in",
            value={"detail": "Authentication credentials were not provided."},
            response_only=True,
        ),
        OpenApiExample(
            "No institution",
            value={"detail": "You do not have access to the institutional dashboard."},
            response_only=True,
        ),
    ],
)

FORBIDDEN_ADMIN_ONLY = OpenApiResponse(
    ErrorDetailSerializer,
    description=(
        "No session, no institution, or the caller is a `member` of the "
        "institution: only an `admin` may write."
    ),
    examples=[
        OpenApiExample(
            "Member",
            value={
                "detail": (
                    "Only an administrator of your institution can make this change."
                )
            },
            response_only=True,
        ),
    ],
)

NO_SENSOR = OpenApiResponse(
    ErrorDetailSerializer,
    description=(
        "The institution has no sensor under a valid contract (active, "
        "started and not ended, by today's date in Paraguay), or `station` is "
        "not one of those sensors."
    ),
    examples=[
        OpenApiExample(
            "No sensor",
            value={"detail": "This institution does not have an assigned sensor."},
            response_only=True,
        ),
    ],
)

VALIDATION_ERROR = OpenApiResponse(
    OpenApiTypes.OBJECT,
    description=(
        "Invalid input. The body maps each offending field (or "
        "`non_field_errors`) to a list of messages."
    ),
    examples=[
        OpenApiExample(
            "Invalid email",
            value={"email": ["Enter a valid email address."]},
            response_only=True,
        ),
    ],
)

THROTTLED = OpenApiResponse(
    ErrorDetailSerializer,
    description="Rate limit for this endpoint reached, counted per client IP.",
    examples=[
        OpenApiExample(
            "Throttled",
            value={
                "detail": "Request was throttled. Expected available in 3540 seconds."
            },
            response_only=True,
        ),
    ],
)
