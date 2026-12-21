from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils.http import urlsafe_base64_decode
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.validators import UniqueValidator
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from .airgradient import AirGradientError, location_id_for_station
from .exports import REPORT_TIME_ZONE
from .models import (
    ActionLog,
    DeviceFollower,
    DeviceInstallation,
    FaqCategory,
    FaqQuestion,
    Institution,
    InstitutionAlert,
    InstitutionAlertRule,
    InstitutionContract,
    InstitutionRole,
    MadesPmLimits,
    PanelSection,
    Regions,
    SensitiveGroup,
    Stations,
    StationReadingsGold,
    UserProfile,
    UserRole,
    faq_localized_map,
    get_institution_contracts,
    get_institution_for_user,
    get_institution_role,
    latest_station_aqi,
    resolve_institution_station,
    user_role,
)
from .public_visibility import public_stations_for
from .push import reachable_device_counts

User = get_user_model()


class RegionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Regions
        fields = [
            "id",
            "name",
            "region_code",
            "bbox",
            "has_weather_data",
            "has_pattern_station",
        ]


class StationSerializer(serializers.ModelSerializer):
    region = RegionSerializer(allow_null=True)
    coordinates = serializers.SerializerMethodField()
    aqi_pm2_5 = serializers.SerializerMethodField()
    supports_public_export = serializers.SerializerMethodField()

    class Meta:
        model = Stations
        fields = [
            "id",
            "name",
            "region",
            "coordinates",
            "is_station_on",
            "is_pattern_station",
            "aqi_pm2_5",
            "supports_public_export",
        ]

    @extend_schema_field(
        serializers.ListField(
            child=serializers.FloatField(allow_null=True),
            min_length=2,
            max_length=2,
        )
    )
    def get_coordinates(self, obj) -> list[float | None]:
        return [obj.latitude, obj.longitude]

    @extend_schema_field(OpenApiTypes.FLOAT)
    def get_aqi_pm2_5(self, obj) -> float | None:
        # Only a reading from on or after the station's publish date: an older
        # one predates the station being public, even if gold still holds it.
        published_from = public_stations_for(self.context.get("request")).publish_from(
            obj.id
        )
        if published_from is None:
            return None
        last_reading = (
            StationReadingsGold.objects.filter(
                station_id=obj.id, date_utc__gte=published_from
            )
            .order_by("-date_utc")
            .first()
        )
        return last_reading.aqi_pm2_5 if last_reading else None

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_supports_public_export(self, obj) -> bool:
        """Whether this sensor's history can be downloaded from its public page.

        True for the sensors Respira operates, which are the only ones whose
        raw measurements we can serve; stations from the other networks reach
        gold through the pipeline but have no raw history behind them.

        Deliberately named for what the visitor gets rather than for how it is
        decided: the public API says a sensor offers a download, not which
        provider stands behind it. The export endpoint makes the same check for
        itself, so this only spares the page from offering a button that would
        404 — it is not what enforces eligibility.
        """
        try:
            location_id_for_station(obj)
        except AirGradientError:
            return False
        return True


class HealthSerializer(serializers.Serializer):
    status = serializers.CharField()


class MapSerializer(serializers.Serializer):
    aqi = serializers.FloatField()
    forecast_6h = serializers.JSONField()
    forecast_12h = serializers.JSONField()


class ForecastSerializer(serializers.Serializer):
    forecast_date = serializers.DateTimeField()
    aqi_level = serializers.JSONField()
    forecast_6h = serializers.JSONField()
    forecast_12h = serializers.JSONField()


class HistorySerializer(serializers.Serializer):
    historical_1d = serializers.JSONField()
    historical_7d = serializers.JSONField()
    historical_30d = serializers.JSONField()


class _RoleAssignmentMixin:
    """Enforce that only a superadmin may assign or modify the superadmin role."""

    def _acting_user(self):
        request = self.context.get("request")
        return getattr(request, "user", None)

    def validate_role(self, value):
        acting_user = self._acting_user()
        acting_is_superadmin = (
            acting_user is not None and user_role(acting_user) == UserRole.SUPERADMIN
        )

        if value == UserRole.SUPERADMIN and not acting_is_superadmin:
            raise serializers.ValidationError(
                "Only a superadmin may assign the superadmin role."
            )

        target = getattr(self, "instance", None)
        if (
            target is not None
            and user_role(target) == UserRole.SUPERADMIN
            and value != UserRole.SUPERADMIN
            and not acting_is_superadmin
        ):
            raise serializers.ValidationError(
                "Only a superadmin may modify a superadmin's role."
            )

        return value


class AdminUserSerializer(serializers.ModelSerializer):
    """Read representation of a platform user (auth user + platform role)."""

    role = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "role",
            "is_active",
            "date_joined",
            "last_login",
        ]
        read_only_fields = fields

    @extend_schema_field(OpenApiTypes.STR)
    def get_role(self, obj) -> str:
        return user_role(obj)


class AdminUserCreateSerializer(_RoleAssignmentMixin, serializers.ModelSerializer):
    """Create a platform user with a hashed password and a unique email."""

    email = serializers.EmailField(
        validators=[
            UniqueValidator(
                queryset=User.objects.all(),
                message="A user with this email already exists.",
            )
        ]
    )
    password = serializers.CharField(
        write_only=True,
        validators=[validate_password],
        style={"input_type": "password"},
    )
    role = serializers.ChoiceField(
        choices=UserRole.choices, required=False, default=UserRole.VIEWER
    )

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "password",
            "first_name",
            "last_name",
            "role",
            "is_active",
        ]

    @transaction.atomic
    def create(self, validated_data):
        role = validated_data.pop("role", UserRole.VIEWER)
        password = validated_data.pop("password")
        email = validated_data["email"]
        # The default Django user requires a username; keep it in sync with email.
        user = User(username=email, **validated_data)
        user.set_password(password)
        user.save()
        UserProfile.objects.create(user=user, role=role)
        return user

    def to_representation(self, instance):
        return AdminUserSerializer(instance, context=self.context).data


class AdminUserUpdateSerializer(_RoleAssignmentMixin, serializers.ModelSerializer):
    """Update profile information, role and status of a platform user."""

    email = serializers.EmailField(
        required=False,
        validators=[
            UniqueValidator(
                queryset=User.objects.all(),
                message="A user with this email already exists.",
            )
        ],
    )
    password = serializers.CharField(
        write_only=True,
        required=False,
        validators=[validate_password],
        style={"input_type": "password"},
    )
    role = serializers.ChoiceField(choices=UserRole.choices, required=False)

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "password",
            "first_name",
            "last_name",
            "role",
            "is_active",
        ]

    @transaction.atomic
    def update(self, instance, validated_data):
        role = validated_data.pop("role", None)
        password = validated_data.pop("password", None)
        email = validated_data.get("email")

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if email:
            instance.username = email
        if password is not None:
            instance.set_password(password)
        instance.save()

        if role is not None:
            profile, _ = UserProfile.objects.update_or_create(
                user=instance, defaults={"role": role}
            )
            # Refresh the cached reverse relation so the response reflects the
            # new role (validate_role may have cached the old profile).
            instance.profile = profile
        return instance

    def to_representation(self, instance):
        return AdminUserSerializer(instance, context=self.context).data


class FaqQuestionSerializer(serializers.ModelSerializer):
    """Serializes a question into the `{ q: {es, en, pt}, a: {...} }` shape the
    frontend already uses for its bundled seed, so the two are interchangeable.

    The Spanish fallback is applied here rather than in the frontend so the rule
    lives in one place; an untranslated question ships Spanish text under every
    language key instead of an empty string.
    """

    q = serializers.SerializerMethodField()
    a = serializers.SerializerMethodField()

    class Meta:
        model = FaqQuestion
        fields = ["id", "q", "a"]

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_q(self, obj):
        return faq_localized_map(obj, "question")

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_a(self, obj):
        return faq_localized_map(obj, "answer")


class FaqCategorySerializer(serializers.ModelSerializer):
    """Serializes a category with its published questions nested.

    ``id`` is the slug, not the primary key: the public page uses it as the
    anchor (``#sensor``), so it must survive rows being recreated.
    """

    id = serializers.CharField(source="slug")
    label = serializers.SerializerMethodField()
    questions = serializers.SerializerMethodField()

    class Meta:
        model = FaqCategory
        fields = ["id", "label", "questions"]

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_label(self, obj):
        return faq_localized_map(obj, "label")

    @extend_schema_field(FaqQuestionSerializer(many=True))
    def get_questions(self, obj):
        published = [q for q in obj.questions.all() if q.is_published]
        return FaqQuestionSerializer(published, many=True).data


class InstitutionContractSerializer(serializers.ModelSerializer):
    """Contract summary nested under the institution's own dashboard view.

    ``station`` is the station's registry id, the same id every other
    payload uses; the contract itself is keyed by ``station_code``.
    """

    station = serializers.IntegerField(
        source="station.id", read_only=True, allow_null=True
    )
    station_name = serializers.CharField(source="station.name", read_only=True)

    class Meta:
        model = InstitutionContract
        fields = [
            "id",
            "station",
            "station_name",
            "contract_status",
            "start_date",
            "end_date",
            "monthly_fee",
            "signed_contract_url",
        ]
        read_only_fields = fields


class PmLimitSerializer(serializers.Serializer):
    """One pollutant's MADES limits in µg/m³; ``null`` = MADES sets no limit."""

    h24 = serializers.FloatField(allow_null=True, help_text="24-hour average limit.")
    annual = serializers.FloatField(allow_null=True, help_text="Annual average limit.")


class MadesLimitsSerializer(serializers.Serializer):
    """PM reference limits from MADES, Resolución 259/2015 (``MadesPmLimits``)."""

    pm25 = PmLimitSerializer()
    pm10 = PmLimitSerializer()


class InstitutionCallerSerializer(serializers.Serializer):
    """Who is looking at the panel: the logged-in user, not the institution."""

    email = serializers.EmailField()
    full_name = serializers.CharField(
        help_text="First and last name; an empty string when neither is set."
    )


class InstitutionSerializer(serializers.ModelSerializer):
    """Self-service representation of an institution for its own dashboard.

    Distinct from any future backoffice serializer: this is what an
    institutional user sees about *their own* institution, so it never nests
    other institutions' data.
    """

    institution_type = serializers.SerializerMethodField(
        help_text=(
            "The type's code: `colegio` and `industria` get their own wording "
            "in the panel. An empty string when the institution has no type."
        )
    )
    sections = serializers.SerializerMethodField(
        help_text=(
            "The panel pages to show, in display order: the institution's own "
            "list when it has one, otherwise its type's. Never empty."
        )
    )
    contract = serializers.SerializerMethodField(
        help_text=(
            "The first entry of `contracts`, kept for single-sensor clients. "
            "Null when the institution has no contract."
        )
    )
    contracts = serializers.SerializerMethodField(
        help_text="Every sensor the institution leases, ordered by station name."
    )
    role = serializers.SerializerMethodField(
        help_text=(
            "The caller's role in this institution: `admin` may write to the "
            "panel, `member` only reads it."
        )
    )
    user = serializers.SerializerMethodField(
        help_text="The logged-in caller, for the panel's user card."
    )
    limits = serializers.SerializerMethodField(
        help_text=(
            "MADES PM reference limits (µg/m³). A `null` limit is not confirmed yet."
        )
    )

    class Meta:
        model = Institution
        fields = [
            "id",
            "legal_name",
            "display_name",
            "institution_type",
            "sections",
            "contact_name",
            "contact_email",
            "contact_phone",
            "address",
            "city",
            "contract",
            "contracts",
            "role",
            "user",
            "limits",
        ]
        read_only_fields = fields

    def get_institution_type(self, obj) -> str:
        """The code, kept a flat string as it was when the type was free text."""
        kind = obj.institution_type
        return kind.code if kind is not None else ""

    @extend_schema_field(
        serializers.ListField(
            child=serializers.ChoiceField(choices=PanelSection.choices)
        )
    )
    def get_sections(self, obj):
        return obj.panel_sections()

    @extend_schema_field(
        serializers.ChoiceField(choices=InstitutionRole.choices, allow_null=True)
    )
    def get_role(self, obj):
        """The *caller's* role in this institution, not a property of it.

        Read from the request's user, so it needs the request in the context;
        without one (a serializer built outside a view) it is ``None`` rather
        than a guess. Clients hide the panel's writes for ``"member"``.
        """
        request = self.context.get("request")
        return get_institution_role(getattr(request, "user", None))

    @extend_schema_field(InstitutionCallerSerializer(allow_null=True))
    def get_user(self, obj):
        """The *caller's* identity, for the panel's user card.

        Like ``role``, read from the request's user and ``None`` without a
        request in the context. ``full_name`` is ``""`` rather than ``null``
        when the account has no name, so a client falls back to the email with
        one truthiness check instead of two.
        """
        user = getattr(self.context.get("request"), "user", None)
        if user is None or not user.is_authenticated:
            return None
        return {"email": user.email, "full_name": user.get_full_name().strip()}

    @extend_schema_field(MadesLimitsSerializer)
    def get_limits(self, obj):
        """MADES reference limits for PM2.5 / PM10, edited in the admin.

        Built by the model rather than through a numeric field, so a
        whole-number limit reaches the client as ``150`` and not ``150.0``, and
        one MADES does not set stays ``null``. One query; all-null if the row is
        missing (see ``MadesPmLimits.current_payload``).
        """
        return MadesPmLimits.current_payload()

    @extend_schema_field(InstitutionContractSerializer(allow_null=True))
    def get_contract(self, obj):
        """The first contract, kept for clients written against one sensor.

        An institution may now hold several, but dropping this field would
        break every caller that reads `institution.contract` — so it keeps
        answering with one: the same one `resolve_institution_station` picks by
        default, which is the sensor a client showing a single contract would
        want. Clients aware of several sensors read `contracts` instead.
        """
        contracts = get_institution_contracts(obj)
        return InstitutionContractSerializer(contracts[0]).data if contracts else None

    @extend_schema_field(InstitutionContractSerializer(many=True))
    def get_contracts(self, obj):
        """Every sensor the institution leases, ordered by station name.

        What the dashboard's sensor selector is built from, and the only
        list a client should trust for "which sensors may I ask about".
        """
        return InstitutionContractSerializer(
            get_institution_contracts(obj), many=True
        ).data


class LoginLockedOut(APIException):
    """429 for a login django-axes refused, so clients can say "wait".

    Axes flags the lockout on the request and leaves the answer to
    ``AxesMiddleware``, but the flag lands on DRF's ``Request`` wrapper, which
    the middleware never sees: a locked-out API login used to come back as the
    same 400 as a wrong password, while the panel's login form already waits
    for a 429 to show its "too many attempts" message. Not an account oracle:
    axes counts failures per email and IP whether or not the email exists.
    """

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = "Too many failed login attempts. Try again later."
    default_code = "locked_out"


class InstitutionLoginSerializer(serializers.Serializer):
    """Validates institutional-dashboard login credentials.

    Authenticates through the platform's existing ``authenticate()`` call —
    same ``AUTHENTICATION_BACKENDS`` (including axes lockout), same
    ``accounts.User`` model and password hasher as the admin login — so this
    is a new entry point, not a new authentication mechanism.

    Whether the authenticated user actually has an institution to access is
    checked in the view rather than here, so that case can be rejected with
    403 instead of being folded into the 400 this raises for bad credentials.
    """

    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, style={"input_type": "password"})

    def validate(self, attrs):
        request = self.context.get("request")
        user = authenticate(
            request, username=attrs["email"], password=attrs["password"]
        )
        if user is None and getattr(request, "axes_locked_out", False):
            raise LoginLockedOut()
        if user is None or not user.is_active:
            raise serializers.ValidationError("Invalid email or password.")
        attrs["user"] = user
        return attrs


class InstitutionPasswordResetSerializer(serializers.Serializer):
    """Accepts the email a password reset was requested for.

    Deliberately does nothing beyond validating the address' shape. Whether an
    account exists is decided (and acted on) in the view, which answers the same
    way either way — see ``InstitutionViewSet.password_reset``. Rejecting an
    unknown address here would turn this endpoint into an account oracle.
    """

    email = serializers.EmailField()


class InstitutionPasswordResetConfirmSerializer(serializers.Serializer):
    """Validates a reset link and the new password chosen through it.

    The token machinery is Django's own
    (``default_token_generator`` + ``urlsafe_base64`` uid), so an expired,
    tampered-with or already-used link fails here exactly as it would in the
    admin flow: ``check_token`` hashes the user's current password and
    ``last_login`` into the token, so consuming a link invalidates it.

    Password rules come from ``AUTH_PASSWORD_VALIDATORS`` via
    ``validate_password``, the same pipeline the admin and the user API use.
    """

    uid = serializers.CharField()
    token = serializers.CharField()
    new_password = serializers.CharField(
        write_only=True, style={"input_type": "password"}
    )

    default_error_messages = {
        "invalid_link": "This password reset link is invalid or has expired.",
    }

    def _user_from_uid(self, uid: str):
        try:
            pk = urlsafe_base64_decode(uid).decode()
            return User.objects.get(pk=pk)
        except (
            TypeError,
            ValueError,
            OverflowError,
            # `User.pk` is a UUID, so a decodable-but-nonsensical uid fails in
            # the field's `to_python` rather than as a plain ValueError.
            DjangoValidationError,
            User.DoesNotExist,
        ):
            return None

    def validate(self, attrs):
        user = self._user_from_uid(attrs["uid"])
        # One message for every way a link can be unusable — a decodable uid
        # that maps to no user would otherwise confirm which ids exist.
        if (
            user is None
            or not user.is_active
            or not default_token_generator.check_token(user, attrs["token"])
        ):
            self.fail("invalid_link")

        # Run the validators against the target user so the ones that compare
        # the password to account attributes (similarity) have something to
        # compare with. Errors are re-raised under `new_password` so the form
        # can put them next to the field the visitor has to fix.
        try:
            validate_password(attrs["new_password"], user=user)
        except DjangoValidationError as error:
            raise serializers.ValidationError(
                {
                    "new_password": error.messages,
                    # Django's messages are English whatever the client speaks.
                    # The codes are stable identifiers a client can map onto its
                    # own copy — which is what the Spanish reset page does.
                    "new_password_codes": [
                        item.code for item in error.error_list if item.code
                    ],
                }
            )

        attrs["user"] = user
        return attrs

    def save(self, **kwargs):
        user = self.validated_data["user"]
        user.set_password(self.validated_data["new_password"])
        user.save(update_fields=["password"])
        return user


class InstitutionAlertSerializer(serializers.ModelSerializer):
    """Read-only view of an alert recorded for the caller's own institution.

    Read-only on purpose: alerts record that a threshold was crossed, so they
    are produced by the platform (today from the admin, later by an alert
    generator) and only ever consulted by an institution — never authored by
    one. Exposing them is what lets the dashboard offer "which alert does this
    action respond to?" instead of leaving ``ActionLog.alert`` writable with no
    way for a client to discover a valid value.
    """

    station = serializers.IntegerField(source="station_id", read_only=True)
    station_name = serializers.CharField(source="station.name", read_only=True)
    is_resolved = serializers.SerializerMethodField()

    class Meta:
        model = InstitutionAlert
        fields = [
            "id",
            "station",
            "station_name",
            "aqi_value",
            "alert_threshold",
            "triggered_at",
            "resolved_at",
            "is_resolved",
        ]
        read_only_fields = fields

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_is_resolved(self, obj) -> bool:
        """``resolved_at`` is left empty while the event is still ongoing."""
        return obj.resolved_at is not None


class InstitutionAlertRuleSerializer(serializers.ModelSerializer):
    """An institution's own alert rule, as the panel lists and creates it.

    Create and read only. ``institution`` is never a field: it is taken from
    the caller's session, so a rule can only ever be created for the caller's
    own institution. ``is_active`` may be set when creating (a rule created
    paused), but after that it changes only through the view's ``pause`` /
    ``resume`` actions — the panel has no edit form, and a serializer that
    accepted partial updates would quietly become one.

    The read-only state fields answer the panel's "who receives it, and has it
    gone off?" without a second request:

    * ``recipient_devices`` — devices that would receive this rule's
      notification right now: the station's followers in the mobile app that
      hold a push token. Followers are anonymous installations, so a count is
      all there is to show.
    * ``is_firing`` / ``last_notified_at`` — whether the rule is holding an
      episode open (it notified and the air has not yet fallen back through
      the rearm band), and when it last notified.
    """

    # The AQI scale tops out at 500 and a rule fires on a reading *strictly*
    # above its threshold, so 500 or more could never fire; 0 would fire on
    # practically every reading. Both are refused here rather than saved as a
    # rule that silently never (or always) goes off. The model stays looser on
    # purpose, so existing rows and the admin are unaffected.
    THRESHOLD_MIN = 1
    THRESHOLD_MAX = 499

    # The station's id in, its id out, like ``ActionLogSerializer``: the id is
    # resolved only among the caller's own contracted sensors
    # (``validate_station``) and the rule stores that contract's code. A
    # station that exists but belongs to another institution fails exactly
    # like one that does not exist at all. With shared sensors there is no
    # unique index keeping institutions apart, so this is what does.
    station = serializers.IntegerField(source="station_id")
    station_name = serializers.CharField(source="station.name", read_only=True)
    threshold = serializers.IntegerField(
        min_value=THRESHOLD_MIN,
        max_value=THRESHOLD_MAX,
        help_text=(
            "AQI value above which the station's followers are notified "
            f"({THRESHOLD_MIN}–{THRESHOLD_MAX})."
        ),
    )
    is_firing = serializers.SerializerMethodField(
        help_text=(
            "Whether the rule has notified and the air has not yet fallen back "
            "below the re-arm band, so it will not notify again until it does."
        )
    )
    last_notified_at = serializers.SerializerMethodField(
        help_text="When the rule last notified; `null` if it never has."
    )
    recipient_devices = serializers.SerializerMethodField(
        help_text=(
            "How many devices would receive this rule's notification now: "
            "the sensor's followers in the mobile app that can receive pushes."
        )
    )

    class Meta:
        model = InstitutionAlertRule
        fields = [
            "id",
            "station",
            "station_name",
            "threshold",
            "push_title",
            "push_body",
            "is_active",
            "is_firing",
            "last_notified_at",
            "recipient_devices",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {
            "push_body": {
                "help_text": (
                    "Notification body. `{station}` is replaced with the "
                    "station's name when it is sent."
                )
            },
            "is_active": {
                "help_text": (
                    "Whether the rule is running (`true`) or paused (`false`). "
                    "Defaults to `true` on create."
                )
            },
        }

    def _institution(self):
        """The caller's institution, resolved from the request — never the payload."""
        institution = self.context.get("institution")
        if institution is not None:
            return institution
        request = self.context.get("request")
        return get_institution_for_user(getattr(request, "user", None))

    def _state(self, obj):
        # A rule that has never been evaluated has no state row yet; it is
        # idle, which is what the defaults below report.
        return getattr(obj, "state", None)

    def validate_station(self, value):
        """Resolve the posted id among the caller's contracted sensors only."""
        station = resolve_institution_station(self._institution(), value)
        if station is None:
            raise serializers.ValidationError(
                "This station is not assigned to your institution."
            )
        return station

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_is_firing(self, obj) -> bool:
        state = self._state(obj)
        return bool(state and state.is_firing)

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_notified_at(self, obj):
        state = self._state(obj)
        if state is None or state.last_notified_at is None:
            return None
        return serializers.DateTimeField().to_representation(state.last_notified_at)

    @extend_schema_field(OpenApiTypes.INT)
    def get_recipient_devices(self, obj) -> int:
        # A list passes every station's count in at once (one grouped query);
        # a single rule — created, paused, resumed — counts its own station.
        code = obj.station_code
        counts = self.context.get("recipient_devices")
        if counts is None:
            counts = reachable_device_counts([code])
        return counts.get(code, 0)

    def validate(self, attrs):
        """Refuse a second rule at the same threshold on the same sensor.

        The model's unique constraint includes ``institution``, which is not a
        serializer field, so DRF cannot derive this check from it; without it
        the duplicate would surface as a 500 from the database instead of a
        400 naming the field. Scoped to the caller's own rules: another
        institution sharing the sensor may hold a rule at the same threshold.
        """
        # `station` arrives under its source, `station_id`, already resolved
        # to the caller's contracted station by `validate_station`.
        station = attrs.pop("station_id")
        attrs["station"] = station
        duplicate = InstitutionAlertRule.objects.filter(
            institution=self._institution(),
            station_code=station.station_code,
            threshold=attrs["threshold"],
        ).exists()
        if duplicate:
            raise serializers.ValidationError(
                {"threshold": ("This sensor already has an alert at this threshold.")}
            )
        return attrs

    def create(self, validated_data):
        validated_data["institution"] = self._institution()
        try:
            # Its own savepoint, so a lost race with a concurrent create is a
            # 400 like the check above instead of a broken transaction.
            with transaction.atomic():
                return super().create(validated_data)
        except IntegrityError:
            raise serializers.ValidationError(
                {"threshold": "This sensor already has an alert at this threshold."}
            )


class InstitutionNotificationSerializer(serializers.Serializer):
    """One notification sent about an institution's own sensor.

    A plain ``Serializer`` rather than a ``ModelSerializer`` because there is no
    single model behind it: what an institution experiences as "a notification"
    is produced by two different tables with two different shapes —
    :class:`InstitutionAlert` for the AQI-triggered ones and
    :class:`PushBroadcast` for the manual, operational ones. The view normalises
    both into the dicts this serializes, so the dashboard reads one ordered list
    instead of having to merge two feeds itself.

    Read-only throughout: notifications are produced by the platform (the
    scheduled sender, or an operator in the admin) and only ever consulted by an
    institution — never authored by one from the dashboard.

    Everything specific to the AQI path (``aqi``, ``aqi_category``,
    ``aqi_category_label``, ``alert_threshold``, ``alert``) is nullable, because
    a manual announcement — "no hay clases mañana" — has no reading behind it.
    Clients must key off ``type`` rather than assume any of those are present.
    """

    TYPE_AQI = "aqi"
    TYPE_GENERAL = "general"

    # Prefixed with its source table ("alert-12", "broadcast-7") so the merged
    # list has stable, collision-free keys: the two tables number their rows
    # independently, so a bare pk would repeat across the feed.
    id = serializers.CharField(read_only=True)
    type = serializers.ChoiceField(
        choices=((TYPE_AQI, "AQI-triggered"), (TYPE_GENERAL, "General/manual")),
        read_only=True,
    )
    title = serializers.CharField(read_only=True)
    body = serializers.CharField(read_only=True)
    sent_at = serializers.DateTimeField(read_only=True)

    station = serializers.IntegerField(read_only=True, allow_null=True)
    station_name = serializers.CharField(read_only=True, allow_null=True)

    aqi = serializers.FloatField(read_only=True, allow_null=True)
    aqi_category = serializers.CharField(read_only=True, allow_null=True)
    aqi_category_label = serializers.CharField(read_only=True, allow_null=True)
    alert_threshold = serializers.IntegerField(read_only=True, allow_null=True)

    # The `InstitutionAlert` row this notification came from, when it came from
    # one. Exposed so a client can tie a notification back to the alert an
    # `ActionLog` entry responds to — the two features name the same event.
    alert = serializers.IntegerField(read_only=True, allow_null=True)


STATION_NOT_YOURS = "This station is not assigned to your institution."
ALERT_NOT_YOURS = "This alert does not belong to your institution."


class ActionLogSerializer(serializers.ModelSerializer):
    """Create and read the actions an institution recorded.

    A single serializer for both directions: the fields a client must not
    control — ``institution`` and ``timestamp`` — are read-only, so they are
    ignored if posted and assigned by the backend instead. That is what makes
    "the client cannot create a record on behalf of another institution" a
    property of the serializer rather than a check the view has to remember.

    ``station`` and ``alert`` *are* writable, so both are validated against the
    caller's own institution below; the caller's institution comes from the
    request (via the view's context), never from the payload.
    """

    institution_name = serializers.SerializerMethodField()
    # The station's id in, its id out, as before the cutover. In between it
    # is resolved against the caller's own contracts (``validate_station``)
    # and stored as the contract's code.
    station = serializers.IntegerField(source="station_id")
    station_name = serializers.CharField(source="station.name", read_only=True)
    # `alert` stays the writable id; this is the same alert expanded, so a
    # client rendering a list of actions can show which event each one answered
    # without fetching every alert separately and joining them itself.
    alert_detail = InstitutionAlertSerializer(source="alert", read_only=True)

    class Meta:
        model = ActionLog
        fields = [
            "id",
            "institution",
            "institution_name",
            "station",
            "station_name",
            "alert",
            "alert_detail",
            "timestamp",
            "note",
            "aqi",
        ]
        # `aqi` is stamped from the station's latest reading in `create`, like
        # `timestamp` is by the model: what the air was like is a fact the
        # backend records, not something a client gets to state.
        read_only_fields = ["id", "institution", "timestamp", "aqi"]
        # An id that does not exist answers exactly like one that belongs to
        # another institution (see `validate_station` / `validate_alert`).
        # DRF's default, 'Invalid pk "7" - object does not exist.', would tell
        # a caller probing ids which ones are somebody else's (#355).
        extra_kwargs = {
            "station": {"error_messages": {"does_not_exist": STATION_NOT_YOURS}},
            "alert": {"error_messages": {"does_not_exist": ALERT_NOT_YOURS}},
        }

    @extend_schema_field(OpenApiTypes.STR)
    def get_institution_name(self, obj) -> str:
        return str(obj.institution)

    def _institution(self):
        """The caller's institution, resolved from the request — never the payload."""
        institution = self.context.get("institution")
        if institution is not None:
            return institution
        request = self.context.get("request")
        return get_institution_for_user(getattr(request, "user", None))

    def validate_station(self, value):
        """Reject a station the caller's institution does not hold a contract for.

        The id is only a name for one of the caller's own contracted stations:
        it is resolved through those contracts, and what is stored is that
        contract's code. A caller with no institution at all resolves to no
        station and lands here too, though in practice ``IsInstitutionUser``
        has already answered that case with a 403.
        """
        station = resolve_institution_station(self._institution(), value)
        if station is None:
            raise serializers.ValidationError(STATION_NOT_YOURS)
        return station

    def validate_alert(self, value):
        if value is None:
            return value
        institution = self._institution()
        if institution is None or value.institution_id != institution.pk:
            raise serializers.ValidationError(ALERT_NOT_YOURS)
        return value

    def validate(self, attrs):
        """Cross-field check: an alert must concern the station being acted on.

        Both fields have already been confirmed to belong to the caller's
        institution individually; this rejects the remaining inconsistent
        combination, where a valid alert is attached to a different station.
        """
        # `station` arrives under its source, `station_id`, already resolved
        # to the caller's contracted station by `validate_station`.
        station = attrs.pop("station_id", None)
        if station is not None:
            attrs["station"] = station
        alert = attrs.get("alert")
        if (
            alert is not None
            and station is not None
            and alert.station_code != station.station_code
        ):
            raise serializers.ValidationError(
                {"alert": "This alert does not belong to the selected station."}
            )
        return attrs

    def create(self, validated_data):
        validated_data["aqi"] = latest_station_aqi(validated_data["station"].id)
        return super().create(validated_data)


class SensitiveGroupSerializer(serializers.ModelSerializer):
    class Meta:
        model = SensitiveGroup
        fields = ["key", "label", "emoji"]
        read_only_fields = fields


class DashboardLocationSerializer(serializers.Serializer):
    city = serializers.CharField(allow_blank=True, allow_null=True)
    specific_location = serializers.CharField(allow_blank=True, allow_null=True)
    latitude = serializers.FloatField(allow_null=True)
    longitude = serializers.FloatField(allow_null=True)


class DashboardSensorSerializer(serializers.Serializer):
    """The institution's assigned sensor, as shown on its dashboard."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=["online", "offline"])
    location = DashboardLocationSerializer()
    last_measurement_at = serializers.DateTimeField(allow_null=True)
    # False for the networks the raw export cannot reach (FIUNA, MADES): the
    # panel hides that download rather than offering one that would 404.
    supports_raw_export = serializers.BooleanField()
    # `StationDetails.model` (e.g. "AirGradient Open Air O-1PST"), for the
    # panel's "name · model" header. Null when the station has no details or
    # the field was left blank.
    model = serializers.CharField(allow_null=True)


class DashboardAirQualitySerializer(serializers.Serializer):
    """Current AQI plus the Proyecto Respira classification for it."""

    aqi = serializers.FloatField()
    category = serializers.CharField()
    category_label = serializers.CharField()
    message = serializers.CharField()
    recommendations = serializers.ListField(child=serializers.CharField())


class DashboardHistoryPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    aqi = serializers.FloatField(allow_null=True)


class InstitutionAlertConfigSerializer(serializers.Serializer):
    """The institution's alert configuration, or a controlled default.

    Backed by a plain dict built in the view rather than the model directly,
    so an institution with no ``InstitutionAlertConfig`` row still gets a
    valid, consistent shape (disabled, no threshold, no groups) instead of a
    missing section.
    """

    is_enabled = serializers.BooleanField()
    alert_threshold = serializers.IntegerField(allow_null=True)
    sensitive_groups = SensitiveGroupSerializer(many=True)


class DashboardAvailableSensorSerializer(serializers.Serializer):
    """One option in the dashboard's sensor selector."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    # AQI of the sensor's latest reading, as a whole number: the same reading
    # the dashboard reports when that sensor is selected. Null with no reading.
    aqi = serializers.IntegerField(allow_null=True)


class DashboardCurrentSerializer(serializers.Serializer):
    """PM concentrations of the sensor's latest hourly reading, in µg/m³.

    The same reading as ``air_quality`` and ``sensor.last_measurement_at``.
    Each value is null when that reading lacks it — both are, when the sensor
    has not reported at all — so the object itself is always present.
    """

    pm25 = serializers.FloatField(allow_null=True)
    pm10 = serializers.FloatField(allow_null=True)


class InstitutionDashboardSerializer(serializers.Serializer):
    """Consolidated payload for the institutional dashboard's single request.

    ``sensor`` is the one being reported on; ``available_sensors`` is every
    sensor the institution may switch to, always including the current one. It
    holds a single entry for an institution leasing one sensor, which is what
    lets a client hide the selector without a second request to find out.
    """

    sensor = DashboardSensorSerializer()
    available_sensors = DashboardAvailableSensorSerializer(many=True)
    air_quality = DashboardAirQualitySerializer(allow_null=True)
    current = DashboardCurrentSerializer()
    history = DashboardHistoryPointSerializer(many=True)
    alert_config = InstitutionAlertConfigSerializer()


class InstitutionReadingPointSerializer(serializers.Serializer):
    """One hour of the series; ``null`` values mark an hour with no reading."""

    # Rendered in Paraguayan time with its offset spelled out
    # ("2026-11-18T00:00:00-03:00"), so a client can group by local hour and
    # day without knowing the zone. It is the start of the hour the reading
    # averages.
    ts = serializers.DateTimeField(default_timezone=REPORT_TIME_ZONE)
    pm25 = serializers.FloatField(allow_null=True)
    pm10 = serializers.FloatField(allow_null=True)


class InstitutionReadingsSerializer(serializers.Serializer):
    """Hourly PM2.5 / PM10 series for one of the institution's sensors."""

    station = serializers.IntegerField()
    period = serializers.ChoiceField(choices=["24h", "7d", "30d"])
    readings = InstitutionReadingPointSerializer(many=True)


class InstitutionEnvironmentPointSerializer(serializers.Serializer):
    """One hour of environmental readings; any metric may be ``null``.

    Named after the respira_private columns, which carry their unit: CO2 in
    ppm, temperature in °C, relative humidity in %. ``voc_index`` and
    ``nox_index`` are Sensirion indices from 1 to 500, where 100 is the
    sensor's own average over the last 24 hours — not concentrations, and
    without a unit.
    """

    # Paraguayan time with its offset, like the PM series.
    ts = serializers.DateTimeField(default_timezone=REPORT_TIME_ZONE)
    co2 = serializers.FloatField(allow_null=True, help_text="ppm")
    voc_index = serializers.FloatField(
        allow_null=True,
        help_text="Index 1–500; 100 = the sensor's own 24 h average.",
    )
    nox_index = serializers.FloatField(
        allow_null=True,
        help_text="Index 1–500; 100 = the sensor's own 24 h average.",
    )
    temperature_c = serializers.FloatField(allow_null=True, help_text="°C")
    humidity = serializers.FloatField(allow_null=True, help_text="%")


class InstitutionEnvironmentSerializer(serializers.Serializer):
    """CO2, VOC, NOx, temperature and humidity for one of the institution's sensors."""

    station = serializers.IntegerField()
    has_data = serializers.BooleanField()
    latest = InstitutionEnvironmentPointSerializer(allow_null=True)
    readings = InstitutionEnvironmentPointSerializer(many=True)


class InstitutionStationLatestSerializer(serializers.Serializer):
    """A station's most recent hour in respira_private; every field null without one."""

    # The start of the hour, in Paraguayan time with its offset, like the
    # readings series.
    date_localtime = serializers.DateTimeField(
        allow_null=True, default_timezone=REPORT_TIME_ZONE
    )
    aqi = serializers.IntegerField(
        allow_null=True, help_text="PM2.5 AQI of that hour, rounded half up."
    )
    aqi_level = serializers.IntegerField(
        allow_null=True, help_text="The pipeline's AQI level of that hour."
    )
    pm2_5 = serializers.FloatField(allow_null=True, help_text="µg/m³")
    pm10 = serializers.FloatField(allow_null=True, help_text="µg/m³")


class InstitutionStationSerializer(serializers.Serializer):
    """One station the caller's institution holds a valid contract for."""

    id = serializers.IntegerField(
        help_text=(
            "Registry station id: what the other institutional endpoints take "
            "as `?station=`."
        )
    )
    code = serializers.CharField(help_text="The station's `station_code`.")
    name = serializers.CharField()
    is_private = serializers.BooleanField(
        help_text=(
            "True when the public API does not show the station right now: "
            "private, scheduled for later, or the publication policy could "
            "not be read."
        )
    )
    has_environment_metrics = serializers.BooleanField(
        help_text=(
            "AirGradient station (code `respira_<locationId>`), the only kind "
            "that reports CO2, VOC, NOx, temperature and humidity "
            "(`/api/institution/environment/`)."
        )
    )
    latest = InstitutionStationLatestSerializer()


class InstitutionStationsSerializer(serializers.Serializer):
    """The caller's institution's stations, by name."""

    stations = InstitutionStationSerializer(many=True)


class DeviceFollowerSerializer(serializers.ModelSerializer):
    """One station a mobile installation follows.

    ``station`` is resolved from the stored ``station_code`` on every read, so
    the id handed to the app is the one that is current *now* — ids move when
    dbt renumbers ``stations``. It is null when the code no longer matches any
    station, which tells the app that sensor is gone rather than silently
    pointing it at whichever station inherited the id.

    The installation id is not echoed back on each row: the caller supplied it,
    and repeating it once per follow is noise.
    """

    station = serializers.SerializerMethodField()
    station_name = serializers.SerializerMethodField()

    class Meta:
        model = DeviceFollower
        fields = [
            "station",
            "station_code",
            "station_name",
            "created_at",
        ]
        read_only_fields = fields

    def _station(self, obj):
        # Cached on the instance so the two method fields below resolve the
        # station once per response instead of querying twice.
        #
        # Only a public station resolves: a followed station that has since
        # been made private reads as gone, so this unauthenticated endpoint
        # does not keep naming it.
        if not hasattr(obj, "_resolved_station"):
            public = public_stations_for(self.context.get("request"))
            obj._resolved_station = (
                public.stations().filter(station_code=obj.station_code).first()
                if obj.station_code
                else None
            )
        return obj._resolved_station

    @extend_schema_field(OpenApiTypes.INT)
    def get_station(self, obj) -> int | None:
        station = self._station(obj)
        return station.id if station else None

    @extend_schema_field(OpenApiTypes.STR)
    def get_station_name(self, obj) -> str | None:
        station = self._station(obj)
        return station.name if station else None


class DeviceInstallationSerializer(serializers.ModelSerializer):
    """The installation itself: its token status and how much it follows.

    The push token is reported as a boolean rather than echoed back. These
    endpoints are unauthenticated, so anyone holding an installation id could
    otherwise read the device's token.
    """

    has_push_token = serializers.SerializerMethodField()
    follow_count = serializers.SerializerMethodField()

    class Meta:
        model = DeviceInstallation
        fields = [
            "installation_id",
            "has_push_token",
            "follow_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_has_push_token(self, obj) -> bool:
        return bool(obj.push_token)

    @extend_schema_field(OpenApiTypes.INT)
    def get_follow_count(self, obj) -> int:
        return obj.follows.count()


class PublicStationField(serializers.PrimaryKeyRelatedField):
    """A station id that must name a station the public API shows right now.

    A private station is rejected exactly like an id that does not exist, so
    the response does not reveal it. ``queryset`` stays declared for the
    OpenAPI schema; validation uses :meth:`get_queryset`, which is read per
    request.
    """

    def get_queryset(self):
        return public_stations_for(self.context.get("request")).stations()


class DeviceFollowerWriteSerializer(serializers.Serializer):
    """Validates a follow request from a mobile installation.

    Not a ``ModelSerializer``: the request speaks in station ids while the row
    stores ``station_code``.

    ``installation_id`` is declared here so it appears in the OpenAPI request
    body, but the view resolves it (header first, then query string, then body)
    before this serializer runs — a request may legitimately carry it in the
    header instead.
    """

    installation_id = serializers.UUIDField(
        required=False,
        help_text=(
            "UUIDv4 identifying the app installation. May be sent in the "
            "X-Installation-Id header instead, which is preferred."
        ),
    )
    station = PublicStationField(
        queryset=Stations.objects.all(),
        help_text="Id of the station to follow.",
    )
    push_token = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Current FCM/APNs token, if the app has one to register alongside "
            "the follow. Send an empty string to clear it."
        ),
    )

    def validate_station(self, value):
        if not value.station_code:
            # A follower row addresses its station by code, so a station the
            # pipeline has not assigned one to cannot be followed at all —
            # same limitation the admin's activate/deactivate action hits.
            raise serializers.ValidationError(
                "This station has no station code yet and cannot be followed."
            )
        return value


class DeviceInstallationWriteSerializer(serializers.Serializer):
    """Registers or refreshes the installation's push token.

    Separate from following, because the OS rotates the token at any time and
    independently of which stations the device follows — and because with
    several follows the token belongs to the installation, not to any one of
    them.
    """

    installation_id = serializers.UUIDField(
        required=False,
        help_text=(
            "UUIDv4 identifying the app installation. May be sent in the "
            "X-Installation-Id header instead, which is preferred."
        ),
    )
    push_token = serializers.CharField(
        allow_blank=True,
        help_text="Current FCM/APNs token. Send an empty string to clear it.",
    )
