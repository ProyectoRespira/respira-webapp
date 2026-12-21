"""Tests for the immediate, fail-closed public guard (WEB 04).

Gold still holds a private station's rows until the pipeline's next enforced
run, so every public route must decide visibility itself, on every request,
from ``effective_station_policy``. These tests seed gold with a public and a
private station side by side and check each route serves only the first; that
a policy change applies on the next request; that data from before
``publish_from`` is never served; and that a policy that cannot be read makes
the public API answer 503, never wider.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import OperationalError, connection
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .airgradient import FetchResult
from .control_fixtures import (
    catalog_station,
    make_private_for_tests,
    publish_for_tests,
    set_source_policy_for_tests,
)
from .models import (
    DeviceFollower,
    DeviceInstallation,
    InferenceResults,
    InferenceRuns,
    RegionReadings,
    Regions,
    StationReadingsGold,
    Stations,
)
from .publication import SCOPE_STATION, PolicyChange, apply_policy_changes
from .views import INSTALLATION_ID_HEADER

User = get_user_model()

NOW = timezone.now().replace(minute=0, second=0, microsecond=0)
INSTALLATION_ID = str(uuid.uuid4())


class _PublicGuardTestCase(TestCase):
    """Gold with a public and a private station, both on and in one region.

    The private one is the closer to the test coordinates and has the worse
    air, so any route that ignored the guard would pick it.
    """

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.region = Regions.seed_for_tests(
            name="Gran Asunción", region_code="GA", has_weather_data=True
        )
        self.public = Stations.seed_for_tests(
            name="FIUNA: Campus",
            station_code="fiuna_1",
            region=self.region,
            latitude=-25.40,
            longitude=-57.60,
            is_station_on=True,
        )
        self.private = Stations.seed_for_tests(
            name="Respira: Private site",
            station_code="respira_191355",
            region=self.region,
            latitude=-25.30,
            longitude=-57.50,
            is_station_on=True,
        )
        publish_for_tests(self.public)
        make_private_for_tests(self.private)

        for station, aqi in ((self.public, 40.0), (self.private, 150.0)):
            for hours_ago in (1, 2, 3):
                StationReadingsGold.seed_for_tests(
                    station=station,
                    date_utc=NOW - timedelta(hours=hours_ago),
                    aqi_pm2_5=aqi + hours_ago,
                )
        RegionReadings.seed_for_tests(
            region=self.region, date_utc=NOW - timedelta(hours=1), aqi_region_avg=60.0
        )

        self.run = InferenceRuns.seed_for_tests(
            run_date=NOW - timedelta(hours=1),
            flow_run_id="flow",
            window_hours=24,
            min_points=6,
            model_6h_version="v1",
            model_12h_version="v1",
            started_at=NOW - timedelta(hours=1),
            status=InferenceRuns.Status.SUCCESS,
        )
        for station, value in ((self.public, 10), (self.private, 90)):
            InferenceResults.seed_for_tests(
                inference_run=self.run,
                station=station,
                forecasts_6h=[{"timestamp": "2026-01-01 00:00:00", "value": value}],
                forecasts_12h=[{"timestamp": "2026-01-01 00:00:00", "value": value}],
                aqi_input=[{"timestamp": "2026-01-01 00:00:00", "value": value}],
            )

    def ids(self, response):
        return {station["id"] for station in response.json()}

    def station_routes(self, station):
        return {
            "detail": reverse("stations-detail", args=[station.id]),
            "forecast": reverse("stations-forecast", args=[station.id]),
            "boxplot": reverse("stations-boxplot", args=[station.id]),
            "map": reverse("map") + f"?entity=station&id={station.id}",
            "export": reverse("public-station-export", args=[station.id]),
        }


class PrivateStationsAreHiddenTests(_PublicGuardTestCase):
    def test_station_list_shows_only_public_stations(self):
        response = self.client.get(reverse("stations-list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.ids(response), {self.public.id})

    def test_every_station_route_answers_404_for_a_private_station(self):
        with patch("api.public_exports.fetch_past_measures") as fetch:
            for name, url in self.station_routes(self.private).items():
                with self.subTest(route=name):
                    self.assertEqual(self.client.get(url).status_code, 404)
            # Checked before the provider is ever asked.
            fetch.assert_not_called()

    def test_a_private_station_answers_like_a_missing_one(self):
        missing = self.client.get(reverse("map"), {"entity": "station", "id": 99999})
        private = self.client.get(
            reverse("map"), {"entity": "station", "id": self.private.id}
        )
        self.assertEqual(private.status_code, missing.status_code)
        self.assertEqual(private.json(), missing.json())

    def test_public_station_routes_still_answer(self):
        routes = self.station_routes(self.public)
        del routes["export"]  # not a Respira sensor; covered below
        for name, url in routes.items():
            with self.subTest(route=name):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_nearest_station_skips_a_closer_private_one(self):
        response = self.client.get(
            reverse("nearest-station"), {"lat": -25.30, "lon": -57.50}
        )
        self.assertEqual(response.json()["id"], self.public.id)

    def test_nearest_station_is_404_when_only_private_ones_exist(self):
        make_private_for_tests(self.public)
        response = self.client.get(
            reverse("nearest-station"), {"lat": -25.30, "lon": -57.50}
        )
        self.assertEqual(response.status_code, 404)

    def test_region_forecast_averages_public_stations_only(self):
        response = self.client.get(
            reverse("map"), {"entity": "region", "id": self.region.id}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["forecast_6h"][0]["value"], 10)

    def test_nearest_region_resolves_through_a_public_station(self):
        response = self.client.get(
            reverse("nearest-region"), {"lat": -25.30, "lon": -57.50}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["region_id"], self.region.id)
        self.assertEqual(response.json()["forecast_6h"][0]["value"], 10)

    def test_a_scheduled_publication_stays_hidden_until_its_date(self):
        publish_for_tests(self.private, publish_from=NOW + timedelta(days=1))
        self.assertEqual(
            self.ids(self.client.get(reverse("stations-list"))), {self.public.id}
        )

    def test_a_public_source_publishes_its_stations(self):
        newcomer = Stations.seed_for_tests(
            name="FIUNA: Centro",
            station_code="fiuna_2",
            region=self.region,
            latitude=-25.35,
            longitude=-57.55,
            is_station_on=True,
        )
        catalog_station(newcomer, sources=["fiuna_airbyte"])
        self.assertNotIn(
            newcomer.id, self.ids(self.client.get(reverse("stations-list")))
        )

        set_source_policy_for_tests("fiuna_airbyte", is_public=True)
        self.assertIn(newcomer.id, self.ids(self.client.get(reverse("stations-list"))))

    def test_a_gold_row_outside_the_catalog_is_private(self):
        Stations.seed_for_tests(
            name="Unknown",
            station_code="mystery_1",
            region=self.region,
            latitude=-25.3,
            longitude=-57.5,
            is_station_on=True,
        )
        self.assertEqual(
            self.ids(self.client.get(reverse("stations-list"))), {self.public.id}
        )

    def test_a_gold_row_disagreeing_with_the_registry_is_not_trusted(self):
        # Same id as a published station, another code: not that station.
        self.public.station_code = "someone_else"
        self.public.update_for_tests(update_fields=["station_code"])
        self.assertEqual(self.ids(self.client.get(reverse("stations-list"))), set())

    def test_authentication_does_not_widen_the_public_api(self):
        superuser = User.objects.create_superuser(
            email="root@example.com", password="pw-Str0ng!42"
        )
        self.client.force_authenticate(superuser)
        self.assertEqual(
            self.ids(self.client.get(reverse("stations-list"))), {self.public.id}
        )
        self.assertEqual(
            self.client.get(
                reverse("stations-detail", args=[self.private.id])
            ).status_code,
            404,
        )


class ImmediateEffectTests(_PublicGuardTestCase):
    def test_making_a_station_private_hides_it_on_the_next_request(self):
        detail = reverse("stations-detail", args=[self.public.id])
        self.assertEqual(self.client.get(detail).status_code, 200)

        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, self.public.station_code, False)],
            actor="root@example.com",
            reason="Contract signed: private from now on.",
        )

        # No pipeline run in between: gold still holds every row.
        self.assertTrue(
            StationReadingsGold.objects.filter(station=self.public).exists()
        )
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.ids(self.client.get(reverse("stations-list"))), set())


class PublishFromTests(_PublicGuardTestCase):
    """Data from before ``publish_from`` is never served, even if gold has it."""

    def setUp(self):
        super().setUp()
        self.cutoff = NOW - timedelta(hours=2, minutes=30)
        publish_for_tests(self.public, publish_from=self.cutoff)

    def test_boxplot_starts_at_publish_from(self):
        response = self.client.get(
            reverse("stations-boxplot", args=[self.public.id]), {"period": "7d"}
        )
        # Only the readings 1 and 2 hours ago: AQI 41 and 42, not 43.
        self.assertEqual(response.json()["upperfence"], [42.0])

    def test_latest_aqi_is_from_after_publish_from(self):
        publish_for_tests(self.public, publish_from=NOW - timedelta(minutes=30))
        stations = self.client.get(reverse("stations-list")).json()
        self.assertIsNone(stations[0]["aqi_pm2_5"])
        response = self.client.get(
            reverse("map"), {"entity": "station", "id": self.public.id}
        )
        self.assertEqual(response.status_code, 404)

    def test_forecasts_from_before_publication_are_not_served(self):
        publish_for_tests(self.public, publish_from=NOW - timedelta(minutes=30))
        response = self.client.get(reverse("stations-forecast", args=[self.public.id]))
        self.assertEqual(response.status_code, 404)

    def test_export_range_starts_at_publish_from(self):
        respira = Stations.seed_for_tests(
            name="Respira: Sajonia",
            station_code="respira_192812",
            region=self.region,
            is_station_on=True,
        )
        cutoff = NOW - timedelta(days=2)
        publish_for_tests(respira, publish_from=cutoff)
        captured = {}

        def fake_fetch(location_id, start, end, **kwargs):
            captured.update(location_id=location_id, start=start)
            return FetchResult(rows=[], failed_windows=0)

        with patch("api.public_exports.fetch_past_measures", side_effect=fake_fetch):
            response = self.client.get(
                reverse("public-station-export", args=[respira.id])
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured["location_id"], 192812)
        self.assertEqual(captured["start"], cutoff)


class DeviceFollowerGuardTests(_PublicGuardTestCase):
    def follow(self, station):
        return self.client.post(
            reverse("device-followers"),
            {"station": station.id},
            format="json",
            headers={INSTALLATION_ID_HEADER: INSTALLATION_ID},
        )

    def test_a_private_station_cannot_be_followed(self):
        with patch("api.views.catch_up_follower") as catch_up:
            response = self.follow(self.private)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(DeviceFollower.objects.exists())
        catch_up.assert_not_called()

    def test_a_follow_of_a_station_made_private_reads_as_gone(self):
        installation, _ = DeviceInstallation.register(uuid.UUID(INSTALLATION_ID))
        DeviceFollower.objects.create(
            installation=installation, station_code=self.private.station_code
        )
        response = self.client.get(
            reverse("device-followers"),
            headers={INSTALLATION_ID_HEADER: INSTALLATION_ID},
        )
        self.assertIsNone(response.json()[0]["station"])
        self.assertIsNone(response.json()[0]["station_name"])


class FailClosedTests(_PublicGuardTestCase):
    """A policy that cannot be read never widens access: every route says 503."""

    def public_routes(self):
        return {
            **self.station_routes(self.public),
            "list": reverse("stations-list"),
            "nearest-station": reverse("nearest-station") + "?lat=-25.3&lon=-57.5",
            "nearest-region": reverse("nearest-region") + "?lat=-25.3&lon=-57.5",
            "region-map": reverse("map") + f"?entity=region&id={self.region.id}",
        }

    def test_every_public_route_answers_503(self):
        with (
            patch(
                "api.public_visibility.EffectiveStationPolicy.objects.filter",
                side_effect=OperationalError("connection refused"),
            ),
            patch("api.public_exports.fetch_past_measures") as fetch,
        ):
            for name, url in self.public_routes().items():
                with self.subTest(route=name):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 503)
                    self.assertNotIn("connection refused", response.content.decode())
            follow = self.client.post(
                reverse("device-followers"),
                {"station": self.public.id},
                format="json",
                headers={INSTALLATION_ID_HEADER: INSTALLATION_ID},
            )
            self.assertEqual(follow.status_code, 503)
            fetch.assert_not_called()

    def test_a_missing_policy_view_answers_503(self):
        # The real failure, not a mock: the view is gone (rolled back with the
        # test's transaction).
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER VIEW respira_control.effective_station_policy "
                "RENAME TO effective_station_policy_gone"
            )
        response = self.client.get(reverse("stations-list"))
        self.assertEqual(response.status_code, 503)
        # The savepoint kept the request's transaction usable afterwards.
        self.assertTrue(Stations.objects.exists())

    def test_routes_without_station_data_are_unaffected(self):
        with patch(
            "api.public_visibility.EffectiveStationPolicy.objects.filter",
            side_effect=OperationalError("connection refused"),
        ):
            self.assertEqual(self.client.get(reverse("health")).status_code, 200)
            self.assertEqual(self.client.get(reverse("regions-list")).status_code, 200)


# Every named route under /api/, by what protects it. A new route has to be
# added to one of these on purpose; the test below fails until it is.
GUARDED_PUBLIC_ROUTES = {
    "stations-list",
    "stations-detail",
    "stations-forecast",
    "stations-boxplot",
    "map",
    "nearest-station",
    "nearest-region",
    "public-station-export",
    "device-followers",
}
PUBLIC_ROUTES_WITHOUT_STATION_DATA = {
    "api-root",
    "health",
    "faq",
    "schema",
    "swagger-ui",
    "regions-list",
    "regions-detail",
    "device-installation",
    "auth-activate",
    # The mobile token login: answers only after authenticating, and then with
    # the caller's own institution, the same body as institution-me.
    "auth-token",
}
# Institutional and staff routes: authenticated, scoped to the caller's own
# contracts or to staff, and out of scope of the public guard (WEB 06 covers
# private access).
AUTHENTICATED_ROUTE_PREFIXES = (
    "institution",
    "action-logs",
    "alert-rules",
    "admin-users",
)


def _route_names(resolver):
    names = set()
    for pattern in resolver.url_patterns:
        if isinstance(pattern, URLResolver):
            names |= _route_names(pattern)
        elif isinstance(pattern, URLPattern) and pattern.name:
            names.add(pattern.name)
    return names


class EveryPublicRouteIsClassifiedTests(TestCase):
    def test_no_route_reaches_gold_without_being_classified(self):
        names = _route_names(get_resolver("api.urls"))
        unclassified = {
            name
            for name in names
            if name not in GUARDED_PUBLIC_ROUTES
            and name not in PUBLIC_ROUTES_WITHOUT_STATION_DATA
            and not name.startswith(AUTHENTICATED_ROUTE_PREFIXES)
        }
        self.assertEqual(unclassified, set())
