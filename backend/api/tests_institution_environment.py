"""Tests for GET /api/institution/environment/ (#330, #352).

The environmental counterpart of the PM series (tests_institution_readings):
the same station resolution and isolation, the same clock-laid hourly series
with gaps as ``null``, plus the newest reading. The data comes from
respira_private through the ``private_data`` connection, so the tests also pin
that the read goes there and nowhere else, and that a missing or unreadable
connection is a 503 rather than a crash.
"""

from datetime import UTC, date, datetime, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connections
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from private_data.models import PrivateStation, StationEnvironmentReadings
from private_data.routers import PRIVATE_DATA_DB
from private_data.testing import PrivateDataTestCase

from .models import (
    Institution,
    InstitutionContract,
    InstitutionRole,
    InstitutionUser,
    Regions,
    Stations,
)

User = get_user_model()

# 12:30 in Asunción; the current hour starts at 15:00 UTC.
NOW = datetime(2026, 11, 18, 15, 30, tzinfo=UTC)
CURRENT_HOUR = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)
HOURS = 5 * 24
METRICS = {"co2", "voc_index", "nox_index", "temperature_c", "humidity"}
EMPTY = dict.fromkeys(METRICS)


class InstitutionEnvironmentTests(PrivateDataTestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse("institution-environment")

        clock = mock.patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")
        self.institution = Institution.objects.create(legal_name="Industria Ejemplo")
        # Created B-first so "first by name" (A) differs from "first created".
        self.station_b = Stations.seed_for_tests(name="Respira: B", region=region)
        self.station_a = Stations.seed_for_tests(name="Respira: A", region=region)
        for station in (self.station_a, self.station_b):
            InstitutionContract.objects.create(
                institution=self.institution,
                station=station,
                contract_status=InstitutionContract.ContractStatus.ACTIVE,
                start_date=date(2026, 1, 1),
            )
        self.user = User.objects.create_user(
            username="admin@industria.example",
            email="admin@industria.example",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.user, institution=self.institution)

        self.other_institution = Institution.objects.create(legal_name="Colegio Ajeno")
        self.foreign_station = Stations.seed_for_tests(
            name="Respira: Ajena", region=region
        )
        InstitutionContract.objects.create(
            institution=self.other_institution,
            station=self.foreign_station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        for station in (self.station_a, self.station_b, self.foreign_station):
            self.seed_private_station(station)
        self.seed_environment(self.foreign_station.id, CURRENT_HOUR, co2=987.0)

    def get(self, **params):
        self.client.force_authenticate(self.user)
        return self.client.get(self.url, params)

    def seed(self, station, when, **metrics):
        return self.seed_environment(station.id, when, **metrics)

    # --- Shape -------------------------------------------------------------

    def test_shape_with_data(self):
        self.seed(
            self.station_a,
            CURRENT_HOUR - timedelta(hours=1),
            co2=612.5,
            voc_index=104.0,
            nox_index=1.0,
            temperature_c=27.25,
            humidity=61.0,
        )

        response = self.get()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"station", "has_data", "latest", "readings"})
        self.assertEqual(body["station"], self.station_a.id)
        self.assertIs(body["has_data"], True)
        self.assertEqual(
            body["latest"],
            {
                "ts": "2026-11-18T11:00:00-03:00",
                "co2": 612.5,
                "voc_index": 104.0,
                "nox_index": 1.0,
                "temperature_c": 27.25,
                "humidity": 61.0,
            },
        )
        self.assertEqual(len(body["readings"]), HOURS)
        self.assertEqual(set(body["readings"][0]), {"ts"} | METRICS)

    def test_series_spans_five_days_oldest_first_ending_at_the_current_hour(self):
        readings = self.get().json()["readings"]

        self.assertEqual(readings[-1]["ts"], "2026-11-18T12:00:00-03:00")
        self.assertEqual(readings[0]["ts"], "2026-11-13T13:00:00-03:00")
        stamps = [datetime.fromisoformat(point["ts"]) for point in readings]
        for earlier, later in zip(stamps, stamps[1:]):
            self.assertEqual(later - earlier, timedelta(hours=1))
        for point in readings:
            self.assertTrue(point["ts"].endswith("-03:00"), point["ts"])

    # --- Period ------------------------------------------------------------

    def test_period_sets_the_window(self):
        for period, hours in (("24h", 24), ("7d", 7 * 24), ("30d", 30 * 24)):
            with self.subTest(period=period):
                readings = self.get(period=period).json()["readings"]

                self.assertEqual(len(readings), hours)
                self.assertEqual(readings[-1]["ts"], "2026-11-18T12:00:00-03:00")

    def test_a_longer_period_reaches_rows_the_default_leaves_out(self):
        self.seed(self.station_a, CURRENT_HOUR - timedelta(days=6), co2=810.0)

        default = self.get().json()["readings"]
        week = self.get(period="7d").json()["readings"]

        self.assertFalse(any(p["co2"] == 810.0 for p in default))
        self.assertEqual([p["co2"] for p in week if p["co2"] is not None], [810.0])

    def test_without_period_the_series_stays_five_days(self):
        # What the mobile app reads: leaving `period` out must not change.
        for params in ({}, {"period": ""}):
            with self.subTest(params=params):
                self.client.force_authenticate(self.user)
                body = self.client.get(self.url, params).json()

                self.assertEqual(len(body["readings"]), HOURS)
                self.assertEqual(
                    set(body), {"station", "has_data", "latest", "readings"}
                )

    def test_an_unknown_period_is_a_400(self):
        for period in ("1y", "5d", "week"):
            with self.subTest(period=period):
                response = self.get(period=period)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json(), {"period": "Expected one of: 24h, 7d, 30d."}
                )

    # --- Latest ------------------------------------------------------------

    def test_latest_is_the_newest_row_even_outside_the_window(self):
        old = CURRENT_HOUR - timedelta(days=9)
        self.seed(self.station_a, old - timedelta(hours=1), co2=500.0)
        self.seed(self.station_a, old, co2=550.0, humidity=None)

        body = self.get().json()

        self.assertIs(body["has_data"], True)
        self.assertEqual(body["latest"]["co2"], 550.0)
        self.assertIsNone(body["latest"]["humidity"])
        self.assertEqual(body["latest"]["ts"], "2026-11-09T12:00:00-03:00")
        # Nothing in the last five days.
        self.assertTrue(all(p == {"ts": p["ts"], **EMPTY} for p in body["readings"]))

    # --- Gaps --------------------------------------------------------------

    def test_hours_without_a_row_are_null(self):
        self.seed(self.station_a, CURRENT_HOUR - timedelta(hours=1), co2=600.0)
        self.seed(self.station_a, CURRENT_HOUR - timedelta(hours=3), co2=700.0)

        readings = self.get().json()["readings"]

        self.assertEqual(readings[-1], {"ts": "2026-11-18T12:00:00-03:00", **EMPTY})
        self.assertEqual(readings[-2]["co2"], 600.0)
        self.assertEqual(readings[-3], {"ts": "2026-11-18T10:00:00-03:00", **EMPTY})
        self.assertEqual(readings[-4]["co2"], 700.0)
        self.assertEqual(sum(1 for p in readings if p["co2"] is not None), 2)

    def test_one_missing_metric_is_null_on_its_own(self):
        self.seed(self.station_a, CURRENT_HOUR, temperature_c=30.5, humidity=55.0)

        point = self.get().json()["readings"][-1]

        self.assertEqual(point["temperature_c"], 30.5)
        self.assertEqual(point["humidity"], 55.0)
        self.assertIsNone(point["co2"])
        self.assertIsNone(point["voc_index"])
        self.assertIsNone(point["nox_index"])

    def test_rows_outside_the_window_are_left_out_of_the_series(self):
        self.seed(self.station_a, CURRENT_HOUR - timedelta(hours=HOURS), co2=1.0)
        self.seed(self.station_a, CURRENT_HOUR - timedelta(hours=HOURS - 1), co2=3.0)

        readings = self.get().json()["readings"]

        self.assertEqual([p["co2"] for p in readings if p["co2"] is not None], [3.0])
        self.assertEqual(readings[0]["co2"], 3.0)

    # --- No data -----------------------------------------------------------

    def test_a_station_without_rows_has_no_data(self):
        # A FIUNA or MADES station: respira_private has no rows for it.
        body = self.get(station=self.station_b.id).json()

        self.assertEqual(body["station"], self.station_b.id)
        self.assertIs(body["has_data"], False)
        self.assertIsNone(body["latest"])
        self.assertEqual(len(body["readings"]), HOURS)
        self.assertTrue(all(p == {"ts": p["ts"], **EMPTY} for p in body["readings"]))

    # --- Station resolution and isolation --------------------------------

    def test_station_selects_one_of_the_own_sensors(self):
        self.seed(self.station_a, CURRENT_HOUR, co2=1.0)
        self.seed(self.station_b, CURRENT_HOUR, co2=2.0)

        body = self.get(station=self.station_b.id).json()

        self.assertEqual(body["station"], self.station_b.id)
        self.assertEqual(body["latest"]["co2"], 2.0)

    def test_another_institutions_station_is_a_404(self):
        response = self.get(station=self.foreign_station.id)

        self.assertEqual(response.status_code, 404)
        self.assertNotIn("987", response.content.decode())

    def test_a_foreign_station_is_a_404_even_without_private_data(self):
        # Isolation is decided before the private connection is consulted, so
        # a 503 never confirms that someone else's sensor exists.
        with mock.patch("private_data.service.is_configured", return_value=False):
            response = self.get(station=self.foreign_station.id)

        self.assertEqual(response.status_code, 404)

    def test_an_unknown_or_malformed_station_is_a_404(self):
        for station in ("999999", "abc", "1.5"):
            with self.subTest(station=station):
                self.assertEqual(self.get(station=station).status_code, 404)

    def test_an_institution_without_a_sensor_gets_a_404(self):
        lonely = Institution.objects.create(legal_name="Sin Sensor")
        contact = User.objects.create_user(
            username="sin@sensor.example",
            email="sin@sensor.example",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=contact, institution=lonely)
        self.client.force_authenticate(contact)

        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_unauthenticated_is_rejected(self):
        self.assertIn(self.client.get(self.url).status_code, (401, 403))

    def test_a_user_without_an_institution_is_forbidden(self):
        outsider = User.objects.create_user(
            username="nobody@example.com",
            email="nobody@example.com",
            password="S3ed!Pass99",
        )
        self.client.force_authenticate(outsider)

        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_a_member_can_read_it(self):
        member = User.objects.create_user(
            username="member@industria.example",
            email="member@industria.example",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(
            user=member, institution=self.institution, role=InstitutionRole.MEMBER
        )
        self.seed(self.station_a, CURRENT_HOUR, co2=640.0)
        self.client.force_authenticate(member)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["latest"]["co2"], 640.0)

    # --- The private connection ------------------------------------------

    def test_the_readings_are_read_through_private_data_only(self):
        self.seed(self.station_a, CURRENT_HOUR, co2=640.0)
        table = StationEnvironmentReadings._meta.db_table
        self.client.force_authenticate(self.user)

        with (
            CaptureQueriesContext(connections[PRIVATE_DATA_DB]) as private,
            CaptureQueriesContext(connections["default"]) as default,
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(table in query["sql"] for query in private))
        self.assertFalse(any(table in query["sql"] for query in default))
        # And on the private side nothing but the station lookup and that
        # table: which station may be read was decided on default.
        stations = f'"{PrivateStation._meta.db_table}"'
        for query in private:
            if query["sql"].lower().startswith(("savepoint", "release", "rollback")):
                continue
            self.assertTrue(
                table in query["sql"] or stations in query["sql"], query["sql"]
            )

    def test_not_configured_is_a_503(self):
        with mock.patch("private_data.service.is_configured", return_value=False):
            response = self.get()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["detail"],
            "Private institutional data is temporarily unavailable.",
        )

    def test_an_unreadable_table_is_a_503(self):
        # What a missing grant or a table respira-data has not built yet looks
        # like from here: the query fails on the private connection.
        with mock.patch.object(
            StationEnvironmentReadings._meta, "db_table", "missing_table"
        ):
            with self.assertLogs("private_data.service", "WARNING"):
                response = self.get()

        self.assertEqual(response.status_code, 503)
        # The failure was contained: the next request reads normally.
        self.assertEqual(self.get().status_code, 200)
