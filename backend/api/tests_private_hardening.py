"""WEB 08 (#355): private responses, sessions, logs and error answers.

* Every private endpoint answers ``Cache-Control: private, no-store`` and
  ``Vary: Cookie, Authorization`` to every caller and on every status, and the
  public ones keep their caching. Every route under ``/api/`` has to be
  classified below, so a new endpoint cannot be added without deciding.
* A foreign station or institution answers exactly like a missing one.
* A session never outlives its login, logout or the user's institution.
* Private flows leave no email, station code, coordinate, reading or
  credential in the logs.
"""

import logging
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from smtplib import SMTPRecipientsRefused
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import override_settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve, reverse
from rest_framework.test import APIClient, APITestCase

from backend.private_responses import (
    PRIVATE_CACHE_CONTROL,
    _view_is_private,
    path_is_private,
)
from private_data.testing import PrivateDataTestCase

from .airgradient import FetchResult
from .models import (
    Institution,
    InstitutionAlert,
    InstitutionContract,
    InstitutionRole,
    InstitutionUser,
    Regions,
    StationReadingsGold,
    Stations,
)

User = get_user_model()

# Every named route under /api/, split by whether its responses are private.
# `test_every_api_route_is_classified` fails for a route missing from both:
# adding an endpoint means choosing a side. Private routes carry the method
# the header test calls them with.
PRIVATE_ROUTES = {
    "institution-list": "get",
    "institution-detail": "get",
    "institution-me": "get",
    "institution-dashboard": "get",
    "institution-readings": "get",
    "institution-environment": "get",
    "institution-stations": "get",
    "institution-team": "get",
    "institution-alerts": "get",
    "institution-notifications": "get",
    "institution-login": "post",
    "institution-logout": "post",
    "institution-password-reset": "post",
    "institution-password-reset-confirm": "post",
    "institution-report-months": "get",
    "institution-monthly-report": "get",
    "institution-raw-export": "get",
    "action-logs-list": "get",
    "alert-rules-list": "get",
    "alert-rules-detail": "get",
    "alert-rules-pause": "post",
    "alert-rules-resume": "post",
    "auth-activate": "post",
    "auth-token": "post",
    "admin-users-list": "get",
    "admin-users-detail": "get",
    "device-followers": "get",
    "device-installation": "get",
}
PUBLIC_ROUTES = {
    "api-root",
    "regions-list",
    "regions-detail",
    "stations-list",
    "stations-detail",
    "stations-boxplot",
    "stations-forecast",
    "nearest-region",
    "nearest-station",
    "public-station-export",
    "faq",
    "map",
    "health",
    "schema",
    "swagger-ui",
}
# Placeholder arguments for routes that take one. `institution-detail` is
# filled in per test with the caller's own institution.
ROUTE_KWARGS = {
    "regions-detail": {"pk": 1},
    "stations-detail": {"pk": 1},
    "stations-boxplot": {"pk": 1},
    "stations-forecast": {"pk": 1},
    "admin-users-detail": {"pk": 1},
    "alert-rules-detail": {"pk": 1},
    "alert-rules-pause": {"pk": 1},
    "alert-rules-resume": {"pk": 1},
    "public-station-export": {"station_id": 1},
}

TOKEN = "ag-SECRET-token-0042"
LATITUDE = -25.281234
LONGITUDE = -57.571234
PM25 = 31.4159
CO2 = 987.654
NOW = datetime(2026, 11, 18, 15, 30, tzinfo=UTC)


def api_routes() -> set[tuple[str, bool]]:
    """``(name, has_format_suffix)`` for every named route under /api/."""
    found: set[tuple[str, bool]] = set()

    def walk(patterns, prefix):
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                walk(pattern.url_patterns, prefix + str(pattern.pattern))
            elif isinstance(pattern, URLPattern) and pattern.name:
                full = prefix + str(pattern.pattern)
                if full.startswith("api/"):
                    suffixed = "format" in pattern.pattern.regex.groupindex
                    found.add((pattern.name, suffixed))

    walk(get_resolver().url_patterns, "")
    return found


def vary_of(response) -> set[str]:
    return {
        value.strip().lower()
        for value in response.get("Vary", "").split(",")
        if value.strip()
    }


class PrivateFixtureMixin:
    """Two institutions with a sensor each; the first is the caller's."""

    def make_fixtures(self):
        cache.clear()
        self.addCleanup(cache.clear)

        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")
        self.station = Stations.seed_for_tests(
            name="Respira: Planta Norte",
            station_code="respira_191355",
            region=region,
            latitude=LATITUDE,
            longitude=LONGITUDE,
            is_station_on=True,
        )
        self.foreign_station = Stations.seed_for_tests(
            name="Respira: Ajena",
            station_code="respira_192812",
            region=region,
            is_station_on=True,
        )
        if isinstance(self, PrivateDataTestCase):
            # The panel reads (readings, environment) look the station up in
            # respira_private since WEB 06, under the same id and code.
            for station in (self.station, self.foreign_station):
                self.seed_private_station(station)
        self.institution = Institution.objects.create(legal_name="Industria Norte")
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        self.user = User.objects.create_user(
            email="admin@industria-norte.test", password="S3ed!Pass99"
        )
        InstitutionUser.objects.create(
            user=self.user, institution=self.institution, role=InstitutionRole.ADMIN
        )

        self.other_institution = Institution.objects.create(legal_name="Colegio Sur")
        InstitutionContract.objects.create(
            institution=self.other_institution,
            station=self.foreign_station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        self.other_user = User.objects.create_user(
            email="admin@colegio-sur.test", password="S3ed!Pass99"
        )
        InstitutionUser.objects.create(
            user=self.other_user,
            institution=self.other_institution,
            role=InstitutionRole.ADMIN,
        )
        self.foreign_alert = InstitutionAlert.objects.create(
            institution=self.other_institution,
            station=self.foreign_station,
            aqi_value=155.0,
            alert_threshold=100,
        )

    def url(self, name, *, suffixed=False, **query):
        kwargs = dict(ROUTE_KWARGS.get(name, {}))
        if name == "institution-detail":
            kwargs["pk"] = self.institution.pk
        if suffixed:
            kwargs["format"] = "json"
        url = reverse(name, kwargs=kwargs)
        if query:
            url += "?" + "&".join(f"{key}={value}" for key, value in query.items())
        return url

    def assertPrivate(self, response, label=""):
        self.assertEqual(
            response.get("Cache-Control"), PRIVATE_CACHE_CONTROL, f"{label}"
        )
        self.assertLessEqual({"cookie", "authorization"}, vary_of(response), label)


def raw_export_upstream():
    """Stand-ins for AirGradient, so the raw export answers 200 offline."""
    return [
        mock.patch("api.exports.fetch_past_measures", return_value=FetchResult()),
        mock.patch("api.exports.location_type", return_value="outdoor"),
    ]


class PrivateResponseHeaderTests(PrivateFixtureMixin, PrivateDataTestCase):
    def setUp(self):
        self.client = APIClient()
        self.make_fixtures()
        for patcher in raw_export_upstream():
            patcher.start()
            self.addCleanup(patcher.stop)

    # --- Classification ---------------------------------------------------

    def test_every_api_route_is_classified(self):
        names = {name for name, _ in api_routes()}

        self.assertFalse(set(PRIVATE_ROUTES) & PUBLIC_ROUTES)
        self.assertEqual(names - set(PRIVATE_ROUTES) - PUBLIC_ROUTES, set())
        self.assertEqual((set(PRIVATE_ROUTES) | PUBLIC_ROUTES) - names, set())

    def test_middleware_treats_each_route_as_classified(self):
        """Format-suffixed variants included (`/api/institution.json`)."""
        for name, suffixed in sorted(api_routes()):
            url = self.url(name, suffixed=suffixed)
            with self.subTest(url=url):
                is_private = path_is_private(url) or _view_is_private(resolve(url).func)
                self.assertEqual(is_private, name in PRIVATE_ROUTES)

    # --- Headers ----------------------------------------------------------

    def test_every_private_route_answers_privately_to_every_caller(self):
        """Whatever the status: 200, 400, 403, 404, 405 alike."""
        callers = {"anonymous": None, "own": self.user, "foreign": self.other_user}
        statuses = set()
        for name, suffixed in sorted(api_routes()):
            if name not in PRIVATE_ROUTES:
                continue
            method = PRIVATE_ROUTES[name]
            url = self.url(name, suffixed=suffixed)
            for label, user in callers.items():
                client = APIClient()
                if user is not None:
                    client.force_login(user)
                with self.subTest(url=url, caller=label):
                    if method == "post":
                        response = client.post(url, {}, format="json")
                    else:
                        response = client.get(url)
                    statuses.add(response.status_code)
                    self.assertPrivate(response, f"{url} as {label}")

        # The sweep really covered successes and failures.
        self.assertLessEqual({200, 400, 403, 404}, statuses)

    def test_successful_private_reads_carry_the_headers(self):
        self.client.force_login(self.user)
        for name in (
            "institution-list",
            "institution-detail",
            "institution-me",
            "institution-dashboard",
            "institution-readings",
            "institution-environment",
            "institution-stations",
            "institution-alerts",
            "institution-notifications",
            "institution-report-months",
            "institution-raw-export",
            "action-logs-list",
        ):
            with self.subTest(route=name):
                response = self.client.get(self.url(name))
                self.assertEqual(response.status_code, 200)
                self.assertPrivate(response, name)

        report = self.client.get(
            self.url("institution-monthly-report", month="2026-10")
        )
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report["Content-Type"], "application/pdf")
        self.assertPrivate(report, "monthly report")

    def test_unrouted_path_under_the_institution_prefix_is_private(self):
        response = self.client.get("/api/institution/no/such/route/")

        self.assertEqual(response.status_code, 404)
        self.assertPrivate(response)

    def test_public_routes_keep_their_caching(self):
        for url in (
            reverse("health"),
            reverse("faq"),
            reverse("regions-list"),
            reverse("stations-list"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("no-store", response.get("Cache-Control", ""))
                self.assertNotIn("authorization", vary_of(response))


class ForeignAndMissingAnswerAlikeTests(PrivateFixtureMixin, PrivateDataTestCase):
    """Another institution's sensor is indistinguishable from no sensor."""

    MISSING = 987_654

    def setUp(self):
        self.client = APIClient()
        self.make_fixtures()
        for patcher in raw_export_upstream():
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client.force_login(self.user)

    def test_station_scoped_reads_are_404_with_the_same_body(self):
        for name in (
            "institution-dashboard",
            "institution-readings",
            "institution-environment",
            "institution-report-months",
            "institution-monthly-report",
            "institution-raw-export",
        ):
            with self.subTest(route=name):
                foreign = self.client.get(
                    self.url(name, station=self.foreign_station.id)
                )
                missing = self.client.get(self.url(name, station=self.MISSING))

                self.assertEqual(foreign.status_code, 404)
                self.assertEqual(missing.status_code, 404)
                self.assertEqual(foreign.json(), missing.json())
                self.assertPrivate(foreign, name)

    def test_station_filtered_feeds_are_empty_either_way(self):
        for name in (
            "institution-alerts",
            "institution-notifications",
            "action-logs-list",
        ):
            with self.subTest(route=name):
                foreign = self.client.get(
                    self.url(name, station=self.foreign_station.id)
                )
                missing = self.client.get(self.url(name, station=self.MISSING))

                self.assertEqual(foreign.status_code, 200)
                self.assertEqual(foreign.json(), missing.json())

    def test_another_institution_is_404_like_a_missing_one(self):
        foreign = self.client.get(
            reverse("institution-detail", args=[self.other_institution.pk])
        )
        missing = self.client.get(reverse("institution-detail", args=[self.MISSING]))

        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(foreign.json(), missing.json())

    def test_recording_an_action_on_a_foreign_or_missing_station(self):
        url = reverse("action-logs-list")
        foreign = self.client.post(
            url, {"station": self.foreign_station.id, "note": "x"}, format="json"
        )
        missing = self.client.post(
            url, {"station": self.MISSING, "note": "x"}, format="json"
        )

        self.assertEqual(foreign.status_code, 400)
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(foreign.json(), missing.json())

    def test_recording_an_action_on_a_foreign_or_missing_alert(self):
        url = reverse("action-logs-list")
        foreign = self.client.post(
            url,
            {"station": self.station.id, "alert": self.foreign_alert.id, "note": "x"},
            format="json",
        )
        missing = self.client.post(
            url,
            {"station": self.station.id, "alert": self.MISSING, "note": "x"},
            format="json",
        )

        self.assertEqual(foreign.status_code, 400)
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(foreign.json(), missing.json())


class InstitutionSessionTests(PrivateFixtureMixin, APITestCase):
    """Real logins through the API, so the session machinery is exercised."""

    def setUp(self):
        self.client = APIClient()
        self.make_fixtures()

    def login(self, user):
        response = self.client.post(
            reverse("institution-login"),
            {"email": user.email, "password": "S3ed!Pass99"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        return response

    def session_key(self):
        return self.client.cookies["sessionid"].value

    def test_login_replaces_a_planted_session(self):
        """Session fixation: a key chosen before login never becomes the session."""
        planted = SessionStore()
        planted.create()
        self.client.cookies["sessionid"] = planted.session_key

        self.login(self.user)

        self.assertNotEqual(self.session_key(), planted.session_key)
        self.assertFalse(
            Session.objects.filter(session_key=planted.session_key).exists()
        )

    def test_logging_in_as_someone_else_starts_a_fresh_session(self):
        self.login(self.user)
        first_key = self.session_key()

        self.login(self.other_user)

        self.assertNotEqual(self.session_key(), first_key)
        self.assertFalse(Session.objects.filter(session_key=first_key).exists())
        me = self.client.get(reverse("institution-me"))
        self.assertEqual(me.json()["id"], self.other_institution.id)

    def test_logout_ends_the_session_on_the_server(self):
        self.login(self.user)
        key = self.session_key()

        response = self.client.post(reverse("institution-logout"))

        self.assertEqual(response.status_code, 204)
        self.assertPrivate(response)
        self.assertFalse(Session.objects.filter(session_key=key).exists())
        # Replaying the old cookie gets nothing.
        replay = APIClient()
        replay.cookies["sessionid"] = key
        self.assertEqual(replay.get(reverse("institution-me")).status_code, 403)

    def test_the_session_follows_the_users_current_institution(self):
        """Nothing about the institution is kept in the session itself."""
        self.login(self.user)
        InstitutionUser.objects.filter(user=self.user).update(
            institution=self.other_institution
        )

        me = self.client.get(reverse("institution-me"))
        old_sensor = self.client.get(
            reverse("institution-dashboard") + f"?station={self.station.id}"
        )

        self.assertEqual(me.json()["id"], self.other_institution.id)
        self.assertEqual(old_sensor.status_code, 404)

    def test_session_cookie_flags(self):
        response = self.login(self.user)

        cookie = response.cookies["sessionid"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")


@contextmanager
def capture_all_logs():
    """Every record any logger emits at DEBUG or above, formatted.

    Formatted with the traceback, as a console handler would print it, so the
    assertion covers exception text as well as messages.
    """
    lines: list[str] = []

    class Collector(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    handler = Collector(level=logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield lines
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)


@override_settings(AIRGRADIENT_API_TOKEN=TOKEN, ACCOUNT_EMAILS_IN_BACKGROUND=False)
class PrivateFlowLoggingTests(PrivateFixtureMixin, PrivateDataTestCase):
    """Walk the private flows with every logger listening, then grep the logs."""

    def setUp(self):
        self.client = APIClient()
        self.make_fixtures()
        clock = mock.patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

        hour = NOW.replace(minute=0) - timedelta(hours=1)
        StationReadingsGold.seed_for_tests(
            station=self.station, date_utc=hour, pm2_5=PM25, aqi_pm2_5=93.0
        )
        self.seed_environment(self.station.id, hour, co2=CO2)

        self.invitee = User.objects.create_user(
            email="nuevo@industria-norte.test", password=None
        )
        InstitutionUser.objects.create(user=self.invitee, institution=self.institution)

    def sensitive_values(self):
        return {
            "email": self.user.email,
            "other email": self.other_user.email,
            "invitee email": self.invitee.email,
            "station code": self.station.station_code,
            "foreign station code": self.foreign_station.station_code,
            "latitude": str(LATITUDE),
            "longitude": str(LONGITUDE),
            "pm2.5 reading": str(PM25),
            "co2 reading": str(CO2),
            "AirGradient token": TOKEN,
        }

    def failing_airgradient(self):
        """AirGradient answering 401, the way `requests` reports it: URL included."""
        url = (
            "https://api.airgradient.com/public/api/v1/locations/191355/measures"
            f"/past?from=20261101T000000Z&token={TOKEN}"
        )
        session = mock.Mock()
        session.get.side_effect = requests.HTTPError(
            f"401 Client Error: Unauthorized for url: {url}"
        )
        return mock.patch("api.airgradient.requests.Session", return_value=session)

    def test_private_flows_log_nothing_sensitive(self):
        with capture_all_logs() as lines:
            # Sign-in, wrong and right.
            self.client.post(
                reverse("institution-login"),
                {"email": self.user.email, "password": "wrong-Pass-1!"},
                format="json",
            )
            self.client.post(
                reverse("institution-login"),
                {"email": self.user.email, "password": "S3ed!Pass99"},
                format="json",
            )
            # The panel's reads, own sensor and someone else's.
            for name in (
                "institution-me",
                "institution-dashboard",
                "institution-readings",
                "institution-environment",
                "institution-alerts",
                "institution-notifications",
            ):
                self.client.get(self.url(name))
                self.client.get(self.url(name, station=self.foreign_station.id))
            self.client.post(
                reverse("action-logs-list"),
                {"station": self.station.id, "note": "Ventilamos la planta"},
                format="json",
            )
            # The raw export, with the provider failing and quoting its URL.
            with self.failing_airgradient():
                export = self.client.get(self.url("institution-raw-export"))
            # An invitation the mail server refuses, naming the recipient.
            with mock.patch(
                "api.invitations.EmailMultiAlternatives.send",
                side_effect=SMTPRecipientsRefused(
                    {self.invitee.email: (550, b"5.1.1 mailbox unavailable")}
                ),
            ):
                self.client.post(
                    reverse("auth-activate"),
                    {"email": self.invitee.email},
                    format="json",
                )
            self.client.post(reverse("institution-logout"))

        log = "\n".join(lines)
        # The flows that fail did log — otherwise this test proves nothing.
        self.assertEqual(export.status_code, 200)
        self.assertIn("AirGradient window failed", log)
        self.assertIn("Failed to send the dashboard invitation email", log)
        self.assertIn("token=[Filtered]", log)
        for label, value in self.sensitive_values().items():
            with self.subTest(leaked=label):
                self.assertNotIn(value, log)
