"""Token login for the mobile app: ``POST`` / ``DELETE /api/auth/token/``.

The web panel signs in with a session cookie (``InstitutionViewSet.login``);
a native app has no cookie jar it can rely on and no CSRF token to send, so it
gets a token instead and sends it as ``Authorization: Token <key>``. Same
people, same credentials, same lockout: the login reuses
``InstitutionLoginSerializer``, which goes through ``authenticate()`` and so
through django-axes exactly like the web login does.

What a token is good for is decided view by view (``TokenOrSessionMixin``):
only the institutional endpoints the app reads accept one. Public endpoints
never needed authentication, and the backoffice and the user API stay
session-only, so a token lifted from a phone opens the institution panel's
data and nothing else.

Lifetime. DRF's ``Token`` never expires on its own, so this module adds an
absolute lifetime (``MOBILE_TOKEN_TTL_DAYS``, counted from ``created``): an
expired token is refused with 401 and deleted on use. ``Token`` is one row per
user, so every device signed in to the same account shares it — a second
login reuses the live token rather than replacing it (replacing it would sign
the first phone out every time somebody else logs in), and logging out
anywhere signs every device out. A login after expiry issues a new one.

Revocation beyond logout happens here too (``_revoke_*`` receivers below):
the token dies when the account is deactivated, when its password changes —
as Django already does for sessions — and when the user is removed from their
institution, so the app sees a 401 and drops back to signed out instead of
holding a token that only earns 403s.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model, user_logged_in, user_logged_out
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import exceptions, serializers, status
from rest_framework.authentication import TokenAuthentication, get_authorization_header
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.views import APIView

from .models import InstitutionUser, get_institution_for_user
from .serializers import InstitutionLoginSerializer, InstitutionSerializer

User = get_user_model()

NO_INSTITUTION_MESSAGE = (
    "This account does not have access to an institutional dashboard."
)


def token_ttl() -> timedelta:
    return timedelta(days=settings.MOBILE_TOKEN_TTL_DAYS)


def token_expires_at(token: Token):
    return token.created + token_ttl()


def token_is_expired(token: Token, now=None) -> bool:
    return (now or timezone.now()) >= token_expires_at(token)


class ExpiringTokenAuthentication(TokenAuthentication):
    """DRF's ``TokenAuthentication`` plus an absolute lifetime.

    The inactive-user check is DRF's own (``authenticate_credentials``
    refuses a token whose user has ``is_active`` off). An expired token is
    deleted as it is refused, so the table does not keep dead credentials
    for accounts that come back.
    """

    def authenticate_credentials(self, key):
        user, token = super().authenticate_credentials(key)
        if token_is_expired(token):
            token.delete()
            raise exceptions.AuthenticationFailed("Token has expired.")
        return user, token


def _sends_token(request) -> bool:
    header = get_authorization_header(request).split()
    return bool(header) and header[0].lower() == b"token"


class TokenOrSessionMixin:
    """Accept ``Authorization: Token`` on a view that already takes the session.

    Token first, so a request carrying a token is decided by it alone: a
    session cookie the HTTP client happens to hold is never consulted, and
    neither is its CSRF check (a header the browser does not attach on its
    own needs none). Without the header the request falls through to the
    project's default classes, and the web panel behaves exactly as before.

    ``get_authenticate_header`` is what keeps "exactly as before" true for
    the status code too. DRF answers 401 only when the *first* authenticator
    names a ``WWW-Authenticate`` scheme, and 403 otherwise; with the token
    class first, every anonymous browser request would turn from 403 into
    401. So the ``Token`` scheme is announced only to callers that sent a
    token — the app, which treats 401 as "signed out, drop the token" — and
    everybody else keeps the 403 the panel's client already handles.
    """

    authentication_classes = [
        ExpiringTokenAuthentication,
        *api_settings.DEFAULT_AUTHENTICATION_CLASSES,
    ]

    def get_authenticate_header(self, request):
        uses_tokens = any(
            isinstance(authenticator, TokenAuthentication)
            for authenticator in request.authenticators
        )
        if uses_tokens and _sends_token(request):
            return ExpiringTokenAuthentication.keyword
        return None


# For the actions of a token-accepting view that are about the *session*
# itself (logging in and out of the web panel) or that run before anyone is
# signed in (password recovery). A token must neither sign a session out nor,
# when stale, get in the way of asking for a reset link.
SESSION_AUTHENTICATION_CLASSES = list(api_settings.DEFAULT_AUTHENTICATION_CLASSES)


def issue_token(user) -> Token:
    """The user's live token, or a fresh one when there is none or it expired.

    The user row is locked so two first logins at once (the app retrying a
    slow request, say) cannot both try to insert the one token a user may
    have.
    """
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()
        token = Token.objects.filter(user=user).first()
        if token is not None and not token_is_expired(token):
            return token
        if token is not None:
            token.delete()
        return Token.objects.create(user=user)


class MobileTokenSerializer(serializers.Serializer):
    token = serializers.CharField(
        help_text="Send as `Authorization: Token <token>` on every request."
    )
    expires_at = serializers.DateTimeField(
        help_text=(
            "When the token stops working. Absolute, not extended by use: "
            "after it the app has to log in again."
        )
    )
    institution = InstitutionSerializer()


class MobileTokenView(APIView):
    """``/api/auth/token/`` — log the mobile app in (POST) and out (DELETE)."""

    def get_authenticators(self):
        # Logging in authenticates nobody: an expired token the app still
        # holds, or a cookie its HTTP stack kept, must not turn a login into
        # a 401 or a CSRF failure. Logging out is by the token alone, so a
        # web session can never reach it.
        if getattr(self.request, "method", "") == "DELETE":
            return [ExpiringTokenAuthentication()]
        return []

    def get_permissions(self):
        if getattr(self.request, "method", "") == "DELETE":
            return [IsAuthenticated()]
        return [AllowAny()]

    def get_authenticate_header(self, request):
        return ExpiringTokenAuthentication.keyword

    @extend_schema(
        summary="Log in from the mobile app and get an API token",
        description=(
            "Exchanges an institutional user's email and password for a "
            "token, plus the caller's institution (the same body as "
            "`GET /api/institution/me/`), so the app needs no second request "
            "to draw its first screen. Send the token as "
            "`Authorization: Token <token>`; it is accepted by the "
            "institutional endpoints (`/api/institution/me/`, `stations/`, "
            "`dashboard/`, `readings/`, `environment/`, `alerts/`, "
            "`notifications/`, `/api/action-logs/`) and by nothing else.\n\n"
            "- `400` — wrong email or password. Also what an unknown address, "
            "a deactivated account and an account whose password has not "
            "been created yet (still on its invitation link) get, with the "
            "same body, so the endpoint does not tell which addresses exist.\n"
            "- `403` — the credentials are right but the account is not linked "
            "to an institution.\n"
            "- `429` — too many failed attempts for this email from this "
            "network (django-axes, the same lockout as the web login); wait "
            "and retry.\n\n"
            "The token lasts `MOBILE_TOKEN_TTL_DAYS` from when it was issued "
            "(`expires_at`). Every device signed in to the same account "
            "shares one token: logging in again while it is valid returns the "
            "same one. It is revoked by logging out, by a password change, by "
            "deactivating the account and by removing the user from their "
            "institution; any of those make the next request a 401."
        ),
        request=InstitutionLoginSerializer,
        responses={
            200: MobileTokenSerializer,
            400: OpenApiResponse(description="Invalid email or password."),
            403: OpenApiResponse(description="No institutional access."),
            429: OpenApiResponse(description="Locked out after failed attempts."),
        },
        auth=[],
        tags=["Institutional Dashboard"],
    )
    def post(self, request, *args, **kwargs):
        serializer = InstitutionLoginSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]

        institution = get_institution_for_user(user)
        if institution is None:
            raise PermissionDenied(NO_INSTITUTION_MESSAGE)

        token = issue_token(user)
        # What `auth_login` sends for the web login, minus the session: it
        # updates `last_login` and lets axes clear the failures it counted
        # (`AXES_RESET_ON_SUCCESS`) and record the access.
        user_logged_in.send(sender=user.__class__, request=request, user=user)
        # `role` and `user` in the institution body are read from the caller.
        request.user = user
        return Response(
            MobileTokenSerializer(
                {
                    "token": token.key,
                    "expires_at": token_expires_at(token),
                    "institution": institution,
                },
                context={"request": request},
            ).data
        )

    @extend_schema(
        summary="Log the mobile app out (revoke its token)",
        description=(
            "Deletes the token sent in `Authorization`. The token is shared "
            "by every device signed in to the account, so all of them are "
            "signed out. A token that is already invalid or expired gets 401; "
            "the app can drop it either way."
        ),
        request=None,
        responses={204: None},
        tags=["Institutional Dashboard"],
    )
    def delete(self, request, *args, **kwargs):
        request.auth.delete()
        user_logged_out.send(
            sender=request.user.__class__, request=request, user=request.user
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- Revocation --------------------------------------------------------------


def revoke_tokens(user_id) -> None:
    Token.objects.filter(user_id=user_id).delete()


@receiver(pre_save, sender=User)
def _note_credential_change(sender, instance, raw=False, update_fields=None, **kw):
    """Flag a save that changes the password or deactivates the account.

    Only flagged here and acted on in ``post_save``, so a save that fails
    leaves the token alone. Skipped for saves that name their fields and
    touch neither, which is what every login does (``last_login``).
    """
    if raw or instance.pk is None:
        return
    if update_fields is not None and not {"password", "is_active"} & set(update_fields):
        return
    previous = (
        sender.objects.filter(pk=instance.pk).values("password", "is_active").first()
    )
    if previous is None:
        return
    instance._revoke_api_tokens = previous["password"] != instance.password or (
        previous["is_active"] and not instance.is_active
    )


@receiver(post_save, sender=User)
def _revoke_on_credential_change(sender, instance, raw=False, **kwargs):
    if raw or not getattr(instance, "_revoke_api_tokens", False):
        return
    instance._revoke_api_tokens = False
    revoke_tokens(instance.pk)


@receiver(post_delete, sender=InstitutionUser)
def _revoke_on_institution_removal(sender, instance, **kwargs):
    """No institution, no use for the token: every endpoint it opens is 403.

    Revoked so the app gets a 401, its cue to sign out, rather than a stream
    of 403s it has no way to recover from.
    """
    revoke_tokens(instance.user_id)
