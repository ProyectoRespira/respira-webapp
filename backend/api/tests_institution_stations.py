"""``GET /api/institution/stations/``: the institution's sensors for the app (#316).

What is locked in:

* The list is the stations of the caller's *valid* contracts (WEB 06 rules),
  once each, by name, for any institution user, by session or by the mobile
  app's token. Another institution's stations never appear; a shared station
  appears for both institutions.
* Private stations are listed even though gold does not carry them, and
  ``latest`` comes from respira_private, never from gold's readings.
* ``latest`` is always an object, with nulls when respira_private has nothing.
* Without the private connection the endpoint is a 503 that says nothing more.
* The environment endpoint accepts the token as well.
"""

from datetime import UTC, date, datetime, timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connections
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from private_data.models import PrivateStationReading
from private_data.routers import PRIVATE_DATA_DB
from private_data.testing import PrivateDataTestCase

from .control import StationCatalog, StationIdRegistry
from .control_fixtures import publish_for_tests
from .models import (
    Institution,
    InstitutionContract,
    InstitutionRole,
    InstitutionUser,
    StationReadingsGold,
    Stations,
)
from .public_visibility import PublicationControlUnavailable
from .station_directory import station_ref

User = get_user_model()

# 12:30 in Asunción on 2026-12-21; the current hour starts at 15:00 UTC.
NOW = datetime(2026, 12, 21, 15, 30, tzinfo=UTC)
CURRENT_HOUR = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
TODAY = date(2026, 12, 21)

PRIVATE_CODE = "respira_191355"
PRIVATE_ID = 9001

UNAVAILABLE = "Private institutional data is temporarily unavailable."
NULL_LATEST = {
    "date_localtime": None,
    "aqi": None,
    "aqi_level": None,
    "pm2_5": None,
    "pm10": None,
}

Status = InstitutionContract.ContractStatus


class InstitutionStationsTestCase(PrivateDataTestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse("institution-stations")

        clock = mock.patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

        # A public FIUNA station: in gold, published, in respira_private.
        self.public = Stations.seed_for_tests(
            id=101, name="FIUNA San Lorenzo", station_code="fiuna_14"
        )
        publish_for_tests(self.public)
        # A private AirGradient station: gold never lists it; the control
        # schema and respira_private do, with the registry's id.
        StationIdRegistry.seed_for_tests(
            station_code=PRIVATE_CODE, station_id=PRIVATE_ID, first_seen_at=NOW
        )
        StationCatalog.seed_for_tests(
            station_code=PRIVATE_CODE,
            station_id=PRIVATE_ID,
            name="Colegio X",
            source_codes=["respira_airbyte"],
            is_active=True,
            refreshed_at=NOW,
        )
        self.private = station_ref(PRIVATE_CODE)
        self.seed_private_station(self.public)
        self.seed_private_station(self.private, name="Colegio X")

        self.seed_private_reading(
            PRIVATE_ID,
            CURRENT_HOUR - timedelta(hours=5),
            pm2_5=14.2,
            pm10=20.1,
            aqi_pm2_5=56.5,
            aqi_level=2,
        )
        self.seed_private_reading(
            self.public.id,
            CURRENT_HOUR - timedelta(hours=1),
            pm2_5=8.0,
            pm10=12.0,
            aqi_pm2_5=33.0,
            aqi_level=1,
        )

        self.org, self.user = self.institution("Colegio X", "admin@colegio.example")
        self.member = self.add_user(
            self.org, "member@colegio.example", InstitutionRole.MEMBER
        )
        self.other_org, self.other_user = self.institution(
            "Industria Ajena", "admin@ajena.example"
        )
        for station in (self.public, self.private):
            self.contract(self.org, station)

    def institution(self, name, email):
        institution = Institution.objects.create(legal_name=name)
        return institution, self.add_user(institution, email)

    def add_user(self, institution, email, role=InstitutionRole.ADMIN):
        user = User.objects.create_user(
            username=email, email=email, password="S3ed!Pass99"
        )
        InstitutionUser.objects.create(user=user, institution=institution, role=role)
        return user

    def contract(self, institution, station, **fields):
        values = {
            "contract_status": Status.ACTIVE,
            "start_date": date(2026, 1, 1),
            **fields,
        }
        return InstitutionContract.objects.create(
            institution=institution, station=station, **values
        )

    def get(self, user=None):
        self.client.force_authenticate(user or self.user)
        return self.client.get(self.url)

    def stations(self, user=None):
        response = self.get(user)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["stations"]

    def codes(self, user=None):
        return [station["code"] for station in self.stations(user)]


class InstitutionStationsShapeTests(InstitutionStationsTestCase):
    def test_the_path_is_under_institution(self):
        # Private-response handling classifies routes by this prefix.
        self.assertEqual(self.url, "/api/institution/stations/")

    def test_lists_the_institutions_stations_by_name_with_their_latest_hour(self):
        self.assertEqual(
            self.get().json(),
            {
                "stations": [
                    {
                        "id": PRIVATE_ID,
                        "code": PRIVATE_CODE,
                        "name": "Colegio X",
                        "is_private": True,
                        "has_environment_metrics": True,
                        "latest": {
                            "date_localtime": "2026-12-21T07:00:00-03:00",
                            "aqi": 57,
                            "aqi_level": 2,
                            "pm2_5": 14.2,
                            "pm10": 20.1,
                        },
                    },
                    {
                        "id": 101,
                        "code": "fiuna_14",
                        "name": "FIUNA San Lorenzo",
                        "is_private": False,
                        "has_environment_metrics": False,
                        "latest": {
                            "date_localtime": "2026-12-21T11:00:00-03:00",
                            "aqi": 33,
                            "aqi_level": 1,
                            "pm2_5": 8.0,
                            "pm10": 12.0,
                        },
                    },
                ]
            },
        )

    def test_the_ids_are_the_ones_the_other_endpoints_take(self):
        for station in self.stations():
            with self.subTest(station=station["code"]):
                response = self.client.get(
                    reverse("institution-readings"),
                    {"station": station["id"], "period": "24h"},
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()["station"], station["id"])

    def test_latest_is_the_newest_row_however_old(self):
        self.seed_private_reading(
            PRIVATE_ID, CURRENT_HOUR - timedelta(days=40), pm2_5=99.0
        )
        self.seed_private_reading(
            PRIVATE_ID, CURRENT_HOUR - timedelta(hours=2), pm2_5=3.0, aqi_pm2_5=12.5
        )

        latest = self.stations()[0]["latest"]

        self.assertEqual(latest["date_localtime"], "2026-12-21T10:00:00-03:00")
        self.assertEqual(latest["pm2_5"], 3.0)
        # Rounded half up, like every AQI the panel shows.
        self.assertEqual(latest["aqi"], 13)
        self.assertIsNone(latest["aqi_level"])
        self.assertIsNone(latest["pm10"])

    def test_latest_is_all_nulls_without_private_readings(self):
        for row in PrivateStationReading.objects.filter(station_id=PRIVATE_ID):
            row.delete_for_tests()

        private, public = self.stations()

        self.assertEqual(private["latest"], NULL_LATEST)
        self.assertEqual(public["latest"]["pm2_5"], 8.0)

    def test_a_station_respira_private_does_not_list_is_still_listed(self):
        lonely = Stations.seed_for_tests(
            id=303, name="Sin datos", station_code="respira_303"
        )
        self.contract(self.org, lonely)

        station = next(s for s in self.stations() if s["code"] == "respira_303")

        self.assertEqual(station["id"], 303)
        self.assertEqual(station["latest"], NULL_LATEST)
        self.assertTrue(station["has_environment_metrics"])

    def test_an_id_mismatch_leaves_latest_null_and_is_logged(self):
        # respira_private keys the station by another id than the registry:
        # reading by either could show someone else's data.
        drifted = Stations.seed_for_tests(
            id=404, name="Desfasada", station_code="respira_404"
        )
        self.contract(self.org, drifted)
        self.seed_private_station(drifted, id=405)
        self.seed_private_reading(405, CURRENT_HOUR, pm2_5=1.0)

        with self.assertLogs("private_data.service", "ERROR"):
            stations = self.stations()

        drift = next(s for s in stations if s["code"] == "respira_404")
        self.assertEqual(drift["latest"], NULL_LATEST)
        # The other stations are still read.
        self.assertEqual(stations[0]["latest"]["pm2_5"], 14.2)

    def test_latest_never_comes_from_gold_readings(self):
        StationReadingsGold.seed_for_tests(
            station=self.public, date_utc=CURRENT_HOUR, pm2_5=500.0, aqi_pm2_5=500
        )

        with CaptureQueriesContext(connections["default"]) as default:
            stations = self.stations()

        self.assertEqual(stations[1]["latest"]["pm2_5"], 8.0)
        gold_readings = StationReadingsGold._meta.db_table
        self.assertFalse(any(gold_readings in q["sql"] for q in default))

    def test_an_institution_without_a_valid_contract_gets_an_empty_list(self):
        self.assertEqual(self.stations(self.other_user), [])


class InstitutionStationsVisibilityTests(InstitutionStationsTestCase):
    def test_a_station_published_from_a_later_date_is_private(self):
        publish_for_tests(self.public, publish_from=NOW + timedelta(days=1))

        self.assertTrue(self.stations()[1]["is_private"])

    def test_every_station_is_private_when_the_policy_cannot_be_read(self):
        with mock.patch(
            "api.views.public_stations_for",
            side_effect=PublicationControlUnavailable(),
        ):
            stations = self.stations()

        self.assertEqual([s["is_private"] for s in stations], [True, True])
        # The list itself is still served.
        self.assertEqual(stations[1]["latest"]["pm2_5"], 8.0)


class InstitutionStationsAccessTests(InstitutionStationsTestCase):
    def test_a_member_reads_it(self):
        self.assertEqual(self.codes(self.member), [PRIVATE_CODE, "fiuna_14"])

    def test_by_token_for_admin_and_member(self):
        for user in (self.user, self.member):
            with self.subTest(user=user.email):
                token = Token.objects.create(user=user)
                response = APIClient().get(
                    self.url, HTTP_AUTHORIZATION=f"Token {token.key}"
                )
                self.assertEqual(response.status_code, 200, response.content)
                codes = [s["code"] for s in response.json()["stations"]]
                self.assertEqual(codes, [PRIVATE_CODE, "fiuna_14"])

    def test_by_session_login(self):
        client = APIClient()
        login = client.post(
            reverse("institution-login"),
            {"email": "member@colegio.example", "password": "S3ed!Pass99"},
            format="json",
        )
        self.assertEqual(login.status_code, 200, login.content)

        response = client.get(self.url)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()["stations"]), 2)

    def test_anonymous_is_403_without_a_token_challenge(self):
        response = APIClient().get(self.url)

        self.assertEqual(response.status_code, 403)
        self.assertNotIn("WWW-Authenticate", response)

    def test_a_bad_token_is_401_with_the_token_challenge(self):
        response = APIClient().get(self.url, HTTP_AUTHORIZATION="Token " + "f" * 40)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Token")

    def test_an_expired_token_is_401(self):
        token = Token.objects.create(user=self.user)
        Token.objects.filter(pk=token.pk).update(
            created=NOW - timedelta(days=settings.MOBILE_TOKEN_TTL_DAYS, minutes=1)
        )

        response = APIClient().get(self.url, HTTP_AUTHORIZATION=f"Token {token.key}")

        self.assertEqual(response.status_code, 401)

    def test_a_user_without_an_institution_is_403(self):
        outsider = User.objects.create_user(
            username="nadie@example.com",
            email="nadie@example.com",
            password="S3ed!Pass99",
        )
        self.assertEqual(self.get(outsider).status_code, 403)

        token = Token.objects.create(user=outsider)
        response = APIClient().get(self.url, HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(response.status_code, 403)


class InstitutionStationsContractTests(InstitutionStationsTestCase):
    def test_another_institutions_stations_are_never_listed(self):
        foreign = Stations.seed_for_tests(
            id=202, name="Ajena", station_code="respira_202"
        )
        self.contract(self.other_org, foreign)

        self.assertEqual(self.codes(), [PRIVATE_CODE, "fiuna_14"])
        self.assertEqual(self.codes(self.other_user), ["respira_202"])

    def test_a_shared_contract_lists_the_station_for_both(self):
        self.contract(self.other_org, self.private)

        own = self.stations()[0]
        shared = self.stations(self.other_user)

        self.assertEqual(shared, [own])

    def test_contracts_that_are_not_valid_today_are_left_out(self):
        cases = {
            "draft": {"contract_status": Status.DRAFT},
            "cancelled": {"contract_status": Status.CANCELLED},
            "expired": {"contract_status": Status.EXPIRED},
            "ended": {"end_date": TODAY - timedelta(days=1)},
            "not started": {"start_date": TODAY + timedelta(days=1)},
        }
        for label, fields in cases.items():
            with self.subTest(label):
                contract = self.contract(self.other_org, self.private, **fields)
                self.assertEqual(self.stations(self.other_user), [])
                contract.delete()

    def test_the_last_and_first_day_of_a_contract_count(self):
        self.contract(self.other_org, self.private, end_date=TODAY)
        self.contract(self.other_org, self.public, start_date=TODAY)

        self.assertEqual(self.codes(self.other_user), [PRIVATE_CODE, "fiuna_14"])


class InstitutionStationsPrivateDataTests(InstitutionStationsTestCase):
    def test_without_the_private_alias_in_production_it_is_a_503(self):
        # What settings build in production without BACKEND_PRIVATE_POSTGRES_*:
        # no `private_data` alias at all.
        databases = {
            alias: config
            for alias, config in settings.DATABASES.items()
            if alias != PRIVATE_DATA_DB
        }
        self.client.force_authenticate(self.user)
        with (
            override_settings(DEBUG=False),
            mock.patch.dict(settings.DATABASES, databases, clear=True),
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": UNAVAILABLE})

    def test_an_unreadable_table_is_a_503_without_details(self):
        with mock.patch.object(
            PrivateStationReading._meta, "db_table", "missing_table"
        ):
            with self.assertLogs("private_data.service", "WARNING"):
                response = self.get()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": UNAVAILABLE})
        # The failure was contained: the next request reads normally.
        self.assertEqual(self.get().status_code, 200)

    def test_an_institution_without_stations_does_not_need_private_data(self):
        with mock.patch("private_data.service.is_configured", return_value=False):
            response = self.get(self.other_user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"stations": []})


class InstitutionEnvironmentTokenTests(InstitutionStationsTestCase):
    def test_the_environment_endpoint_accepts_the_token(self):
        self.seed_environment(PRIVATE_ID, CURRENT_HOUR, co2=640.0)
        token = Token.objects.create(user=self.member)

        response = APIClient().get(
            reverse("institution-environment"),
            {"station": PRIVATE_ID},
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["latest"]["co2"], 640.0)

    def test_the_environment_endpoint_answers_a_bad_token_with_401(self):
        response = APIClient().get(
            reverse("institution-environment"),
            HTTP_AUTHORIZATION="Token " + "f" * 40,
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Token")

    def test_the_environment_endpoint_keeps_the_403_for_anonymous_web_callers(self):
        response = APIClient().get(reverse("institution-environment"))

        self.assertEqual(response.status_code, 403)
        self.assertNotIn("WWW-Authenticate", response)
