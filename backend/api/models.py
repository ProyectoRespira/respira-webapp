import logging
import os
import uuid
from datetime import time
from typing import Any, ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from .aqi import round_aqi
from .gold import ReadOnlyGoldModel

# The respira_control models live in their own module (see its docstring) and
# are imported here so Django registers them with the api app.
from .control import (  # noqa: F401
    EffectiveStationPolicy,
    SourcePublicationPolicy,
    StationCatalog,
    StationIdRegistry,
    StationPublicationPolicy,
    StationPublicationPolicyAudit,
    StationRouting,
    StationRoutingRun,
)

logger = logging.getLogger(__name__)


def _column_env_or_default(key: str, default: str) -> str:
    return (os.getenv(key) or "").strip() or default


class UserRole(models.TextChoices):
    VIEWER = "viewer", "Viewer"
    ADMIN = "admin", "Admin"
    SUPERADMIN = "superadmin", "Superadmin"


class UserProfile(models.Model):
    """Platform role attached to a standard Django auth user.

    Kept as a separate additive model (rather than swapping AUTH_USER_MODEL) so
    the feature deploys onto an already-migrated database without rewriting the
    existing auth history.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    role = models.CharField(
        max_length=20, choices=UserRole.choices, default=UserRole.VIEWER
    )

    class Meta:
        db_table = "user_profile"

    def __str__(self):
        return f"{self.user} ({self.role})"


def user_role(user) -> str:
    """Return the effective platform role of an auth user.

    Falls back to ``superadmin`` for Django superusers without a profile (so the
    bootstrap superuser can manage the platform) and ``viewer`` otherwise.
    """
    profile = getattr(user, "profile", None)
    if profile is not None:
        return profile.role
    if getattr(user, "is_superuser", False):
        return UserRole.SUPERADMIN
    return UserRole.VIEWER


class Regions(ReadOnlyGoldModel):
    name = models.CharField(max_length=255)
    region_code = models.CharField(max_length=255)
    bbox = models.CharField(max_length=255, blank=True, null=True)
    has_weather_data = models.BooleanField(default=False)
    has_pattern_station = models.BooleanField(
        db_column="has_pattern_data", default=False
    )

    class Meta:
        db_table = "regions"

    def __str__(self):
        return self.name


class Stations(ReadOnlyGoldModel):
    name = models.CharField(max_length=255)
    # The pipeline's stable natural key (``dim_stations.code``), exposed on the
    # gold table so operational records can address a station by something that
    # survives a rebuild — ``id`` comes from a ``row_number()`` in dbt and shifts
    # whenever a station is added. Written by dbt, never by the backend.
    station_code = models.CharField(max_length=255, blank=True, default="")
    region = models.ForeignKey(
        "Regions", on_delete=models.DO_NOTHING, blank=True, null=True
    )
    latitude = models.FloatField(blank=True, null=True)
    longitude = models.FloatField(blank=True, null=True)
    is_station_on = models.BooleanField(default=False)
    is_pattern_station = models.BooleanField(default=False)

    class Meta:
        db_table = "stations"

    def __str__(self):
        return self.name

    @classmethod
    def seed_for_tests(cls, **kwargs):
        """Seed a gold station; one seeded without a code gets ``test_station_<id>``.

        Every real station has a code, and the operational models can only
        point at a station through it. Passing ``station_code=""`` explicitly
        still seeds a station without one.
        """
        station = super().seed_for_tests(**kwargs)
        if "station_code" not in kwargs:
            station.station_code = f"test_station_{station.id}"
            station.update_for_tests(update_fields=["station_code"])
        return station

    @property
    def coordinates(self):
        return (self.latitude, self.longitude)


def station_code_field(**options) -> models.CharField:
    """The ``station_code`` column of the six operational models.

    The station a contract, its rules, their alerts, a broadcast, an action
    log or a station's details are about. Since the cutover (WEB 02,
    migration ``0039``) it is *the* reference: the models no longer hold a
    foreign key to gold ``stations``, which stops listing a station once it
    is private, and authorization, filters and uniqueness are keyed on it.

    ``editable=False`` because the code is chosen through a station select
    (``api.forms.StationChoiceField``) and copied from the catalog, never
    typed: a free-text box would accept a code no station has.
    """
    return models.CharField(
        max_length=255,
        db_index=True,
        editable=False,
        help_text="The station's stable code (respira_control.station_id_registry).",
        **options,
    )


def station_id_field(**options) -> models.BigIntegerField:
    """``station_id``: the registry id of ``station_code``, kept beside it.

    No longer a foreign key, and not authoritative: :meth:`StationCodeReference.save`
    rewrites it from the registry whenever the row is saved, so it follows
    the code. Kept because the API answers in numeric ids (``station`` in
    every payload), and because it is the column the pre-cutover foreign key
    used, which is what lets migration ``0039`` be reversed without losing
    anything.
    """
    return models.BigIntegerField(
        editable=False,
        help_text=(
            "Registry id of station_code, for the API's numeric ids. "
            "Derived from the code on save."
        ),
        **options,
    )


def _code_of(station) -> str:
    if station is None:
        return ""
    code = getattr(station, "station_code", None)
    if code is None:
        raise TypeError(
            "Filter on a station object (anything with a station_code), or on "
            f"station_code itself; got {station!r}."
        )
    return code


class StationCodeQuerySet(models.QuerySet):
    """Lets ``station=`` lookups keep working, answered by ``station_code``.

    ``filter(station=obj)``, ``station__in=[...]`` and ``station__isnull``
    become the same lookups on the code, so ``get``/``get_or_create`` read
    as before the cutover while the query itself never leaves the table: no
    join to gold, which may not list the station at all.
    """

    def _filter_or_exclude(self, negate, args, kwargs):
        if any(key == "station" or key.startswith("station__") for key in kwargs):
            kwargs = {
                **{
                    key: value
                    for key, value in kwargs.items()
                    if key != "station" and not key.startswith("station__")
                },
                **self._station_lookups(kwargs),
            }
        return super()._filter_or_exclude(negate, args, kwargs)

    @staticmethod
    def _station_lookups(kwargs) -> dict:
        lookups: dict[str, object] = {}
        for key, value in kwargs.items():
            if key in ("station", "station__exact"):
                lookups["station_code"] = _code_of(value)
            elif key == "station__in":
                lookups["station_code__in"] = [_code_of(item) for item in value]
            elif key == "station__isnull":
                lookups["station_code__exact" if value else "station_code__gt"] = ""
            elif key.startswith("station__"):
                raise TypeError(
                    f"{key}: stations are not joined since the station_code "
                    "cutover; filter on station_code."
                )
        return lookups


class StationCodeReference(models.Model):
    """What the six operational models share: a station addressed by its code.

    ``station`` is a property, not a relation. Reading it gives an
    :class:`api.station_directory.StationRef` (code, registry id and name,
    resolved without a join and cached on the instance); assigning it a gold
    ``Stations`` row, a catalog row or a reference sets ``station_code`` and
    ``station_id`` together. Django sends constructor keywords that name a
    property through its setter, so ``InstitutionContract(station=...)`` keeps
    working.

    What changed is lookups: there is no ``station__name`` to filter or order
    on any more. Filter on ``station_code`` (``station=obj`` is translated to
    it, see :class:`StationCodeQuerySet`), and resolve names in bulk with
    :func:`api.station_directory.attach_station_refs`.
    """

    objects = StationCodeQuerySet.as_manager()

    class Meta:
        abstract = True

    @property
    def station(self):
        if not self.station_code:
            return None
        cached = self.__dict__.get("_station_ref")
        if cached is None or cached.station_code != self.station_code:
            from .station_directory import station_ref

            cached = station_ref(self.station_code)
            self.__dict__["_station_ref"] = cached
        return cached

    @station.setter
    def station(self, value):
        self.__dict__.pop("_station_ref", None)
        if value is None:
            self.station_code = ""
            self.station_id = None
            return
        code = getattr(value, "station_code", "") or ""
        if not code:
            raise ValueError(
                f"{value!s} has no station_code; a record can only point at a "
                "station by its code."
            )
        self.station_code = code
        self.station_id = getattr(value, "id", None)

    def cache_station_ref(self, ref) -> None:
        """Keep an already-resolved reference (see ``attach_station_refs``)."""
        if ref is None:
            self.__dict__.pop("_station_ref", None)
        else:
            self.__dict__["_station_ref"] = ref

    def save(self, *args, **kwargs):
        # The id follows the code, from the registry whenever it knows the
        # code. A code no source knows keeps the id the row was given, and so
        # does a row without a code: a history row the backfill could not
        # resolve keeps the only reference it has.
        if self.station_code:
            from .station_directory import station_ref

            ref = station_ref(self.station_code)
            if ref is not None and ref.id is not None:
                self.station_id = ref.id
            update_fields = kwargs.get("update_fields")
            if update_fields is not None and "station_code" in update_fields:
                kwargs["update_fields"] = {*update_fields, "station_id"}
        super().save(*args, **kwargs)


class StationDetails(StationCodeReference):
    """Operational and contact information for a station, owned by the backend.

    Kept out of ``stations`` — which the dbt gold pipeline rewrites on every run
    — so operators can edit it from the admin without the next run overwriting
    it. Replaces the operational Google Spreadsheet.

    One record per station, keyed by ``station_code`` (unique). It used to be
    a one-to-one onto gold ``stations``; since the cutover it is not tied to
    gold at all, so a private station keeps its details once gold stops
    listing it. Read it with :func:`station_details_for`.
    """

    station_code = station_code_field(unique=True)
    station_id = station_id_field(unique=True)
    serial_number = models.CharField(max_length=255, blank=True)
    sensor_type = models.CharField(max_length=255, blank=True)
    model = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=255, blank=True)
    specific_location = models.CharField(max_length=255, blank=True)
    locality = models.CharField(max_length=255, blank=True)
    environment_type = models.CharField(max_length=255, blank=True)
    connectivity = models.CharField(max_length=255, blank=True)
    power_source = models.CharField(max_length=255, blank=True)
    installation_date = models.DateField(blank=True, null=True)
    responsible = models.CharField(max_length=255, blank=True)
    contact_info = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = "station_details"
        verbose_name = "station details"
        verbose_name_plural = "station details"

    def __str__(self):
        return f"Details for {self.station}"


def station_details_for(station) -> "StationDetails | None":
    """The details recorded for a station (anything with a ``station_code``)."""
    code = getattr(station, "station_code", "") or ""
    if not code:
        return None
    return StationDetails.objects.filter(station_code=code).first()


class PanelSection(models.TextChoices):
    """The pages of the institutional panel that staff can switch on or off.

    The catalog lives in code rather than in a table: every page needs its own
    screen in the frontend (``PANEL_PAGES`` in ``panel-pages.ts``), so a
    section created only in the admin would have nothing to draw. Adding a page
    means adding it here and there in the same change. The panel shows the
    sections in this order.
    """

    RESUMEN = "resumen", "Resumen"
    ANALISIS = "analisis", "Análisis"
    BITACORA = "bitacora", "Bitácora"
    ALERTAS = "alertas", "Alertas"
    DESCARGAS = "descargas", "Descargas"


def ordered_panel_sections(keys) -> list[str]:
    """``keys`` in catalog order, dropping any the catalog no longer has.

    Never empty: with nothing left the panel would have no page to open, so it
    falls back to the summary.
    """
    wanted = set(keys or ())
    ordered = [key for key in PanelSection.values if key in wanted]
    return ordered or [PanelSection.RESUMEN.value]


class InstitutionType(models.Model):
    """A kind of client organization ("colegio", "industria", …).

    Edited from the admin, so a new kind needs no deploy. It does two things:

    * ``sections`` is the default set of panel pages for every institution of
      this type; an institution can replace it with its own
      (:attr:`Institution.sections`).
    * ``code`` picks the panel's wording. ``colegio`` and ``industria`` have
      their own texts ("recreo" vs "trabajo al aire libre"); any other code
      gets industria's.
    """

    code = models.SlugField(
        max_length=50,
        unique=True,
        help_text=(
            'Lowercase identifier. "colegio" and "industria" get their own '
            "texts in the panel; any other code gets the industria texts."
        ),
    )
    name = models.CharField(max_length=100)
    sections = models.JSONField(
        default=list,
        help_text="Panel pages shown by default to institutions of this type.",
    )

    class Meta:
        db_table = "institution_type"
        ordering = ("name",)

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        validate_panel_sections(self.sections, field="sections")


def validate_panel_sections(value, *, field):
    """Reject a section list that is not a non-empty list of catalog keys."""
    if not isinstance(value, list) or not value:
        raise ValidationError({field: "Choose at least one section."})
    unknown = sorted(set(value) - set(PanelSection.values))
    if unknown:
        raise ValidationError({field: f"Unknown sections: {', '.join(unknown)}."})


class Institution(models.Model):
    """A client organization in the Sensor Leasing program.

    Admin-owned, like ``StationDetails``: created and edited from the Django
    Admin, independent of the dbt-managed ``stations``/``regions`` tables.
    """

    legal_name = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255, blank=True)
    institution_type = models.ForeignKey(
        InstitutionType,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="institutions",
        help_text="Sets the panel's default sections and its wording.",
    )
    # ``None`` follows the type; a list replaces the type's sections for this
    # institution alone. A replacement, not a diff: a section later added to
    # the type does not reach an institution that customised its own.
    sections = models.JSONField(
        null=True,
        blank=True,
        help_text="Panel pages for this institution only, instead of its type's.",
    )
    contact_name = models.CharField(max_length=255, blank=True)
    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(max_length=50, blank=True)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=255, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = "institution"

    def __str__(self):
        return self.display_name or self.legal_name

    def clean(self):
        super().clean()
        if self.sections is not None:
            validate_panel_sections(self.sections, field="sections")

    def panel_sections(self) -> list[str]:
        """The panel pages this institution sees, in display order.

        Its own list when it has one, otherwise its type's. With no type at
        all every page shows, which is what the panel did before sections
        could be configured.
        """
        if self.sections is not None:
            return ordered_panel_sections(self.sections)
        if self.institution_type_id is not None and self.institution_type is not None:
            return ordered_panel_sections(self.institution_type.sections)
        return list(PanelSection.values)


def contract_today(now=None):
    """Today in ``settings.CONTRACT_TIME_ZONE`` (Paraguay), the contracts' calendar.

    A contract's dates are days in Paraguay, so the day a contract starts or
    ends turns over at local midnight (03:00 UTC), not at UTC midnight.
    """
    now = now or timezone.now()
    return timezone.localdate(now, timezone=ZoneInfo(settings.CONTRACT_TIME_ZONE))


class InstitutionContractQuerySet(StationCodeQuerySet):
    def valid_on(self, day):
        """Contracts that grant access on ``day``: the only ones that do.

        ``active``, already started (``start_date <= day``) and not ended
        (no ``end_date``, or ``end_date >= day``: the end date is the last day
        of the contract, inclusive). A draft, a cancelled or an expired
        contract grants nothing whatever its dates, and an active one stops
        granting on the day after its end date without anybody touching it.
        """
        return self.filter(
            models.Q(end_date__isnull=True) | models.Q(end_date__gte=day),
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date__lte=day,
        )

    def valid_now(self, now=None):
        """:meth:`valid_on` today in Paraguay (:func:`contract_today`)."""
        return self.valid_on(contract_today(now))


InstitutionContractManager = models.Manager.from_queryset(InstitutionContractQuerySet)


class InstitutionContract(StationCodeReference):
    """The leasing contract binding an :class:`Institution` to a station.

    One row per leased sensor *per institution*: both sides are plain FKs, so
    an institution holds as many contracts as it has sensors, and a sensor may
    be leased by several institutions at once — a shared sensor, where one
    physical device is contracted by, say, a school and the municipality that
    installed it. The per-sensor fields below (``start_date``, ``monthly_fee``,
    ``signed_contract_url``) are why this is modelled as N contracts rather
    than one contract listing N stations: each sensor is leased on its own
    terms and its own date, and two institutions sharing a sensor each sign
    their own.

    ``station`` used to be OneToOne, and that unique index was what kept one
    institution's data out of another's dashboard. With sharing allowed, that
    guarantee is gone and isolation rests entirely on every institutional
    endpoint resolving its sensors through
    :func:`get_institution_station_ids` / :func:`resolve_institution_station`,
    which filter by the caller's *own* contracts. A caller-supplied station id
    is therefore never trusted as a lookup — see those functions.

    ``(institution, station_code)`` is unique, in the one sense still worth
    enforcing: the same institution should not hold two contracts over the
    same sensor, which would double it in the dashboard's selector and in
    every notification fan-out.

    The station is ``station_code`` (see :class:`StationCodeReference`), not
    a foreign key to gold: a contract on a private station has to outlive
    gold no longer listing it.

    Only a *valid* contract grants access (see
    :meth:`InstitutionContractQuerySet.valid_on`): active, started and not
    ended, judged on today's date in Paraguay.
    """

    objects: ClassVar[InstitutionContractManager] = InstitutionContractManager()

    class ContractStatus(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled"

    institution = models.ForeignKey(
        "Institution", on_delete=models.CASCADE, related_name="contracts"
    )
    station_code = station_code_field()
    station_id = station_id_field(db_index=True)
    contract_status = models.CharField(
        max_length=20,
        choices=ContractStatus.choices,
        default=ContractStatus.DRAFT,
    )
    start_date = models.DateField()
    end_date = models.DateField(blank=True, null=True)
    monthly_fee = models.DecimalField(
        max_digits=10, decimal_places=2, blank=True, null=True
    )
    signed_contract_url = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "institution_contract"
        constraints = [
            # A blank code is a row the backfill could not verify; the cutover
            # refuses to run while one exists, so the condition only keeps
            # such rows from colliding with each other before it.
            models.UniqueConstraint(
                fields=("institution", "station_code"),
                condition=~models.Q(station_code=""),
                name="unique_institution_station_code_contract",
                violation_error_message=(
                    "This institution already has a contract for this sensor."
                ),
            )
        ]

    def __str__(self):
        return f"{self.institution} — {self.station}"

    def is_valid_on(self, day) -> bool:
        """The same rule as :meth:`InstitutionContractQuerySet.valid_on`."""
        return (
            self.contract_status == self.ContractStatus.ACTIVE
            and self.start_date <= day
            and (self.end_date is None or self.end_date >= day)
        )


class InstitutionRole(models.TextChoices):
    """What a dashboard user may do *inside their own institution*.

    Not to be confused with :class:`UserRole`, the platform role that gates the
    backoffice (``IsAdminRole``). An institution's admin is no platform admin:
    it only means that user may write to their institution's panel.
    """

    ADMIN = "admin", "Admin"
    MEMBER = "member", "Member (read-only)"


class InstitutionUser(models.Model):
    """Grants a platform user access to a single Institution's private dashboard.

    Additive, mirroring ``UserProfile``: kept separate from ``accounts.User``
    instead of adding a field there, so this feature deploys without a
    migration on the core auth model. ``user`` is OneToOne — a user reaches at
    most one institution's data — while ``institution`` is a plain FK, since an
    institution may have more than one contact with dashboard access.

    ``role`` splits those contacts into admins, who may write to the panel
    (record actions today; alert rules and the team later), and members, who
    only read it. It defaults to admin because every link that existed before
    the role did had full access, and the migration keeps it that way.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="institution_user",
    )
    institution = models.ForeignKey(
        "Institution", on_delete=models.CASCADE, related_name="users"
    )
    role = models.CharField(
        max_length=20,
        choices=InstitutionRole.choices,
        default=InstitutionRole.ADMIN,
        help_text=(
            "Admins can write to the institutional panel (e.g. record actions); "
            "members can only read it."
        ),
    )

    class Meta:
        db_table = "institution_user"

    def __str__(self):
        return f"{self.user} → {self.institution}"


def get_institution_role(user) -> "str | None":
    """The caller's role inside their institution, or ``None`` without one.

    The counterpart of :func:`get_institution_for_user` — read from the same
    link, so "which institution" and "what may I do there" never disagree.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    link = getattr(user, "institution_user", None)
    return link.role if link else None


def get_institution_for_user(user) -> "Institution | None":
    """Resolve the single Institution an authenticated user may access.

    Centralized so every institutional endpoint (and its tests) checks access
    the same way, rather than each view querying ``InstitutionUser`` directly.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    link = getattr(user, "institution_user", None)
    return link.institution if link else None


def get_institution_contracts(
    institution, *, valid_only: bool = True
) -> "list[InstitutionContract]":
    """An institution's contracts, one per leased sensor, by station name.

    Only the contracts valid today (see
    :meth:`InstitutionContractQuerySet.valid_on`) unless ``valid_only`` is
    off, which only the admin's own pickers do: an operator may configure a
    rule for a contract that starts next week. Everything an institution
    reads goes through the valid ones.

    Ordered by station name rather than by signing date: this drives the
    dashboard's sensor selector, where an operator looks for a sensor by name
    and not by when it happened to be contracted.

    A list, sorted in Python: the name comes from the station directory
    (catalog, then gold), never from a join, so a contract on a station gold
    does not list is still here. Every contract's ``station`` is resolved in
    the same pass.
    """
    if institution is None:
        return []
    from .station_directory import attach_station_refs

    contracts = InstitutionContract.objects.filter(institution=institution)
    if valid_only:
        contracts = contracts.valid_now()
    resolved = attach_station_refs(contracts.order_by("pk"))
    return sorted(
        resolved,
        key=lambda contract: (str(contract.station).casefold(), contract.pk),
    )


def get_institution_station_codes(institution) -> set[str]:
    """Station codes an institution is entitled to act on right now.

    The single authority on "which sensors are mine": every institutional
    endpoint answers that question here (or through
    :func:`resolve_institution_station`) rather than querying contracts
    itself, so a caller-supplied station is always checked against the same
    set. Only valid contracts count: an expired, future, draft or cancelled
    one grants nothing.
    """
    if institution is None:
        return set()
    return set(
        InstitutionContract.objects.filter(institution=institution)
        .valid_now()
        .values_list("station_code", flat=True)
    )


def get_institution_station_ids(institution) -> set[int]:
    """The API ids of :func:`get_institution_station_codes`, from the registry.

    Derived from the codes rather than read from the contracts'
    ``station_id`` column, so the code stays the only thing granting access.
    """
    from .station_directory import station_refs

    refs = station_refs(get_institution_station_codes(institution))
    return {ref.id for ref in refs.values() if ref.id is not None}


def resolve_institution_station(institution, requested_id=None):
    """The station an institutional request is about, or ``None``.

    The one place a caller-supplied station id is allowed to influence what
    gets read, and it is a *filter*, never a lookup: the id is matched against
    the ids of the institution's own contracted codes, so a forged or
    borrowed id resolves to nothing instead of reaching another institution's
    sensor.

    With no id — the single-sensor case, and any first load — the first
    contracted station stands in, which is what lets a one-sensor institution
    use the dashboard without ever choosing anything.

    Only valid contracts are matched (see :func:`get_institution_contracts`),
    so a station whose contract has expired, has not started or was
    cancelled resolves to nothing: the caller answers 404, as for a station
    that was never theirs.

    Returns an :class:`api.station_directory.StationRef`; its
    ``station_code`` is what the caller reads by from then on.
    """
    contracts = get_institution_contracts(institution)

    if requested_id is not None:
        try:
            requested_id = int(requested_id)
        except (TypeError, ValueError):
            return None
        for contract in contracts:
            station = contract.station
            if station is not None and station.id == requested_id:
                return station
        return None

    return contracts[0].station if contracts else None


class SensitiveGroup(models.Model):
    """Catalog of at-risk population groups an institution can flag for alerts.

    Mirrors the fixed list respira-mobile ships in ``aqiLevels.ts``
    (``SENSITIVE_GROUPS_ALL``), kept as a table rather than a
    ``TextChoices`` so it is manageable from the admin instead of a code
    deploy, and can back a proper many-to-many selection per institution.
    """

    key = models.SlugField(max_length=50, unique=True)
    label = models.CharField(max_length=100)
    emoji = models.CharField(max_length=8, blank=True)

    class Meta:
        db_table = "sensitive_group"
        ordering = ("label",)

    def __str__(self):
        return self.label


class InstitutionAlertConfig(models.Model):
    """An institution's own configuration for institutional air-quality alerts.

    OneToOne: an institution has at most one alert configuration, covering
    every sensor it leases rather than one config per contract. Absent
    entirely for institutions that never opted into alerts — callers resolve
    that case to a controlled default instead of treating it as an error.
    """

    institution = models.OneToOneField(
        "Institution", on_delete=models.CASCADE, related_name="alert_config"
    )
    is_enabled = models.BooleanField(default=False)
    alert_threshold = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text="AQI value above which an alert is triggered.",
    )
    sensitive_groups: "models.ManyToManyField[SensitiveGroup, Any]" = (
        models.ManyToManyField(
            "SensitiveGroup", blank=True, related_name="alert_configs"
        )
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "institution_alert_config"

    def __str__(self):
        return f"Alert config for {self.institution}"


class InstitutionAlert(StationCodeReference):
    """A poor-air-quality event recorded for an institution's station.

    Records that an institution's AQI threshold was actually crossed, so an
    :class:`ActionLog` entry can point at the event it responded to. The
    threshold itself is per-institution configuration, tracked separately.

    Nothing writes these automatically yet — alerts are computed client-side in
    respira-mobile and never stored — so rows are created from the admin until
    an alert generator exists. Adding one is purely additive: it neither reads
    nor changes the existing notification path.

    The station is ``station_code``, like :class:`InstitutionContract`'s.
    """

    institution = models.ForeignKey(
        "Institution", on_delete=models.CASCADE, related_name="alerts"
    )
    station_code = station_code_field()
    station_id = station_id_field(db_index=True)
    aqi_value = models.FloatField(
        help_text="AQI reading that triggered the alert.",
    )
    alert_threshold = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text=(
            "Threshold in force when the alert fired, copied from the "
            "institution's alert configuration so later edits to that "
            "configuration don't rewrite history."
        ),
    )
    rule = models.ForeignKey(
        "InstitutionAlertRule",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="events",
        help_text=(
            "The rule that fired this event, when one did. Null for events "
            "predating the rules, and kept null-able so deleting a rule "
            "preserves the history it produced."
        ),
    )
    triggered_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Left empty while the event is still ongoing.",
    )

    class Meta:
        db_table = "institution_alert"
        ordering = ("-triggered_at", "-id")

    def __str__(self):
        return f"{self.institution} — AQI {self.aqi_value} at {self.triggered_at:%Y-%m-%d %H:%M}"


class InstitutionAlertRule(StationCodeReference):
    """An institution's configurable push alert for one of its stations.

    What makes institutional alerts *configurable* rather than compiled in: the
    threshold and the wording live here, editable from the admin, instead of in
    ``push.LEVEL_COPY``'s fixed table of AQI levels. Editing a rule changes what
    followers receive on the next scheduled run, with no deploy involved.

    Why a numeric threshold and not a level. The public alert path deliberately
    only fires from ``unhealthySensitive`` upward — waking people for good air
    trains them to ignore the alerts that matter. An institution leasing its own
    sensor has a different audience: a school may well want to tell its
    community at an AQI the general public should not be interrupted for. A
    number expresses that; a level cannot.

    Separate from :class:`InstitutionAlertConfig` rather than an extension of
    it. That model is one row per institution holding institution-wide
    preferences (``sensitive_groups``), is a ``OneToOneField``, and is already
    read by the institutional dashboard through
    ``InstitutionAlertConfigSerializer``. Widening it to one row per station
    would change what a single row means and break that serializer's
    assumption, for a gain this model provides on its own.

    The station is ``station_code``, like :class:`InstitutionContract`'s.
    """

    institution = models.ForeignKey(
        "Institution", on_delete=models.CASCADE, related_name="alert_rules"
    )
    station_code = station_code_field()
    station_id = station_id_field(db_index=True)
    threshold = models.PositiveIntegerField(
        help_text=(
            "AQI value above which this rule notifies the station's followers. "
            "Any value — an institution may choose to alert its own community "
            "at a level the public alerts deliberately stay quiet for."
        ),
    )
    push_title = models.CharField(
        max_length=100,
        help_text="Notification title, as it appears on the device.",
    )
    push_body = models.TextField(
        max_length=500,
        help_text="Notification body. {station} is replaced with the station's name.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive rules are skipped by the scheduled sender.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "institution_alert_rule"
        ordering = ("institution", "threshold")
        # "Institution alert" in the admin, because this is the one page an
        # operator uses for the feature. The events it produces
        # (:class:`InstitutionAlert`) are shown inline on this page rather than
        # as a section of their own — two menu entries whose names differ by the
        # word "rule" is a distinction nobody should have to learn.
        verbose_name = "institution alert"
        verbose_name_plural = "institution alerts"
        constraints = [
            # Several alerts per sensor on purpose: an institution that wants a
            # caution at one AQI and an evacuation at a higher one has said so
            # twice, deliberately, and both are meant to arrive. Escalating
            # advice is how air-quality guidance is normally written, and
            # collapsing it to one message per sensor would lose the middle
            # step.
            #
            # Only an exact duplicate is refused, since two alerts at the same
            # threshold could never say anything the other did not — they would
            # fire together, every time, and send the same follower two
            # notifications about one reading.
            models.UniqueConstraint(
                fields=["institution", "station_code", "threshold"],
                condition=~models.Q(station_code=""),
                name="uniq_alert_rule_per_code_threshold",
                violation_error_message=(
                    "This institution already has an alert at this threshold "
                    "for this sensor."
                ),
            )
        ]

    def __str__(self):
        return f"{self.institution} — AQI > {self.threshold}"

    def message_for(self, station_name: str) -> tuple[str, str]:
        """This rule's copy, with ``{station}`` resolved.

        ``format_map`` over ``format`` so an operator who types a stray brace
        into the body gets their literal text through rather than a
        ``KeyError`` at send time, when there is no admin around to see it.
        """

        class _Defaults(dict):
            def __missing__(self, key):
                return "{" + key + "}"

        return (
            self.push_title,
            self.push_body.format_map(_Defaults(station=station_name)),
        )


class InstitutionAlertRuleState(models.Model):
    """Whether one rule is currently holding an alert open, run to run.

    A numeric threshold needs its own memory and cannot borrow
    :class:`SensorAlertState`: that model records AQI *level* keys, so with a
    threshold of 40 a station oscillating 38→42→39→41 sits at ``good``
    throughout and no level ever changes. Every crossing would be invisible to
    it.

    ``is_firing`` is the crossing itself. It turns on when a reading first
    exceeds ``threshold`` and turns off only once the air falls back under
    ``push.rearm_threshold`` — a band below it. Without that band a sensor
    hovering at its threshold re-alerts on every scheduled run, which is the
    duplicate-notification failure the level path avoids by requiring a
    *worsening*, expressed here in the terms a bare number allows.

    One row per rule, taken with ``select_for_update`` for the length of a
    send, which is also what stops two overlapping runs from both notifying.
    """

    rule = models.OneToOneField(
        "InstitutionAlertRule", on_delete=models.CASCADE, related_name="state"
    )
    is_firing = models.BooleanField(
        default=False,
        help_text=(
            "True while followers have been warned and the air has not yet "
            "fallen back below the rearm band."
        ),
    )
    last_aqi = models.FloatField(
        blank=True,
        null=True,
        help_text="The most recent reading this rule was evaluated against.",
    )
    last_notified_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "institution_alert_rule_state"

    def __str__(self):
        return f"{self.rule_id}: {'firing' if self.is_firing else 'idle'}"

    @classmethod
    def lock(cls, rule_id: int) -> "InstitutionAlertRuleState":
        """The rule's state row, locked until the caller's transaction ends.

        Created first and locked second, for the same reason as
        :meth:`SensorAlertState.lock`: there is no row to lock on a rule's very
        first run.
        """
        cls.objects.get_or_create(rule_id=rule_id)
        return cls.objects.select_for_update().get(rule_id=rule_id)


class PushBroadcast(StationCodeReference):
    """One manually sent push, and the record that it was sent.

    Separate from :class:`InstitutionAlertRule` because the two are different
    kinds of thing. A rule is standing configuration the scheduled sender
    evaluates over and over; a broadcast is written once, sent once, and never
    fires again. Modelling both as rows of one table would leave half the
    columns meaningless in either case, and "active" meaning two different
    things.

    This is what carries an operational message — "no hay clases mañana",
    "mantenimiento del sensor el martes" — that has nothing to do with the
    current AQI, which is why it has no threshold and no state.

    A row exists only once a send has been attempted: there is no draft to
    submit twice, and ``sent_at`` is stamped on creation. That is what stops
    the same announcement going out repeatedly.

    ``scope`` is the audience, and each value names a set of *people*:
    ``ALL`` is every user following any sensor, ``STATION`` the followers of one
    named sensor, ``INSTITUTION`` the followers of the sensors one institution
    has under contract. ``ALL`` is not an institutional alert at all — it is a
    platform announcement, which is why this model has no required institution
    and why the admin gates that scope behind a permission of its own.
    """

    SCOPE_STATION = "station"
    SCOPE_INSTITUTION = "institution"
    SCOPE_ALL = "all"
    # Worded as *who receives this*, because that is the question an operator is
    # actually answering and a push cannot be recalled once it is wrong. The
    # earlier labels described the audience obliquely — "All of an institution's
    # stations" names stations when the recipients are people, and it read as
    # though the institution's own staff were the audience rather than whoever
    # follows its sensors.
    #
    # `ALL` leads: it is the widest audience, so listing it first is what makes
    # a narrower choice a deliberate one rather than a default fallen into.
    # The stored values are untouched — only the labels move.
    SCOPE_CHOICES = (
        (SCOPE_ALL, "All users"),
        (SCOPE_STATION, "Followers of a specific sensor"),
        (SCOPE_INSTITUTION, "Followers of an institution"),
    )

    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES)
    institution = models.ForeignKey(
        "Institution",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="broadcasts",
        help_text=(
            "Set when notifying an institution's followers; blank for all users."
        ),
    )
    # Blank (and null) unless the send is about one sensor.
    station_code = station_code_field(blank=True, default="")
    station_id = station_id_field(db_index=True, blank=True, null=True)
    push_title = models.CharField(max_length=100)
    push_body = models.TextField(max_length=500)
    recipients = models.PositiveIntegerField(
        default=0,
        help_text="How many devices the push service accepted this broadcast for.",
    )
    failures = models.PositiveIntegerField(
        default=0,
        help_text="Messages the push service rejected for a reason worth retrying.",
    )
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="push_broadcasts",
        help_text="Who sent it. Kept for the audit trail.",
    )
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "push_broadcast"
        ordering = ("-sent_at",)
        permissions = [
            (
                "send_global_pushbroadcast",
                "Can send a push notification to every follower on the platform",
            )
        ]

    def __str__(self):
        return f"{self.get_scope_display()} — {self.push_title}"


class ActionLog(StationCodeReference):
    """An action an institution took in response to an air quality event.

    The institutional audit trail: what was decided or done, when, on which
    station, and — when applicable — which alert prompted it. Written through
    the institutional API (never by the pipeline), which is why ``timestamp``
    is ``auto_now_add``: the backend stamps it, and no client can backdate an
    entry.

    Deletion behaviour follows what each relationship means for the record:

    * ``institution`` cascades — the history belongs to the institution and has
      no meaning once the institution is gone (same as ``InstitutionContract``
      and ``InstitutionUser``).
    * ``station_code`` names the station, like every other operational
      model's: no foreign key, so the entry outlives gold dropping the
      station.
    * ``alert`` is ``SET_NULL`` — the alert is context, not the record's
      subject. Removing an alert must not erase the fact that the institution
      acted, so the entry survives as an action without a linked alert.
    """

    institution = models.ForeignKey(
        "Institution", on_delete=models.CASCADE, related_name="action_logs"
    )
    station_code = station_code_field()
    station_id = station_id_field(db_index=True)
    alert = models.ForeignKey(
        "InstitutionAlert",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="action_logs",
        help_text="Optional: the alert this action responded to.",
    )
    timestamp = models.DateTimeField(auto_now_add=True)
    note = models.TextField(help_text="The action taken by the institution.")
    # The station's AQI when the action was recorded, so the history can show
    # what the air was like at the time. Stamped by the backend from the latest
    # gold reading (see `latest_station_aqi`), never accepted from a client —
    # same reasoning as `timestamp`. Null for entries recorded before the field
    # existed and for a station with no reading (or no AQI) yet.
    aqi = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        help_text="AQI of the station's latest reading when the action was recorded.",
    )

    class Meta:
        db_table = "action_log"
        # Most recent action first, as the institutional history is read.
        # ``-id`` breaks ties so two entries written in the same instant (a
        # realistic case for a stamped-by-the-server timestamp) still come back
        # in a stable, newest-first order.
        ordering = ("-timestamp", "-id")

    def __str__(self):
        return f"{self.institution} — {self.timestamp:%Y-%m-%d %H:%M}"


class StationOverride(models.Model):
    """An operational override of a station field, editable from the admin.

    Replaces ``station_status_seed.csv`` in respira-data: instead of committing
    a CSV and running dbt for every operational change, an operator creates a
    row here and the pipeline consumes it.

    Stations are addressed by ``station_code`` — the pipeline's stable natural
    key — rather than by ``stations.id``, which dbt regenerates from a
    ``row_number()`` on every run.

    ``processed`` is set by the pipeline once it has picked the change up, so it
    is system-managed and read-only in the admin.

    ``field``/``value`` are deliberately free-form so any station column can be
    overridden. The activate/deactivate workflow is one such override, pinned to
    ``STATUS_FIELD`` with a :class:`Status` value — hence the constants rather
    than ``choices`` on the field itself.
    """

    # The station column the activate/deactivate workflow overrides.
    STATUS_FIELD = "is_station_on"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"

    station_code = models.CharField(max_length=255, db_index=True)
    field = models.CharField(max_length=255)
    value = models.CharField(max_length=255)
    note = models.TextField(blank=True)
    change_date = models.DateTimeField(default=timezone.now)
    processed = models.BooleanField(default=False)

    class Meta:
        db_table = "station_overrides"
        ordering = ("-change_date",)
        constraints = [
            models.UniqueConstraint(
                fields=["station_code", "field"],
                name="uniq_station_override_code_field",
            )
        ]

    def __str__(self):
        return f"{self.station_code}: {self.field} = {self.value}"


# One retry is enough for the token claim: the conflict can only be lost to a
# transaction that has since committed, so the second attempt sees its row and
# clears it. The third is there so a pathological pile-up raises rather than
# loops.
_TOKEN_CLAIM_ATTEMPTS = 3


class DeviceInstallation(models.Model):
    """One installation of the mobile app, without any login.

    Split out from :class:`DeviceFollower` when a device became able to follow
    several stations. The push token belongs to the *installation*, not to any
    one follow: while the rule was one station per device the two were the same
    row, but with N follows the token would otherwise be stored N times and
    every write would have to keep the copies in step — and a notification
    fan-out would deliver N times to the same phone.

    ``installation_id`` is a UUIDv4 the app generates on first launch and
    stores locally (Keystore on Android, Keychain on iOS). It is deliberately
    *not* derived from a hardware or OS identifier: a derived value would be
    predictable, would be correlatable with the same device across other apps,
    and — since it is a pure function of the device — would collide
    deterministically whenever an installation is cloned or restored from a
    backup. 122 random bits from a CSPRNG make an accidental collision
    negligible (~10⁻²⁵ across a million installations) and, more importantly,
    make the identifier unguessable, which is what stands in for authentication
    on these endpoints. See
    docs/device-follower-identifier-investigation.md.
    """

    installation_id = models.UUIDField(
        unique=True,
        editable=False,
        help_text="UUIDv4 generated by the app on first launch.",
    )
    push_token = models.TextField(
        blank=True,
        default="",
        help_text="Current FCM/APNs token; blank until the app registers one.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "device_installation"
        ordering = ("-updated_at",)
        constraints = [
            # The invariant behind `register()`: a live token identifies exactly
            # one installation. Enforced by the database rather than by the
            # clearing query alone, because two registrations of the same
            # previously-unclaimed token can each clear nothing and then both
            # write it — application code cannot see a row the other
            # transaction has not committed yet. Blank is exempt: "no token" is
            # the normal state of any number of installations.
            models.UniqueConstraint(
                fields=["push_token"],
                condition=~models.Q(push_token=""),
                name="uniq_active_push_token",
            )
        ]

    def __str__(self):
        return str(self.installation_id)

    @classmethod
    def register(cls, installation_id, *, push_token=None):
        """Get or create the installation, optionally refreshing its token.

        Claiming the push token — clearing it from any other installation that
        holds it — matters because a reinstall produces a new
        ``installation_id`` while the OS may hand the app the same token.
        Without this, the abandoned installation keeps the token and the device
        receives a second copy of every notification, for stations it no longer
        follows.

        The claim races with itself: two installations registering the same
        token concurrently both find nothing to clear. ``uniq_active_push_token``
        turns that into an :class:`IntegrityError` on whichever commits second,
        and the retry then sees the winner's row and clears it — so the loser of
        the race ends up the sole holder instead of both keeping the token.
        """
        for attempt in range(_TOKEN_CLAIM_ATTEMPTS):
            try:
                # A savepoint when there is an outer transaction, which is what
                # lets the caller keep using it after the retry below.
                with transaction.atomic():
                    installation, created = cls.objects.get_or_create(
                        installation_id=installation_id
                    )
                    if push_token is not None:
                        if push_token:
                            cls.objects.filter(push_token=push_token).exclude(
                                pk=installation.pk
                            ).update(push_token="", updated_at=timezone.now())
                        installation.push_token = push_token
                        installation.save(update_fields=["push_token", "updated_at"])
                    return installation, created
            except IntegrityError:
                if attempt == _TOKEN_CLAIM_ATTEMPTS - 1:
                    raise


class DeviceFollower(models.Model):
    """One station a mobile installation follows.

    A device may follow several, so uniqueness is on the *pair*: re-following a
    station it already follows updates nothing rather than creating a second
    row, which is what makes the follow endpoint safe to retry on a flaky
    mobile network. The cap on how many a single installation may hold is a
    view concern (`MAX_FOLLOWS_PER_INSTALLATION`) rather than a constraint,
    since it is about bounding abuse of an unauthenticated endpoint and is
    expected to be tuned.

    Stations are addressed by ``station_code``, not by ``stations.id``, for the
    same reason as :class:`StationOverride`: dbt derives that id from a
    ``row_number()`` and regenerates it on every run, so a stored id would
    silently come to mean a different station. The API still speaks in station
    ids — the code is resolved on write and back to the current id on read — so
    respira-mobile is unaffected.
    """

    installation = models.ForeignKey(
        DeviceInstallation,
        on_delete=models.CASCADE,
        related_name="follows",
        help_text="The installation that follows this station.",
    )
    station_code = models.CharField(
        max_length=255,
        db_index=True,
        help_text="The pipeline's stable natural key for the followed station.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "device_follower"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["installation", "station_code"],
                name="uniq_follow_per_installation",
            )
        ]

    def __str__(self):
        return f"{self.installation.installation_id} → {self.station_code}"

    @property
    def station(self) -> "Stations | None":
        """The station currently carrying ``station_code``, if it still exists.

        Resolved per call rather than stored, since the id it returns is only
        valid until the next dbt run renumbers ``stations``.
        """
        if not self.station_code:
            return None
        return Stations.objects.filter(station_code=self.station_code).first()


class SensorAlert(models.Model):
    """A per-sensor push alert that reached at least one of that sensor's followers.

    The audit trail, and only that: Sensor Leasing is a paid, institutional
    programme, so "this sensor was alerted on, at this level, at this time, and
    the push service accepted it for this many devices" has to be answerable
    from our own data rather than from a push provider's dashboard. It is a
    count, not a roster — reconstructing *which* devices were warned would need
    a row per recipient, which is a deliberate non-goal here: it would build a
    lasting per-device record of an endpoint that has no login and is
    identified only by an installation UUID.

    Deciding whether to alert is a separate question with separate state, in
    :class:`SensorAlertState`. Keeping the two apart is what lets a failed
    delivery be retried without the audit log claiming an alert that never
    landed, and what lets a station recover and alert again later.

    History is kept rather than one row per station: the latest is just the
    first by ``sent_at``, and the older rows are the audit trail.

    Addressed by ``station_code`` for the same reason as
    :class:`DeviceFollower` — dbt regenerates ``stations.id`` on every run.
    """

    # Which way the air moved. Without it a row reading "level: good" is
    # indistinguishable from a warning about good air, which is not a thing —
    # the audit has to say whether followers were warned or stood down.
    #
    # `catch_up` is neither: it goes to one installation that has just followed
    # a station already sitting in an alert level, telling it how the air is
    # right now. Distinct from the other two because it is not about a change,
    # and because its audience is one device rather than every follower.
    TREND_WORSENING = "worsening"
    TREND_IMPROVING = "improving"
    TREND_CATCH_UP = "catch_up"
    TREND_CHOICES = (
        (TREND_WORSENING, "Worsening"),
        (TREND_IMPROVING, "Improving"),
        (TREND_CATCH_UP, "Catch-up on follow"),
    )

    station_code = models.CharField(
        max_length=255,
        db_index=True,
        help_text="The pipeline's stable natural key for the station alerted about.",
    )
    level = models.CharField(
        max_length=32,
        help_text="AQI level key at the time of the alert, e.g. 'unhealthy'.",
    )
    trend = models.CharField(
        max_length=16,
        choices=TREND_CHOICES,
        default=TREND_WORSENING,
        help_text=(
            "Why followers were notified: the air got worse, it improved, or "
            "one installation was caught up on a station it just followed. "
            "Defaults to worsening: every row predating this field was a "
            "warning."
        ),
    )
    aqi = models.FloatField(help_text="The reading that triggered the alert.")
    recipients = models.PositiveIntegerField(
        default=0,
        help_text="How many devices the push service accepted the alert for.",
    )
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sensor_alert"
        ordering = ("-sent_at",)

    def __str__(self):
        arrow = "↑" if self.trend == self.TREND_WORSENING else "↓"
        return f"{self.station_code} {arrow} {self.level} ({self.recipients} devices)"

    @classmethod
    def record(
        cls,
        station_code: str,
        level: str,
        aqi: float,
        recipients: int,
        trend: str = TREND_WORSENING,
    ):
        return cls.objects.create(
            station_code=station_code,
            level=level,
            trend=trend,
            aqi=aqi,
            recipients=recipients,
        )


class SensorAlertState(models.Model):
    """What one station's alerting knows about that station, run to run.

    Split from :class:`SensorAlert` because the audit log is a poor memory for
    two reasons:

    Recovery. An audit log only ever holds levels that were alerted on, so a
    station that alerted at ``hazardous``, cleared to ``good`` and worsened
    again to ``unhealthy`` still shows ``hazardous`` as its last entry — and
    since nothing outranks ``hazardous``, that station could never alert again.
    ``last_level`` records every reading's level, safe ones included, which is
    what makes the recovery visible and reopens alerting.

    Delivery. ``last_alerted_level`` only moves when an alert actually reached
    somebody, so a push that Expo rejected is retried on the next run instead
    of being suppressed by an audit row for a warning nobody received.

    One row per station, taken with ``select_for_update`` for the length of a
    send, which is also what stops two overlapping scheduled runs from both
    deciding to alert the same station.
    """

    station_code = models.CharField(
        max_length=255,
        unique=True,
        help_text="The pipeline's stable natural key for the station.",
    )
    last_level = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="AQI level key of the most recent reading, alert-worthy or not.",
    )
    last_alerted_level = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text=(
            "Level of the last alert that reached a device; blank once the "
            "station drops back below the alert threshold."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sensor_alert_state"
        ordering = ("station_code",)

    def __str__(self):
        return f"{self.station_code}: {self.last_level or '—'}"

    @classmethod
    def lock(cls, station_code: str) -> "SensorAlertState":
        """The station's state row, locked until the caller's transaction ends.

        Created first and locked second because there is no row to lock on a
        station's first run. ``get_or_create`` is safe against a concurrent run
        creating it too — the unique constraint makes one of them lose and
        re-read — and the lock is what serialises everything after it.
        """
        cls.objects.get_or_create(station_code=station_code)
        return cls.objects.select_for_update().get(station_code=station_code)


class RegionReadings(ReadOnlyGoldModel):
    region = models.ForeignKey("Regions", on_delete=models.DO_NOTHING)
    date_utc = models.DateTimeField()
    pm2_5_region_avg = models.FloatField(blank=True, null=True)
    pm2_5_region_max = models.FloatField(blank=True, null=True)
    pm2_5_region_skew = models.FloatField(blank=True, null=True)
    pm2_5_region_std = models.FloatField(blank=True, null=True)
    aqi_region_avg = models.FloatField(blank=True, null=True)
    aqi_region_max = models.FloatField(blank=True, null=True)
    aqi_region_skew = models.FloatField(blank=True, null=True)
    aqi_region_std = models.FloatField(blank=True, null=True)
    level_region_max = models.FloatField(blank=True, null=True)

    class Meta:
        db_table = "region_readings_gold"


class StationReadingsGold(ReadOnlyGoldModel):
    station = models.ForeignKey("Stations", on_delete=models.DO_NOTHING)
    airnow_id = models.IntegerField(blank=True, null=True)
    date_utc = models.DateTimeField(
        blank=True,
        null=True,
        db_column=_column_env_or_default(
            "BACKEND_STATION_READINGS_DATE_COLUMN", "date_localtime"
        ),
    )
    pm_calibrated = models.BooleanField(blank=True, null=True)
    pm1 = models.FloatField(blank=True, null=True)
    pm2_5 = models.FloatField(blank=True, null=True)
    pm10 = models.FloatField(blank=True, null=True)
    pm2_5_avg_6h = models.FloatField(blank=True, null=True)
    pm2_5_max_6h = models.FloatField(blank=True, null=True)
    pm2_5_skew_6h = models.FloatField(blank=True, null=True)
    pm2_5_std_6h = models.FloatField(blank=True, null=True)
    aqi_pm2_5 = models.FloatField(blank=True, null=True)
    aqi_pm10 = models.FloatField(blank=True, null=True)
    aqi_level = models.IntegerField(blank=True, null=True)
    aqi_pm2_5_max_24h = models.FloatField(blank=True, null=True)
    aqi_pm2_5_skew_24h = models.FloatField(blank=True, null=True)
    aqi_pm2_5_std_24h = models.FloatField(blank=True, null=True)

    class Meta:
        db_table = "station_readings_gold"


def latest_station_readings(station_ids) -> "dict[int, StationReadingsGold]":
    """Each station's most recent gold reading, keyed by station id.

    One ``DISTINCT ON`` query for the whole set, so a selector listing every
    contracted sensor costs the same as one sensor. "Most recent" is the same
    row the dashboard reports on — the latest hour, whatever it holds — so a
    sensor's AQI in the selector always matches its dashboard. A station with
    no readings is simply absent from the result.
    """
    ids = list(station_ids)
    if not ids:
        return {}
    rows = (
        StationReadingsGold.objects.filter(station_id__in=ids)
        .order_by("station_id", models.F("date_utc").desc(nulls_last=True))
        .distinct("station_id")
    )
    return {row.station_id: row for row in rows}


def latest_station_aqi(station_id) -> "int | None":
    """The AQI of a station's latest reading, as a whole number, or ``None``."""
    reading = latest_station_readings([station_id]).get(station_id)
    return round_aqi(reading.aqi_pm2_5) if reading is not None else None


class InferenceRuns(ReadOnlyGoldModel):
    class Status(models.TextChoices):
        RUNNING = "running", "running"
        SUCCESS = "success", "success"
        FAILED = "failed", "failed"
        CANCELLED = "cancelled", "cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run_date = models.DateTimeField(
        db_column="as_of",
    )
    flow_run_id = models.TextField()
    deployment = models.TextField(blank=True, null=True)
    window_hours = models.IntegerField()
    min_points = models.IntegerField()
    model_6h_version = models.TextField()
    model_12h_version = models.TextField()
    model_6h_path = models.TextField(blank=True, null=True)
    model_12h_path = models.TextField(blank=True, null=True)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(blank=True, null=True)
    duration_s = models.IntegerField(blank=True, null=True)
    status = models.TextField(choices=Status.choices)
    stations_total = models.IntegerField(default=0)
    stations_success = models.IntegerField(default=0)
    stations_skipped = models.IntegerField(default=0)
    stations_failed = models.IntegerField(default=0)
    error_summary = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "inference_runs"


class InferenceResults(ReadOnlyGoldModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Written by the same Prefect/Python inference pipeline as InferenceRuns
    # (not dbt SQL), so it is gold data too — see ReadOnlyGoldModel. The FKs
    # below intentionally omit db_constraint=False: unlike stations/regions,
    # inference_runs/inference_results are append-only and never dropped and
    # recreated wholesale by the pipeline, so a physical FK is safe here.
    inference_run = models.ForeignKey("InferenceRuns", on_delete=models.DO_NOTHING)
    station = models.ForeignKey("Stations", on_delete=models.DO_NOTHING)
    forecasts_6h = models.JSONField(
        blank=True,
        null=True,
        db_column=_column_env_or_default(
            "BACKEND_INFERENCE_RESULTS_6H_COLUMN", "forecast_6h"
        ),
    )
    forecasts_12h = models.JSONField(
        blank=True,
        null=True,
        db_column=_column_env_or_default(
            "BACKEND_INFERENCE_RESULTS_12H_COLUMN", "forecast_12h"
        ),
    )
    aqi_input = models.JSONField(blank=True, null=True)

    class Meta:
        db_table = "inference_results"


# --- FAQ (public /recursos page) -------------------------------------------
#
# Admin-owned content: unlike stations/regions (written by the dbt pipeline and
# exposed through ReadOnlyModelAdmin), these rows are created and edited from the
# Django Admin, so they use RoleBasedModelAdmin.
#
# Translations are stored as one column per language rather than a separate
# translations table. The site ships a closed set of three languages, fixed by
# the frontend's language selector, so six columns keep the admin form a single
# screen where a language can be neither duplicated nor silently omitted.

# Must stay in sync with the frontend's `i18n/config.ts`.
FAQ_LANGS = ("es", "en", "pt")
FAQ_DEFAULT_LANG = "es"


def faq_localized(instance, field: str, lang: str) -> str:
    """Return ``<field>_<lang>``, falling back to Spanish when untranslated.

    Mirrors the frontend's ``useTranslations`` fallback: a question nobody has
    translated yet renders in Spanish instead of as an empty accordion row.
    """
    if lang not in FAQ_LANGS:
        lang = FAQ_DEFAULT_LANG
    value = (getattr(instance, f"{field}_{lang}", "") or "").strip()
    if value:
        return value
    return (getattr(instance, f"{field}_{FAQ_DEFAULT_LANG}", "") or "").strip()


def faq_localized_map(instance, field: str) -> dict[str, str]:
    """Return ``{lang: text}`` for every supported language, fallback applied."""
    return {lang: faq_localized(instance, field, lang) for lang in FAQ_LANGS}


def faq_missing_langs(instance, field: str) -> list[str]:
    """Languages where ``<field>_<lang>`` is blank (i.e. still untranslated)."""
    return [
        lang
        for lang in FAQ_LANGS
        if lang != FAQ_DEFAULT_LANG
        and not (getattr(instance, f"{field}_{lang}", "") or "").strip()
    ]


class FaqCategory(models.Model):
    """A group of FAQ questions, rendered as one section on /recursos."""

    slug = models.SlugField(
        max_length=64,
        unique=True,
        help_text=(
            "Anchor used in the public URL (e.g. #sensor). Changing it breaks "
            "links people have already shared."
        ),
    )
    order = models.PositiveIntegerField(
        default=0,
        db_index=True,
        help_text="Sections are shown from lowest to highest.",
    )
    is_published = models.BooleanField(
        default=True,
        help_text="Unpublished categories are hidden from the public page.",
    )

    label_es = models.CharField(max_length=120)
    label_en = models.CharField(max_length=120, blank=True)
    label_pt = models.CharField(max_length=120, blank=True)

    class Meta:
        db_table = "faq_category"
        ordering = ["order", "id"]
        verbose_name = "FAQ category"
        verbose_name_plural = "FAQ categories"

    def __str__(self):
        return self.label_es


class FaqQuestion(models.Model):
    """A single question/answer pair inside a :class:`FaqCategory`.

    Answers are plain text: the page renders them with ``white-space: pre-line``,
    so a newline is a line break and a leading "• " makes a bullet. No markup is
    interpreted, which keeps admin-authored content safe to render as-is.
    """

    category = models.ForeignKey(
        FaqCategory, on_delete=models.CASCADE, related_name="questions"
    )
    order = models.PositiveIntegerField(
        default=0,
        db_index=True,
        help_text="Questions are shown from lowest to highest within a category.",
    )
    is_published = models.BooleanField(
        default=True,
        help_text="Unpublished questions are hidden from the public page.",
    )

    question_es = models.CharField(max_length=300)
    answer_es = models.TextField()
    question_en = models.CharField(max_length=300, blank=True)
    answer_en = models.TextField(blank=True)
    question_pt = models.CharField(max_length=300, blank=True)
    answer_pt = models.TextField(blank=True)

    class Meta:
        db_table = "faq_question"
        ordering = ["category__order", "order", "id"]
        verbose_name = "FAQ question"
        verbose_name_plural = "FAQ questions"

    def __str__(self):
        return self.question_es


class Contact(models.Model):
    """A person in Proyecto Respira's centralized contact list.

    A contact exists on its own: most of them never become platform users, and
    the ones that do keep their record afterwards. The optional link to a user
    is declared here rather than as a field on ``accounts.User`` — same
    reasoning as ``InstitutionUser``: the core auth model stays untouched, and
    the contact is the side that may or may not have an account.

    ``OneToOneField`` so the same contact can never back two platform accounts,
    and ``SET_NULL`` so deleting a user releases the link instead of taking the
    contact with it. ``institution`` is free text, not a FK to
    :class:`Institution`: that model is the Sensor Leasing client catalog, and a
    contact's employer is often an organization that is not (or not yet) a
    leasing client.
    """

    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    institution = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contact",
        help_text="Optional platform account for this contact.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "contact"
        ordering = ["name"]
        verbose_name = "Contact"
        verbose_name_plural = "Contacts"

    def __str__(self):
        return self.name


class PushNotificationWindow(models.Model):
    """The hours of day AQI push notifications may be delivered in.

    Exists because air quality does not keep office hours. Vallemí and
    Concepción swing overnight, and a warning that wakes somebody at 03:00 is
    worse than useless: they cannot act on it until morning, and the next one
    they can act on has already been muted along with it.

    A single row, held by :meth:`current`. Configuration that is edited in the
    admin and read by a scheduled job has to be *somewhere* both can name, and
    a settings variable would mean a deploy per change — which is exactly what
    "notification hours can be changed without a code deployment" rules out.

    ``timezone_name`` is stored rather than assumed. ``settings.TIME_ZONE`` is
    UTC on these hosts, so a naively-read "06:00" would fire at 03:00 in
    Asunción — the middle of the quiet period this model exists to protect.
    Paraguay abolished DST in 2024 and now sits at UTC-3 year round, so the
    offset happens to be stable today; the zone is still resolved through
    ``ZoneInfo`` on every call rather than stored as a fixed offset, which is
    what keeps this correct if that changes or the sensors move country.

    What this model deliberately does *not* hold is a queue of alerts deferred
    overnight. The sender re-reads each station's current AQI on every run, so
    the run after the window opens evaluates the air as it is *then*: still bad
    and nobody was told yet means notify, already recovered means stay quiet.
    A stored queue would instead replay the night's readings and announce air
    that no longer exists. See ``api.push.send_sensor_alerts``.
    """

    DEFAULT_START = time(6, 0)
    DEFAULT_END = time(22, 0)
    # Paraguay, where every sensor is. Named explicitly so the window does not
    # silently follow `settings.TIME_ZONE` if that ever changes.
    DEFAULT_TIMEZONE = "America/Asuncion"

    is_enabled = models.BooleanField(
        default=True,
        help_text=(
            "When off, notifications are delivered at any hour and the times "
            "below are ignored."
        ),
    )
    start_time = models.TimeField(
        default=DEFAULT_START,
        help_text="Earliest hour a notification may be delivered (inclusive).",
    )
    end_time = models.TimeField(
        default=DEFAULT_END,
        help_text="Latest hour a notification may be delivered (exclusive).",
    )
    timezone_name = models.CharField(
        max_length=64,
        default=DEFAULT_TIMEZONE,
        help_text=(
            "The zone the times above are read in. The server clock runs on "
            "UTC, so this is what makes them local hours."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "push_notification_window"
        verbose_name = "Push notification window"
        verbose_name_plural = "Push notification window"

    def __str__(self):
        if not self.is_enabled:
            return "Any hour (restriction off)"
        return f"{self.start_time:%H:%M}–{self.end_time:%H:%M} {self.timezone_name}"

    @classmethod
    def current(cls) -> "PushNotificationWindow":
        """The one configuration row, created with the agreed defaults if absent.

        Created rather than returned as an unsaved instance, so an operator
        opening the admin finds a row to edit instead of an empty changelist
        with nothing explaining what the job is using.
        """
        window, _ = cls.objects.get_or_create(pk=1)
        return window

    def tzinfo(self):
        """The configured zone, falling back to UTC if it is not a real one.

        A bad zone name must not stop delivery altogether: the fallback is
        ``settings.TIME_ZONE``, which still applies *a* window rather than
        crashing the run or silently notifying at every hour.
        """
        try:
            return ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Push window has an unknown timezone %r; falling back to %s",
                self.timezone_name,
                settings.TIME_ZONE,
            )
            return ZoneInfo(settings.TIME_ZONE)

    def allows(self, moment=None) -> bool:
        """Whether a notification may be delivered at ``moment``.

        ``start`` is inclusive and ``end`` exclusive, so a window ending at
        22:00 permits 21:59 and refuses 22:00 exactly — one reading of the
        boundary, applied the same way at both ends.

        A window whose end is *before* its start is read as crossing midnight
        (22:00–06:00 means the night), because that is the only reading under
        which such a row is not simply broken. Equal times are the degenerate
        case and allow nothing, which is what an operator who set them that way
        asked for.
        """
        if not self.is_enabled:
            return True

        local = (moment or timezone.now()).astimezone(self.tzinfo()).time()

        if self.start_time == self.end_time:
            return False
        if self.start_time < self.end_time:
            return self.start_time <= local < self.end_time
        # Crosses midnight: inside the window means late evening or early hours.
        return local >= self.start_time or local < self.end_time


# Help text shared by the four limit fields, as migration 0032 froze it. Its
# "A confirmar" predates #347, which made a blank limit mean "no MADES limit";
# the admin shows ``forms.MADES_LIMIT_HELP`` instead, so rewording this one
# would only cost a migration. Fold the new wording in with the next migration
# that touches this model.
_MADES_LIMIT_HELP = (
    "µg/m³, per MADES Resolución 259/2015. Leave blank while the value is not "
    'confirmed: the panel then shows "A confirmar" instead of a number.'
)


def _mades_limit_field(verbose_name: str):
    return models.DecimalField(
        verbose_name,
        max_digits=6,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text=_MADES_LIMIT_HELP,
    )


class MadesPmLimits(models.Model):
    """PM2.5 / PM10 reference limits from MADES, Resolución 259/2015.

    The institutional panel draws its "frente al límite MADES" cards and chart
    lines from these, served on ``/api/institution/me/``, so the frontend never
    carries a number of its own.

    A single row, kept in the database so staff can correct a limit from the
    admin when MADES confirms or changes one, without a deploy. The singleton
    is enforced by the table itself, not only by the admin hiding its "add"
    button: ``id`` defaults to 1 and a check constraint refuses any other, so
    a second row is an ``IntegrityError`` however it is written.

    Seeded by migration 0032 with the resolution's values: PM2.5 15 µg/m³
    annual and 30 µg/m³ 24 h; PM10 150 µg/m³ 24 h. The resolution sets no
    annual limit for PM10, so that field stays ``NULL``.

    ``NULL`` means there is no limit to compare against, and the panel shows
    no number. Never fill one in with a guess: a wrong limit tells an
    institution it is within the norm when it may not be.

    Stored as decimals rather than floats so what an operator types is what
    the panel shows (no ``40.000001``); :meth:`as_payload` turns whole numbers
    back into integers for the API.
    """

    SINGLETON_ID = 1

    id = models.PositiveSmallIntegerField(
        primary_key=True, default=SINGLETON_ID, editable=False
    )
    pm25_h24 = _mades_limit_field("PM2.5, 24-hour average")
    pm25_annual = _mades_limit_field("PM2.5, annual average")
    pm10_h24 = _mades_limit_field("PM10, 24-hour average")
    pm10_annual = _mades_limit_field("PM10, annual average")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mades_pm_limits"
        verbose_name = "MADES PM limits"
        verbose_name_plural = "MADES PM limits"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(id=1), name="mades_pm_limits_singleton"
            ),
        ]

    def __str__(self):
        return "MADES PM limits (Resolución 259/2015)"

    @staticmethod
    def _as_number(value):
        """``Decimal`` to the JSON number a client expects: ``150``, ``12.5``.

        A ``DecimalField`` reads back as ``Decimal("150.0")``, which DRF's
        renderer would emit as ``150.0`` (or a string, through a
        ``DecimalField`` serializer). Clients compare against these, and the
        contract since the limits lived in settings has been plain integers.
        """
        if value is None:
            return None
        return int(value) if value == value.to_integral_value() else float(value)

    def as_payload(self) -> dict[str, dict[str, int | float | None]]:
        """The ``limits`` object of ``/api/institution/me/``."""
        return {
            "pm25": {
                "h24": self._as_number(self.pm25_h24),
                "annual": self._as_number(self.pm25_annual),
            },
            "pm10": {
                "h24": self._as_number(self.pm10_h24),
                "annual": self._as_number(self.pm10_annual),
            },
        }

    @classmethod
    def current_payload(cls) -> dict[str, dict[str, int | float | None]]:
        """The limits as the API serves them, in one query.

        A missing row (deleted from a shell; the admin refuses to) answers with
        every limit ``null`` — "Sin límite MADES" on the panel — rather than a 500
        or a recreated row. Recreating would have to invent the values: the
        seeded ones may be exactly what staff had since corrected, and a stale
        limit shown as fact is the one outcome this model exists to avoid. The
        admin offers "add" again in that state, so the fix is one form away.
        """
        row = cls.objects.filter(pk=cls.SINGLETON_ID).first()
        if row is not None:
            return row.as_payload()
        logger.warning("MADES PM limits row is missing; serving every limit as null")
        return cls(id=cls.SINGLETON_ID).as_payload()
