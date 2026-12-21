"""The public/private boundary, end to end (WEB 09, #356).

One world for every test: gold still holds public and hidden stations side by
side, as it does until the pipeline's next enforced run. Each hidden station
is hidden a different way, so a route that only handled one of them fails:

* ``private``: its source is public, but the admin set a private station
  policy (all known sources start public; privacy is set per station);
* ``default_private``: in the catalog, fed by a source nobody registered, so
  it falls to the default (unknown sources are private);
* ``mixed``: a public source and an unknown one; a station is public through
  its sources only if all of them are;
* ``future``: published, but from a ``publish_from`` still to come;
* ``uncataloged``: a gold row the catalog does not know;
* ``foreign_private`` and ``shared``: private stations contracted by
  institution B, and by A and B together.

The hidden stations sit closest to the test coordinates and have the worst
air, so a route that ignored the guard would pick them.

What is checked: the route classification, the public routes (they never
serve a hidden station, and a hidden one answers exactly like a missing one),
fail-closed behaviour when the control schema cannot be read, institutional
access (anonymous, superuser, member, admin, another institution, a shared
contract), the environment endpoint, contract validity and the push senders.

Contract validity (expired, cancelled, draft, not started, ended) and reading
a private station after gold has dropped it are WEB 06 (#353): the panel
authorises by valid contract on ``default`` and reads respira_private, so the
world below seeds respira_private as respira-data would build it.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import OperationalError, connection
from django.test import SimpleTestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from private_data.models import StationEnvironmentReadings
from private_data.routers import PRIVATE_DATA_DB
from private_data.testing import PrivateDataTestCase

from .airgradient import FetchResult
from .control import EffectiveStationPolicy
from .control_fixtures import (
    catalog_station,
    make_private_for_tests,
    publish_for_tests,
    set_source_policy_for_tests,
)
from .models import (
    ActionLog,
    DeviceFollower,
    DeviceInstallation,
    InferenceResults,
    InferenceRuns,
    Institution,
    InstitutionAlert,
    InstitutionAlertRule,
    InstitutionContract,
    InstitutionRole,
    InstitutionUser,
    PushBroadcast,
    RegionReadings,
    Regions,
    SensorAlert,
    StationReadingsGold,
    Stations,
)
from .publication import SCOPE_STATION, PolicyChange, apply_policy_changes
from .push import (
    POLICY_UNAVAILABLE,
    broadcast_tokens,
    catch_up_follower,
    send_broadcast,
    send_institution_alerts,
    send_sensor_alerts,
)
from .tests_public_visibility import (
    GUARDED_PUBLIC_ROUTES,
    PUBLIC_ROUTES_WITHOUT_STATION_DATA,
)
from .tests_window_helpers import UnrestrictedWindowMixin
from .views import INSTALLATION_ID_HEADER

User = get_user_model()

NOW = timezone.now().replace(minute=0, second=0, microsecond=0)
TODAY = timezone.localdate()
PASSWORD = "S3ed!Pass99"

# Coordinates every hidden station is closer to than any public one.
NEAR = {"lat": -25.30, "lon": -57.50}
MISSING_ID = 999_999

# What an unreadable control schema looks like to every reader of it.
POLICY_DOWN = patch(
    "api.public_visibility.EffectiveStationPolicy.objects.filter",
    side_effect=OperationalError("connection refused"),
)


# --- the world ------------------------------------------------------------------

PUBLIC_KINDS = ("public", "public_respira")
HIDDEN_KINDS = (
    "private",
    "default_private",
    "mixed",
    "future",
    "uncataloged",
    "foreign_private",
    "shared",
)

# kind: (station_code, latitude offset, AQI, forecast value). The codes are
# AirGradient ones (respira_<locationId>) where a route only serves those, so
# a 404 there comes from the guard and not from the station's network.
STATION_SPECS = {
    "public": ("fiuna_101", 0.10, 40.0, 10),
    "public_respira": ("respira_701", 0.15, 45.0, 20),
    "private": ("respira_201", 0.00, 150.0, 90),
    "default_private": ("respira_301", 0.01, 160.0, 90),
    "mixed": ("respira_401", 0.02, 170.0, 90),
    "future": ("respira_501", 0.03, 180.0, 90),
    "uncataloged": ("respira_601", 0.04, 190.0, 90),
    "foreign_private": ("respira_801", 0.05, 200.0, 90),
    "shared": ("respira_901", 0.06, 210.0, 90),
}

# Environmental readings in respira_private, distinct per station so a
# response can be traced to the station it came from.
CO2 = {
    "private": 601.0,
    "public_respira": 701.0,
    "foreign_private": 801.0,
    "shared": 901.0,
}


def station_name(kind):
    return f"Isolation {kind.replace('_', ' ').title()}"


def normalised(response, *ids):
    """The response body with the requested ids masked, to compare two answers."""
    body = response.content.decode()
    for station_id in ids:
        body = body.replace(str(station_id), "<id>")
    return body


def reconcile_out_of_gold(station):
    """What the pipeline's next enforced run does: drop the station from gold.

    Raw SQL because the gold models refuse writes; the control rows stay, as
    they do in a real deployment.
    """
    with connection.cursor() as cursor:
        for model in (InferenceResults, StationReadingsGold):
            cursor.execute(
                f"DELETE FROM {model._meta.db_table} WHERE station_id = %s",
                [station.id],
            )
        cursor.execute(
            f"DELETE FROM {Stations._meta.db_table} WHERE id = %s", [station.id]
        )


class _IsolationWorld(PrivateDataTestCase):
    """Public and hidden stations in gold, two institutions, every kind of caller.

    Institution A holds ``private`` (privately), ``public_respira`` and
    ``shared``; B holds ``foreign_private`` and ``shared``. A has an admin and a
    member, B an admin. There is a superuser with no institution and a user
    with no institution at all.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.region = Regions.seed_for_tests(
            name="Gran Asunción", region_code="GA", has_weather_data=True
        )
        cls.stations = {}
        for kind, (code, offset, _aqi, _value) in STATION_SPECS.items():
            cls.stations[kind] = Stations.seed_for_tests(
                name=station_name(kind),
                station_code=code,
                region=cls.region,
                latitude=NEAR["lat"] - offset,
                longitude=NEAR["lon"] - offset,
                is_station_on=True,
            )
        s = cls.stations

        # Known sources start public; privacy is set per station.
        set_source_policy_for_tests("fiuna_airbyte", is_public=True)
        set_source_policy_for_tests("respira_airbyte", is_public=True)
        catalog_station(s["public"], sources=["fiuna_airbyte"])
        for kind in ("public_respira", "private", "foreign_private", "shared"):
            catalog_station(s[kind], sources=["respira_airbyte"])
        make_private_for_tests(s["private"], s["foreign_private"], s["shared"])
        catalog_station(s["default_private"], sources=["mystery_airbyte"])
        catalog_station(s["mixed"], sources=["respira_airbyte", "mystery_airbyte"])
        publish_for_tests(s["future"], publish_from=NOW + timedelta(days=3))
        # `uncataloged` stays a bare gold row.

        cls.inference_run = InferenceRuns.seed_for_tests(
            run_date=NOW - timedelta(hours=1),
            flow_run_id="flow",
            window_hours=24,
            min_points=6,
            model_6h_version="v1",
            model_12h_version="v1",
            started_at=NOW - timedelta(hours=1),
            status=InferenceRuns.Status.SUCCESS,
        )
        for kind, (_code, _offset, aqi, value) in STATION_SPECS.items():
            for hours_ago in (1, 2, 3):
                StationReadingsGold.seed_for_tests(
                    station=s[kind],
                    date_utc=NOW - timedelta(hours=hours_ago),
                    aqi_pm2_5=aqi + hours_ago,
                    pm2_5=aqi / 4,
                    pm10=aqi / 2,
                )
            point = [{"timestamp": "2026-01-01 00:00:00", "value": value}]
            InferenceResults.seed_for_tests(
                inference_run=cls.inference_run,
                station=s[kind],
                forecasts_6h=point,
                forecasts_12h=point,
                aqi_input=point,
            )
        RegionReadings.seed_for_tests(
            region=cls.region,
            date_utc=NOW - timedelta(hours=1),
            aqi_region_avg=60.0,
        )

        cls.institution_a = Institution.objects.create(legal_name="Institución A")
        cls.institution_b = Institution.objects.create(legal_name="Institución B")
        cls.contracts = {}
        for institution, kinds in (
            (cls.institution_a, ("private", "public_respira", "shared")),
            (cls.institution_b, ("foreign_private", "shared")),
        ):
            for kind in kinds:
                cls.contracts[(institution.pk, kind)] = cls.contract(
                    institution, s[kind]
                )

        cls.a_admin = cls.user("admin@a.example", cls.institution_a)
        cls.a_member = cls.user(
            "member@a.example", cls.institution_a, role=InstitutionRole.MEMBER
        )
        cls.b_admin = cls.user("admin@b.example", cls.institution_b)
        cls.outsider = cls.user("nobody@example.com")
        cls.root = User.objects.create_superuser(
            email="root@example.com", password=PASSWORD
        )

        # respira_private as respira-data builds it: every station gold has,
        # with its readings; the panel reads these, not gold (WEB 06).
        for kind, (_code, _offset, aqi, _value) in STATION_SPECS.items():
            cls.seed_private_station(s[kind])
            for hours_ago in (1, 2, 3):
                cls.seed_private_reading(
                    s[kind].id,
                    NOW - timedelta(hours=hours_ago),
                    aqi_pm2_5=aqi + hours_ago,
                    pm2_5=aqi / 4,
                    pm10=aqi / 2,
                )
        for kind, co2 in CO2.items():
            cls.seed_environment(s[kind].id, NOW - timedelta(hours=1), co2=co2)

    @classmethod
    def contract(cls, institution, station, **fields):
        values = {
            "contract_status": InstitutionContract.ContractStatus.ACTIVE,
            "start_date": TODAY - timedelta(days=365),
            **fields,
        }
        return InstitutionContract.objects.create(
            institution=institution,
            station=station,
            # Set, not left to the backfill: WEB 06 authorises by code.
            station_code=station.station_code,
            **values,
        )

    @classmethod
    def user(cls, email, institution=None, role=InstitutionRole.ADMIN):
        user = User.objects.create_user(username=email, email=email, password=PASSWORD)
        if institution is not None:
            InstitutionUser.objects.create(
                user=user, institution=institution, role=role
            )
        return user

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.s = self.stations

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client


# --- route classification ---------------------------------------------------------

# AllowAny entry points of the institutional panel: they serve no data.
INSTITUTION_ENTRY_ROUTES = {
    "institution-login",
    "institution-password-reset",
    "institution-password-reset-confirm",
    "auth-token",
}
PUBLIC_ROUTES = (
    GUARDED_PUBLIC_ROUTES
    | PUBLIC_ROUTES_WITHOUT_STATION_DATA
    | INSTITUTION_ENTRY_ROUTES
)

# Every institutional route, with the methods it answers. Each one is driven
# by the anonymous and the superuser tests below, so a new one is covered as
# soon as it is listed here.
INSTITUTIONAL_ROUTES = {
    "institution-list": ("get",),
    "institution-detail": ("get",),
    "institution-me": ("get",),
    "institution-dashboard": ("get",),
    "institution-readings": ("get",),
    "institution-environment": ("get",),
    "institution-stations": ("get",),
    "institution-team": ("get", "post"),
    "institution-alerts": ("get",),
    "institution-notifications": ("get",),
    "institution-report-months": ("get",),
    "institution-monthly-report": ("get",),
    "institution-raw-export": ("get",),
    "institution-logout": ("post",),
    "action-logs-list": ("get", "post"),
    "alert-rules-list": ("get", "post"),
    "alert-rules-detail": ("get",),
    "alert-rules-pause": ("post",),
    "alert-rules-resume": ("post",),
}

# Backoffice: platform staff only. Everything in the `admin` namespace (the
# Django Admin) is backoffice too, named or not.
ADMIN_ROUTES = {
    "admin-users-list",
    "admin-users-detail",
    "admin_password_reset",
    "password_reset_done",
    "password_reset_confirm",
    "password_reset_complete",
}
ADMIN_NAMESPACE = "admin"

# Institutional routes addressed to one rule. The tests below never reach the
# lookup: every caller they use is refused by the permission check first.
ALERT_RULE_OBJECT_ROUTES = {
    "alert-rules-detail",
    "alert-rules-pause",
    "alert-rules-resume",
}


def _routes(resolver, namespace=None, prefix=""):
    """``(namespace, name, route)`` for every pattern under ``resolver``."""
    for pattern in resolver.url_patterns:
        if isinstance(pattern, URLResolver):
            inner = ":".join(n for n in (namespace, pattern.namespace) if n) or None
            yield from _routes(pattern, inner, prefix + str(pattern.pattern))
        elif isinstance(pattern, URLPattern):
            yield namespace, pattern.name, prefix + str(pattern.pattern)


class RouteClassificationTests(SimpleTestCase):
    """Every URL is public, institutional or admin, on purpose."""

    def test_every_route_is_classified(self):
        unclassified = set()
        for namespace, name, route in _routes(get_resolver()):
            if namespace == ADMIN_NAMESPACE:
                continue
            if name is None:
                unclassified.add(route)
            elif not (
                name in PUBLIC_ROUTES
                or name in INSTITUTIONAL_ROUTES
                or name in ADMIN_ROUTES
            ):
                unclassified.add(name)
        self.assertEqual(
            unclassified,
            set(),
            "Classify the new route in api/tests_isolation.py (and, if it is "
            "public, in api/tests_public_visibility.py).",
        )

    def test_no_route_is_in_two_classes(self):
        self.assertEqual(PUBLIC_ROUTES & set(INSTITUTIONAL_ROUTES), set())
        self.assertEqual(PUBLIC_ROUTES & ADMIN_ROUTES, set())
        self.assertEqual(set(INSTITUTIONAL_ROUTES) & ADMIN_ROUTES, set())

    def test_every_classified_route_exists(self):
        names = {name for _ns, name, _route in _routes(get_resolver()) if name}
        stale = (PUBLIC_ROUTES | set(INSTITUTIONAL_ROUTES) | ADMIN_ROUTES) - names
        self.assertEqual(stale, set())


# --- public endpoints -------------------------------------------------------------


def station_routes(station_id):
    """Every public route that takes a station id."""
    return {
        "detail": reverse("stations-detail", args=[station_id]),
        "forecast": reverse("stations-forecast", args=[station_id]),
        "boxplot": reverse("stations-boxplot", args=[station_id]),
        "map": reverse("map") + f"?entity=station&id={station_id}",
        "export": reverse("public-station-export", args=[station_id]),
    }


class PublicEndpointsHideTests(_IsolationWorld):
    """No public route serves a hidden station, or tells it apart from a missing one."""

    def assertNamesNoHiddenStation(self, response):
        body = response.content.decode()
        for kind in HIDDEN_KINDS:
            station = self.s[kind]
            self.assertNotIn(station.name, body, kind)
            self.assertNotIn(station.station_code, body, kind)

    def list_ids(self, client=None):
        response = (client or self.client).get(reverse("stations-list"))
        self.assertEqual(response.status_code, 200)
        return {station["id"] for station in response.json()}

    def test_the_list_shows_only_public_stations(self):
        response = self.client.get(reverse("stations-list"))
        self.assertEqual(
            {station["id"] for station in response.json()},
            {self.s[kind].id for kind in PUBLIC_KINDS},
        )
        self.assertNamesNoHiddenStation(response)

    def test_known_sources_are_public_and_privacy_is_per_station(self):
        decisions = dict(
            EffectiveStationPolicy.objects.values_list("station_code", "is_public")
        )
        self.assertTrue(decisions["respira_701"])  # respira_airbyte, no override
        self.assertFalse(decisions["respira_201"])  # same source, made private
        self.assertFalse(decisions["respira_301"])  # unknown source
        self.assertFalse(decisions["respira_401"])  # one unknown source of two
        self.assertNotIn("respira_601", decisions)  # not in the catalog

    def test_every_station_route_is_404_for_every_hidden_station(self):
        with patch("api.public_exports.fetch_past_measures") as fetch:
            for kind in HIDDEN_KINDS:
                for route, url in station_routes(self.s[kind].id).items():
                    with self.subTest(kind=kind, route=route):
                        self.assertEqual(self.client.get(url).status_code, 404)
        fetch.assert_not_called()

    def test_a_hidden_station_answers_exactly_like_a_missing_one(self):
        missing = {
            route: self.client.get(url)
            for route, url in station_routes(MISSING_ID).items()
        }
        for kind in HIDDEN_KINDS:
            station_id = self.s[kind].id
            for route, url in station_routes(station_id).items():
                with self.subTest(kind=kind, route=route):
                    hidden = self.client.get(url)
                    self.assertEqual(hidden.status_code, missing[route].status_code)
                    self.assertEqual(
                        normalised(hidden, station_id),
                        normalised(missing[route], MISSING_ID),
                    )

    def test_public_station_routes_answer(self):
        routes = station_routes(self.s["public"].id)
        del routes["export"]  # FIUNA: no AirGradient export
        for route, url in routes.items():
            with self.subTest(route=route):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_nearest_station_skips_every_closer_hidden_one(self):
        response = self.client.get(reverse("nearest-station"), NEAR)
        self.assertEqual(response.json()["id"], self.s["public"].id)
        self.assertNamesNoHiddenStation(response)

    def test_region_forecasts_average_public_stations_only(self):
        # Public forecasts are 10 and 20; any hidden station would pull the
        # mean towards 90.
        responses = {
            "region": self.client.get(
                reverse("map"), {"entity": "region", "id": self.region.id}
            ),
            "nearest-region": self.client.get(reverse("nearest-region"), NEAR),
        }
        for route, response in responses.items():
            with self.subTest(route=route):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["forecast_6h"][0]["value"], 15)
                self.assertNamesNoHiddenStation(response)

    def test_a_hidden_station_cannot_be_followed(self):
        def follow(station_id):
            return self.client.post(
                reverse("device-followers"),
                {"station": station_id},
                format="json",
                headers={INSTALLATION_ID_HEADER: str(uuid.uuid4())},
            )

        missing = follow(MISSING_ID)
        with patch("api.views.catch_up_follower") as catch_up:
            for kind in HIDDEN_KINDS:
                station_id = self.s[kind].id
                with self.subTest(kind=kind):
                    response = follow(station_id)
                    self.assertEqual(response.status_code, missing.status_code)
                    self.assertEqual(
                        normalised(response, station_id),
                        normalised(missing, MISSING_ID),
                    )
        self.assertFalse(DeviceFollower.objects.exists())
        catch_up.assert_not_called()

    def test_an_existing_follow_of_a_hidden_station_reads_as_gone(self):
        # Follows written behind Django's back, as a policy changed outside
        # it would leave them.
        installation_id = uuid.uuid4()
        installation, _ = DeviceInstallation.register(installation_id)
        for kind in HIDDEN_KINDS:
            DeviceFollower.objects.create(
                installation=installation, station_code=self.s[kind].station_code
            )
        response = self.client.get(
            reverse("device-followers"),
            headers={INSTALLATION_ID_HEADER: str(installation_id)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), len(HIDDEN_KINDS))
        for follow in response.json():
            with self.subTest(code=follow["station_code"]):
                self.assertIsNone(follow["station"])
                self.assertIsNone(follow["station_name"])
        for kind in HIDDEN_KINDS:
            self.assertNotIn(self.s[kind].name, response.content.decode())

    def test_signing_in_does_not_widen_the_public_api(self):
        # A's admin holds a contract on `private` and `shared`; the superuser
        # can do anything in the backoffice. Neither sees more here.
        public_ids = {self.s[kind].id for kind in PUBLIC_KINDS}
        for user in (self.a_admin, self.a_member, self.root):
            client = APIClient()
            client.force_authenticate(user)
            with self.subTest(user=user.email):
                self.assertEqual(self.list_ids(client), public_ids)
                for kind in ("private", "shared", "future"):
                    for route, url in station_routes(self.s[kind].id).items():
                        if route == "export":
                            continue
                        self.assertEqual(client.get(url).status_code, 404, route)


class PublicToPrivateTests(_IsolationWorld):
    """A public station made private, before and after the pipeline reconciles."""

    def privatize(self, station):
        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, station.station_code, False)],
            actor="root@example.com",
            reason="Contract signed: private from now on.",
        )

    def test_hidden_at_once_and_unchanged_after_reconciling(self):
        station = self.s["public_respira"]
        routes = station_routes(station.id)
        with patch("api.public_exports.fetch_past_measures") as fetch:
            fetch.return_value = FetchResult(rows=[], failed_windows=0)
            self.assertEqual(self.client.get(routes["detail"]).status_code, 200)

            self.privatize(station)
            # No pipeline run yet: gold still has every row.
            self.assertTrue(
                StationReadingsGold.objects.filter(station=station).exists()
            )
            before = {route: self.client.get(url) for route, url in routes.items()}

            reconcile_out_of_gold(station)
            after = {route: self.client.get(url) for route, url in routes.items()}

        for route in routes:
            with self.subTest(route=route):
                self.assertEqual(before[route].status_code, 404)
                # Nothing tells a caller whether gold has caught up.
                self.assertEqual(after[route].status_code, 404)
                self.assertEqual(before[route].content, after[route].content)
        self.assertNotIn(
            station.id,
            {row["id"] for row in self.client.get(reverse("stations-list")).json()},
        )

    def test_privatizing_removes_its_public_followers(self):
        station = self.s["public_respira"]
        installation, _ = DeviceInstallation.register(uuid.uuid4())
        DeviceFollower.objects.create(
            installation=installation, station_code=station.station_code
        )
        self.privatize(station)
        self.assertFalse(
            DeviceFollower.objects.filter(station_code=station.station_code).exists()
        )

    def test_ids_and_links_are_stable_across_privatizing_and_republishing(self):
        station = self.s["public_respira"]
        detail = reverse("stations-detail", args=[station.id])
        installation_id = uuid.uuid4()
        installation, _ = DeviceInstallation.register(installation_id)
        DeviceFollower.objects.create(
            installation=installation, station_code=station.station_code
        )

        def followed_ids():
            response = self.client.get(
                reverse("device-followers"),
                headers={INSTALLATION_ID_HEADER: str(installation_id)},
            )
            return [follow["station"] for follow in response.json()]

        # Hidden behind Django's back (no signal), so the follow survives.
        make_private_for_tests(station)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(followed_ids(), [None])

        publish_for_tests(station)
        response = self.client.get(detail)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], station.id)
        self.assertEqual(followed_ids(), [station.id])


# --- fail closed ------------------------------------------------------------------


class ControlUnreadableTests(_IsolationWorld):
    """An unreadable control schema serves nothing public, to anyone."""

    def setUp(self):
        super().setUp()
        self.installation_id = uuid.uuid4()
        installation, _ = DeviceInstallation.register(self.installation_id)
        DeviceFollower.objects.create(
            installation=installation, station_code=self.s["public"].station_code
        )

    def public_requests(self):
        public_id = self.s["public"].id
        headers = {INSTALLATION_ID_HEADER: str(self.installation_id)}
        requests = {
            f"{route}-public": ("get", url, {})
            for route, url in station_routes(public_id).items()
        }
        requests.update(
            {
                f"{route}-private": ("get", url, {})
                for route, url in station_routes(self.s["private"].id).items()
            }
        )
        requests.update(
            {
                "list": ("get", reverse("stations-list"), {}),
                "nearest-station": (
                    "get",
                    reverse("nearest-station") + "?lat=-25.3&lon=-57.5",
                    {},
                ),
                "nearest-region": (
                    "get",
                    reverse("nearest-region") + "?lat=-25.3&lon=-57.5",
                    {},
                ),
                "region-map": (
                    "get",
                    reverse("map") + f"?entity=region&id={self.region.id}",
                    {},
                ),
                "followers-list": (
                    "get",
                    reverse("device-followers"),
                    {"headers": headers},
                ),
                "follow": (
                    "post",
                    reverse("device-followers"),
                    {
                        "data": {"station": public_id},
                        "format": "json",
                        "headers": {INSTALLATION_ID_HEADER: str(uuid.uuid4())},
                    },
                ),
            }
        )
        return requests

    def assertEveryPublicRouteIs503(self, client):
        with (
            patch("api.public_exports.fetch_past_measures") as fetch,
            patch("api.views.catch_up_follower") as catch_up,
        ):
            for name, (method, url, kwargs) in self.public_requests().items():
                with self.subTest(route=name):
                    response = getattr(client, method)(url, **kwargs)
                    self.assertEqual(response.status_code, 503)
                    body = response.content.decode()
                    self.assertNotIn("connection refused", body)
                    for kind in (*PUBLIC_KINDS, *HIDDEN_KINDS):
                        self.assertNotIn(self.s[kind].name, body)
        fetch.assert_not_called()
        catch_up.assert_not_called()
        self.assertEqual(DeviceFollower.objects.count(), 1)

    def test_every_public_route_answers_503(self):
        with POLICY_DOWN:
            self.assertEveryPublicRouteIs503(self.client)

    def test_signing_in_does_not_bypass_it(self):
        for user in (self.a_admin, self.root):
            client = APIClient()
            client.force_authenticate(user)
            with self.subTest(user=user.email), POLICY_DOWN:
                self.assertEveryPublicRouteIs503(client)

    def test_a_missing_policy_view_answers_503_everywhere(self):
        # The real failure rather than a mock; rolled back with the test.
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER VIEW respira_control.effective_station_policy "
                "RENAME TO effective_station_policy_gone"
            )
        self.assertEveryPublicRouteIs503(self.client)


# --- institutional endpoints -----------------------------------------------------


def institutional_station_routes():
    """The institutional routes that read one station, chosen with ``station``."""
    return {
        "dashboard": reverse("institution-dashboard"),
        "readings": reverse("institution-readings"),
        "environment": reverse("institution-environment"),
        "report-months": reverse("institution-report-months"),
        "monthly-report": reverse("institution-monthly-report"),
        "raw-export": reverse("institution-raw-export"),
    }


def institutional_feed_routes():
    """The institutional lists ``station`` narrows (a foreign one empties them)."""
    return {
        "alerts": reverse("institution-alerts"),
        "notifications": reverse("institution-notifications"),
        "action-logs": reverse("action-logs-list"),
    }


class _InstitutionalTestCase(_IsolationWorld):
    def setUp(self):
        super().setUp()
        fetch = patch(
            "api.exports.fetch_past_measures",
            return_value=FetchResult(rows=[], failed_windows=0),
        )
        fetch.start()
        self.addCleanup(fetch.stop)

    def read_station(self, user, station_id):
        """Every one-station route, as ``user``, for ``station_id``."""
        client = self.as_user(user)
        return {
            route: client.get(url, {"station": station_id})
            for route, url in institutional_station_routes().items()
        }

    def assertReadable(self, user, station):
        for route, response in self.read_station(user, station.id).items():
            with self.subTest(user=user.email, station=station.name, route=route):
                self.assertEqual(response.status_code, 200, response.content[:200])

    def assertNotFound(self, user, station_id):
        for route, response in self.read_station(user, station_id).items():
            with self.subTest(user=user.email, station=station_id, route=route):
                self.assertEqual(response.status_code, 404)

    def offered_sensors(self, user):
        response = self.as_user(user).get(reverse("institution-dashboard"))
        if response.status_code != 200:
            return set()
        return {sensor["id"] for sensor in response.json()["available_sensors"]}


class InstitutionalAccessTests(_InstitutionalTestCase):
    def url_for(self, name):
        if name == "institution-detail":
            return reverse(name, args=[self.institution_a.pk])
        if name in ALERT_RULE_OBJECT_ROUTES:
            return reverse(name, args=[MISSING_ID])
        return reverse(name)

    def test_anonymous_is_refused_everywhere(self):
        client = APIClient()
        for name, methods in INSTITUTIONAL_ROUTES.items():
            for method in methods:
                with self.subTest(route=name, method=method):
                    response = getattr(client, method)(self.url_for(name))
                    self.assertIn(response.status_code, (401, 403))
        self.assertFalse(ActionLog.objects.exists())

    def test_a_superuser_without_an_institution_gets_no_institutional_data(self):
        client = self.as_user(self.root)
        for name, methods in INSTITUTIONAL_ROUTES.items():
            for method in methods:
                with self.subTest(route=name, method=method):
                    response = getattr(client, method)(self.url_for(name))
                    self.assertEqual(response.status_code, 403)

    def test_a_user_without_an_institution_is_refused(self):
        client = self.as_user(self.outsider)
        for name in INSTITUTIONAL_ROUTES:
            with self.subTest(route=name):
                self.assertEqual(client.get(self.url_for(name)).status_code, 403)

    def test_members_and_admins_read_their_private_and_public_stations(self):
        for user in (self.a_member, self.a_admin):
            for kind in ("private", "public_respira", "shared"):
                self.assertReadable(user, self.s[kind])

    def test_the_private_environment_is_the_callers_own(self):
        response = self.as_user(self.a_member).get(
            reverse("institution-environment"), {"station": self.s["private"].id}
        )
        self.assertEqual(response.json()["latest"]["co2"], CO2["private"])

    def test_another_institutions_station_is_a_404(self):
        self.assertNotFound(self.a_admin, self.s["foreign_private"].id)
        self.assertNotFound(self.b_admin, self.s["private"].id)
        self.assertNotFound(self.b_admin, self.s["public_respira"].id)

    def test_another_institutions_station_answers_like_a_missing_one(self):
        foreign_id = self.s["foreign_private"].id
        foreign = self.read_station(self.a_admin, foreign_id)
        missing = self.read_station(self.a_admin, MISSING_ID)
        # Hidden from the public and contracted by nobody at all.
        unowned_id = self.s["default_private"].id
        unowned = self.read_station(self.a_admin, unowned_id)
        for route in institutional_station_routes():
            with self.subTest(route=route):
                self.assertEqual(foreign[route].status_code, 404)
                self.assertEqual(
                    normalised(foreign[route], foreign_id),
                    normalised(missing[route], MISSING_ID),
                )
                self.assertEqual(
                    normalised(unowned[route], unowned_id),
                    normalised(missing[route], MISSING_ID),
                )

    def test_a_foreign_station_empties_the_feeds_like_a_missing_one(self):
        InstitutionAlert.objects.create(
            institution=self.institution_b,
            station=self.s["foreign_private"],
            aqi_value=180,
            alert_threshold=100,
        )
        ActionLog.objects.create(
            institution=self.institution_b,
            station=self.s["foreign_private"],
            note="Cerramos las ventanas.",
        )
        client = self.as_user(self.a_admin)
        foreign_id = self.s["foreign_private"].id
        for route, url in institutional_feed_routes().items():
            with self.subTest(route=route):
                foreign = client.get(url, {"station": foreign_id})
                missing = client.get(url, {"station": MISSING_ID})
                self.assertEqual(foreign.status_code, 200)
                self.assertEqual(foreign.json(), missing.json())
                self.assertNotIn("Cerramos", foreign.content.decode())

    def test_a_shared_contract_serves_both_institutions(self):
        shared = self.s["shared"]
        for user in (self.a_admin, self.b_admin):
            self.assertReadable(user, shared)
            response = self.as_user(user).get(
                reverse("institution-environment"), {"station": shared.id}
            )
            self.assertEqual(response.json()["latest"]["co2"], CO2["shared"])

    def test_each_institution_is_offered_only_its_own_sensors(self):
        s = self.s
        self.assertEqual(
            self.offered_sensors(self.a_member),
            {s["private"].id, s["public_respira"].id, s["shared"].id},
        )
        self.assertEqual(
            self.offered_sensors(self.b_admin),
            {s["foreign_private"].id, s["shared"].id},
        )

    def test_a_member_cannot_write(self):
        response = self.as_user(self.a_member).post(
            reverse("action-logs-list"),
            {"station": self.s["private"].id, "note": "Ventilamos."},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ActionLog.objects.exists())

    def test_an_admin_writes_only_about_its_own_stations(self):
        client = self.as_user(self.a_admin)
        own = client.post(
            reverse("action-logs-list"),
            {"station": self.s["private"].id, "note": "Ventilamos."},
            format="json",
        )
        foreign = client.post(
            reverse("action-logs-list"),
            {"station": self.s["foreign_private"].id, "note": "Ventilamos."},
            format="json",
        )
        self.assertEqual(own.status_code, 201)
        self.assertEqual(foreign.status_code, 400)
        self.assertEqual(
            list(ActionLog.objects.values_list("station_id", flat=True)),
            [self.s["private"].id],
        )

    def test_recording_an_action_on_a_foreign_station_answers_like_a_missing_one(
        self,
    ):
        # The station id is resolved only through the caller's own contracts
        # (ActionLogSerializer.validate_station), so a station that exists and
        # one that does not get the same 400: an institution admin cannot use
        # the action log to tell which ids are real stations.
        client = self.as_user(self.a_admin)

        def record(station_id):
            return client.post(
                reverse("action-logs-list"),
                {"station": station_id, "note": "Ventilamos."},
                format="json",
            )

        foreign_id = self.s["foreign_private"].id
        foreign = record(foreign_id)
        missing = record(MISSING_ID)
        self.assertEqual(foreign.status_code, missing.status_code)
        self.assertEqual(
            normalised(foreign, foreign_id), normalised(missing, MISSING_ID)
        )

    def test_another_institution_is_refused_and_named_nowhere(self):
        # The detail route answered 403 for an institution that exists; WEB 08
        # (#355) makes it the same 404 as a missing id. Either way it must
        # reveal nothing about it.
        response = self.as_user(self.a_admin).get(
            reverse("institution-detail", args=[self.institution_b.pk])
        )
        self.assertIn(response.status_code, (403, 404))
        self.assertNotIn("Institución B", response.content.decode())
        listed = self.as_user(self.a_admin).get(reverse("institution-list"))
        self.assertEqual([row["id"] for row in listed.json()], [self.institution_a.pk])

    def test_institutional_users_are_kept_out_of_the_backoffice(self):
        client = self.as_user(self.a_admin)
        self.assertEqual(client.get(reverse("admin-users-list")).status_code, 403)
        self.assertEqual(
            client.get(
                reverse("admin-users-detail", args=[self.b_admin.pk])
            ).status_code,
            403,
        )
        self.client.force_login(self.a_admin)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("admin:login"), response["Location"])


# --- contract validity (WEB 06) ----------------------------------------------------


class ContractValidityTests(_InstitutionalTestCase):
    """Only an active contract that has started and not ended grants access.

    Each case changes A's contract on ``private`` and asks for that station:
    every one-station route must answer 404, and the dashboard must no longer
    offer it.
    """

    def set_contract(self, **fields):
        contract = self.contracts[(self.institution_a.pk, "private")]
        for field, value in fields.items():
            setattr(contract, field, value)
        contract.save()

    def assertRevoked(self):
        station = self.s["private"]
        self.assertNotFound(self.a_admin, station.id)
        self.assertNotIn(station.id, self.offered_sensors(self.a_admin))

    def test_an_active_contract_without_an_end_grants_access(self):
        self.set_contract(end_date=None)
        self.assertReadable(self.a_admin, self.s["private"])

    def test_an_active_contract_ending_later_grants_access(self):
        self.set_contract(end_date=TODAY + timedelta(days=30))
        self.assertReadable(self.a_admin, self.s["private"])

    def test_an_expired_contract_is_a_404(self):
        self.set_contract(contract_status=InstitutionContract.ContractStatus.EXPIRED)
        self.assertRevoked()

    def test_a_cancelled_contract_is_a_404(self):
        self.set_contract(contract_status=InstitutionContract.ContractStatus.CANCELLED)
        self.assertRevoked()

    def test_a_draft_contract_is_a_404(self):
        self.set_contract(contract_status=InstitutionContract.ContractStatus.DRAFT)
        self.assertRevoked()

    def test_a_contract_that_has_not_started_is_a_404(self):
        self.set_contract(start_date=TODAY + timedelta(days=2))
        self.assertRevoked()

    def test_an_active_contract_past_its_end_date_is_a_404(self):
        self.set_contract(end_date=TODAY - timedelta(days=2))
        self.assertRevoked()

    def test_an_invalid_contract_is_never_the_default_sensor(self):
        # Only invalid contracts left: nothing to fall back on.
        for kind in ("private", "public_respira", "shared"):
            contract = self.contracts[(self.institution_a.pk, kind)]
            contract.contract_status = InstitutionContract.ContractStatus.EXPIRED
            contract.save()
        response = self.as_user(self.a_admin).get(reverse("institution-dashboard"))
        self.assertEqual(response.status_code, 404)

    def test_a_shared_sensor_stays_with_the_institution_whose_contract_is_valid(self):
        contract = self.contracts[(self.institution_b.pk, "shared")]
        contract.contract_status = InstitutionContract.ContractStatus.CANCELLED
        contract.save()
        self.assertReadable(self.a_admin, self.s["shared"])
        self.assertNotFound(self.b_admin, self.s["shared"].id)

    def test_a_private_station_is_still_served_after_gold_drops_it(self):
        # WEB 06 resolves authorised codes on `default` and reads private, so
        # the panel does not depend on the station's gold row.
        station = self.s["private"]
        reconcile_out_of_gold(station)
        response = self.as_user(self.a_admin).get(
            reverse("institution-environment"), {"station": station.id}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["latest"]["co2"], CO2["private"])


# --- environment endpoint ----------------------------------------------------------


class EnvironmentEndpointTests(_InstitutionalTestCase):
    def get(self, user, station_id):
        return self.as_user(user).get(
            reverse("institution-environment"), {"station": station_id}
        )

    def test_a_foreign_station_is_a_404(self):
        response = self.get(self.a_admin, self.s["foreign_private"].id)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(str(CO2["foreign_private"]), response.content.decode())

    def test_without_the_private_data_alias_it_is_a_503(self):
        with patch.dict(settings.DATABASES):
            del settings.DATABASES[PRIVATE_DATA_DB]
            own = self.get(self.a_admin, self.s["private"].id)
            foreign = self.get(self.a_admin, self.s["foreign_private"].id)
        self.assertEqual(own.status_code, 503)
        self.assertNotIn(str(CO2["private"]), own.content.decode())
        # Isolation is decided first: a 503 never confirms someone else's sensor.
        self.assertEqual(foreign.status_code, 404)

    def test_an_unreadable_private_schema_is_a_503(self):
        with (
            patch.object(StationEnvironmentReadings._meta, "db_table", "gone"),
            self.assertLogs("private_data.service", "WARNING"),
        ):
            response = self.get(self.a_admin, self.s["private"].id)
        self.assertEqual(response.status_code, 503)

    def test_private_data_is_independent_of_the_public_control(self):
        # Institutional data does not go through the public guard: a control
        # outage closes the public API, not the panel.
        with POLICY_DOWN:
            response = self.get(self.a_member, self.s["private"].id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["latest"]["co2"], CO2["private"])


# --- pushes -----------------------------------------------------------------------


class Capture:
    """Stands in for Expo, recording what would have been sent."""

    def __init__(self):
        self.messages = []

    def __call__(self, messages):
        self.messages.extend(messages)
        return [{"status": "ok", "id": f"tk-{i}"} for i in range(len(messages))]

    def recipients(self):
        return sorted(message["to"] for message in self.messages)


@override_settings(SENSOR_ALERTS_ENABLED=True)
class PushIsolationTests(UnrestrictedWindowMixin, _IsolationWorld):
    """No sender reaches the followers of a hidden station (WEB 07).

    Every station is followed and has bad air right now. The follows were
    written directly, as a policy changed outside Django leaves them, so the
    senders' own check is the only thing in the way.
    """

    def setUp(self):
        super().setUp()
        for kind in (*PUBLIC_KINDS, *HIDDEN_KINDS):
            station = self.s[kind]
            StationReadingsGold.seed_for_tests(
                station=station, date_utc=timezone.now(), aqi_pm2_5=190.0
            )
            installation, _ = DeviceInstallation.register(
                uuid.uuid4(), push_token=f"token-{kind}"
            )
            DeviceFollower.objects.create(
                installation=installation, station_code=station.station_code
            )
        self.public_tokens = sorted(f"token-{kind}" for kind in PUBLIC_KINDS)

    def rule(self, station):
        return InstitutionAlertRule.objects.create(
            institution=self.institution_a,
            station=station,
            threshold=50,
            push_title="Aviso",
            push_body="{station} supera el umbral.",
        )

    def test_level_alerts_reach_only_public_followers(self):
        capture = Capture()
        with patch("api.push._post_batch", side_effect=capture):
            send_sensor_alerts()
        self.assertEqual(capture.recipients(), self.public_tokens)
        hidden_codes = [self.s[kind].station_code for kind in HIDDEN_KINDS]
        self.assertFalse(
            SensorAlert.objects.filter(station_code__in=hidden_codes).exists()
        )

    def test_institutional_rules_on_hidden_stations_send_nothing(self):
        for kind in ("private", "shared", "public_respira"):
            self.rule(self.s[kind])
        capture = Capture()
        with patch("api.push._post_batch", side_effect=capture):
            send_institution_alerts()
        self.assertEqual(capture.recipients(), ["token-public_respira"])

    def test_no_catch_up_about_a_hidden_station(self):
        with patch("api.push._post_batch") as post:
            for kind in HIDDEN_KINDS:
                station = self.s[kind]
                installation = DeviceFollower.objects.get(
                    station_code=station.station_code
                ).installation
                with self.subTest(kind=kind):
                    self.assertFalse(catch_up_follower(installation, station))
        post.assert_not_called()

    def test_station_broadcasts_about_a_hidden_station_reach_nobody(self):
        with patch("api.push._post_batch") as post:
            for kind in HIDDEN_KINDS:
                broadcast = PushBroadcast.objects.create(
                    scope=PushBroadcast.SCOPE_STATION,
                    station=self.s[kind],
                    push_title="Mantenimiento",
                    push_body="El martes.",
                )
                with self.subTest(kind=kind):
                    self.assertEqual(broadcast_tokens(broadcast), [])
                    self.assertEqual(send_broadcast(broadcast).accepted, 0)
        post.assert_not_called()

    def test_an_institution_broadcast_reaches_only_its_public_stations(self):
        broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_INSTITUTION,
            institution=self.institution_a,
            push_title="Sin clases",
            push_body="Mañana.",
        )
        self.assertEqual(broadcast_tokens(broadcast), ["token-public_respira"])

    def test_an_unreadable_control_sends_nothing_about_any_station(self):
        self.rule(self.s["public_respira"])
        broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_STATION,
            station=self.s["public"],
            push_title="Mantenimiento",
            push_body="El martes.",
        )
        with POLICY_DOWN, patch("api.push._post_batch") as post:
            self.assertEqual(send_sensor_alerts().errors, [POLICY_UNAVAILABLE])
            self.assertEqual(send_institution_alerts().errors, [POLICY_UNAVAILABLE])
            self.assertEqual(broadcast_tokens(broadcast), [])
        post.assert_not_called()
