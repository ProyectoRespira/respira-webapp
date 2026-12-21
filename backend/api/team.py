"""The panel's Team page: who has access to an institution's dashboard.

An institution's admin sees the people linked to it and invites a new one by
email, without going through Respira staff. An invite is the bulk import
(:mod:`api.user_import`) with one row: the same checks, the same lock, the
same account — no password of its own, linked with a role — and the same
invitation email (:mod:`api.invitations`). Bringing in a whole team at once
stays in the Admin's Excel import.

What the import tells staff about an address that is already taken (which
institution holds it) is not repeated here. An admin only learns that the
address cannot be invited from the panel, whether it belongs to another
institution or to an account with no dashboard access at all.
"""

from __future__ import annotations

import logging

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError
from django.db.models.functions import Lower
from drf_spectacular.utils import (
    OpenApiResponse,
    extend_schema,
    extend_schema_field,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import invitations, user_import
from .models import (
    Institution,
    InstitutionRole,
    InstitutionUser,
    get_institution_for_user,
)
from .permissions import IsInstitutionAdmin, IsInstitutionUser

logger = logging.getLogger(__name__)

User = get_user_model()

# The columns' own limits, which the import checks too: an invite that passed
# here but not there would come back as an unexplained conflict.
EMAIL_MAX_LENGTH = User._meta.get_field("email").max_length or 254
NAME_MAX_LENGTH = User._meta.get_field("first_name").max_length or 150

STATUS_ACTIVE = "active"
STATUS_INVITED = "invited"
# Named in `SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"]`: other `status`
# fields in the API would otherwise share, or fight over, its enum's name.
TEAM_MEMBER_STATUS_CHOICES = [
    (STATUS_ACTIVE, "Active"),
    (STATUS_INVITED, "Invitation sent"),
]

EMAIL_UNAVAILABLE = "email_unavailable"
EMAIL_UNAVAILABLE_MESSAGE = (
    "This email cannot be invited from the panel. If this person should have "
    "access, contact Respira."
)


class TeamMemberSerializer(serializers.Serializer):
    """One person with access to the institution's dashboard."""

    id = serializers.UUIDField(source="user.id", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    full_name = serializers.SerializerMethodField(
        help_text="First and last name; an empty string when neither is set."
    )
    role = serializers.ChoiceField(choices=InstitutionRole.choices, read_only=True)
    status = serializers.SerializerMethodField(
        help_text=(
            "`active` once the person has chosen a password, `invited` while "
            "the invitation is still pending."
        )
    )
    date_joined = serializers.DateTimeField(source="user.date_joined", read_only=True)

    def get_full_name(self, obj: InstitutionUser) -> str:
        return obj.user.get_full_name().strip()

    @extend_schema_field(serializers.ChoiceField(choices=TEAM_MEMBER_STATUS_CHOICES))
    def get_status(self, obj: InstitutionUser) -> str:
        # An unusable password is how every way of granting access creates
        # the account; choosing one through the invitation link is activation.
        return STATUS_ACTIVE if obj.user.has_usable_password() else STATUS_INVITED


class TeamInviteResultSerializer(TeamMemberSerializer):
    invitation_sent = serializers.SerializerMethodField(
        help_text=(
            "Whether the invitation email went out with this request. `false` "
            "when the person already had access (nothing is sent) or when the "
            "email could not be delivered; they can still ask for a new link "
            "from the login page («¿Sos nuevo en la plataforma?»)."
        )
    )

    def get_invitation_sent(self, obj) -> bool:
        return bool(self.context.get("invitation_sent", False))


class TeamInviteSerializer(serializers.Serializer):
    """Who to invite. Only the email is required."""

    email = serializers.EmailField(max_length=EMAIL_MAX_LENGTH)
    first_name = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=NAME_MAX_LENGTH,
    )
    last_name = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=NAME_MAX_LENGTH,
    )
    role = serializers.ChoiceField(
        choices=InstitutionRole.choices,
        default=user_import.DEFAULT_ROLE,
        help_text="Defaults to `member`, who can read the panel but not write to it.",
    )


def _unavailable() -> Response:
    return Response(
        {"detail": EMAIL_UNAVAILABLE_MESSAGE, "code": EMAIL_UNAVAILABLE},
        status=status.HTTP_409_CONFLICT,
    )


def _log_invitation(request, institution: Institution, link: InstitutionUser) -> None:
    """Records the new access in the institution's Admin history.

    So staff looking at an institution can tell who gave whom access to its
    dashboard, the same place an Excel import leaves its trace.
    """
    LogEntry.objects.create(
        user_id=request.user.pk,
        content_type=ContentType.objects.get_for_model(Institution),
        object_id=str(institution.pk),
        object_repr=str(institution)[:200],
        action_flag=CHANGE,
        change_message=(
            f"Invited {link.user.email} as {link.role} from the institution panel."
        ),
    )


@extend_schema(tags=["Institutional Dashboard"])
class InstitutionTeamView(APIView):
    """``/api/institution/team/`` — list the team (GET) and invite (POST)."""

    # `IsInstitutionAdmin` lets every institution user read and only admins
    # write, the same split as the action history.
    permission_classes = [IsAuthenticated, IsInstitutionUser, IsInstitutionAdmin]
    throttle_scope = "institution_team_invite"

    def get_throttles(self):
        # Only the invite sends mail; reading the list is not counted. DRF
        # checks throttles after permissions, so a member's refused POST does
        # not spend anybody's budget either.
        if self.request.method == "POST":
            return [ScopedRateThrottle()]
        return []

    @extend_schema(
        summary="List the people with access to the caller's institution panel",
        description=(
            "Every active account linked to the caller's institution, ordered "
            "by email. `status` is `invited` until the person chooses a "
            "password through the invitation link, `active` afterwards. "
            "Accounts deactivated by Respira staff are left out: they no "
            "longer have access."
        ),
        responses=TeamMemberSerializer(many=True),
    )
    def get(self, request, *args, **kwargs):
        institution = get_institution_for_user(request.user)
        links = (
            InstitutionUser.objects.filter(
                institution=institution, user__is_active=True
            )
            .select_related("user")
            .order_by(Lower("user__email"), "pk")
        )
        return Response(TeamMemberSerializer(links, many=True).data)

    @extend_schema(
        summary="Invite a person to the caller's institution panel",
        description=(
            "Creates an account for `email` with no password, links it to the "
            "caller's institution with `role` (default `member`) and emails "
            "the invitation to create a password — the same email and link as "
            "every other way of granting access.\n\n"
            "- **201**: invited. `invitation_sent` is `false` if the email "
            "could not be delivered; the account exists and the person can "
            "ask for a new link from the login page.\n"
            "- **200**: the address already has access to this institution. "
            "Nothing changes (its role is kept) and nothing is sent.\n"
            "- **409** (`code: email_unavailable`): the address belongs to an "
            "account that cannot be invited from the panel — another "
            "institution's, or one without dashboard access. The answer does "
            "not say which.\n\n"
            "Emails are matched case-insensitively. Only an `admin` of the "
            "institution may invite (a `member` gets 403). Rate limited per "
            "user (`BACKEND_TEAM_INVITE_THROTTLE`)."
        ),
        request=TeamInviteSerializer,
        responses={
            201: TeamInviteResultSerializer,
            200: TeamInviteResultSerializer,
            400: OpenApiResponse(description="Invalid email, name or role."),
            403: OpenApiResponse(description="The caller is not an admin."),
            409: OpenApiResponse(
                response=inline_serializer(
                    name="TeamInviteUnavailable",
                    fields={
                        "detail": serializers.CharField(),
                        "code": serializers.ChoiceField(choices=[EMAIL_UNAVAILABLE]),
                    },
                ),
                description="The email cannot be invited from the panel.",
            ),
            429: OpenApiResponse(description="Too many invitations; try later."),
        },
    )
    def post(self, request, *args, **kwargs):
        institution = get_institution_for_user(request.user)
        serializer = TeamInviteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            # One row through the import: its validation, under its lock.
            rows, created = user_import.create_users(
                institution,
                [
                    {
                        "row": 1,
                        "email": data["email"],
                        "first_name": data["first_name"],
                        "last_name": data["last_name"],
                        "role": data["role"],
                    }
                ],
            )
        except IntegrityError:
            # The same address, in another capitalisation, was registered
            # between the check and the insert. Nothing was written.
            return _unavailable()
        row = rows[0]

        if row.status == user_import.SKIP:
            link = (
                InstitutionUser.objects.filter(
                    institution=institution, user__email__iexact=row.email
                )
                .select_related("user")
                .first()
            )
            if link is None or not link.user.is_active:
                # Staff took this person's access away; restoring it is not
                # the panel's call.
                return _unavailable()
            return Response(
                TeamInviteResultSerializer(
                    link, context={"invitation_sent": False}
                ).data,
                status=status.HTTP_200_OK,
            )

        if row.status != user_import.CREATE:
            # The only errors left once the serializer has passed are about an
            # existing account; the import's message names the institution
            # holding it, which is staff-only.
            return _unavailable()

        link = created[0].institution_user
        _log_invitation(request, institution, link)
        try:
            invitations.send_institution_invitation(
                link.user, institution, request=request
            )
        except Exception:
            # The account is created either way; the person can ask for a new
            # link from the login page, so this is reported, not raised.
            logger.exception("Failed to send a team invitation from the panel")
            sent = False
        else:
            sent = True
        return Response(
            TeamInviteResultSerializer(link, context={"invitation_sent": sent}).data,
            status=status.HTTP_201_CREATED,
        )
