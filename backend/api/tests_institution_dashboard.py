"""Tests for the institutional dashboard endpoint (/api/institution/).

Covers the authorization boundary the ticket cares about: an authenticated
user may only ever see the Institution their InstitutionUser link points to,
never another institution's data, and an anonymous request never gets in.
"""

from datetime import date
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.test import APITestCase

from .models import (
    Institution,
    InstitutionAlertConfig,
    InstitutionContract,
    InstitutionUser,
    MadesPmLimits,
    Regions,
    SensitiveGroup,
    StationDetails,
    StationReadingsGold,
    Stations,
)

User = get_user_model()


class InstitutionDashboardTests(APITestCase):
    def setUp(self):
        self.client = APIClient()

        self.institution = Institution.objects.create(legal_name="Hospital Bautista")
        self.other_institution = Institution.objects.create(
            legal_name="Colegio San Jose S.A."
        )

        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")
        station = Stations.seed_for_tests(
            name="Respira: Villa Morra",
            region=region,
            latitude=-25.29,
            longitude=-57.57,
        )
        InstitutionContract.objects.create(
            institution=self.institution,
            station=station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
            monthly_fee=Decimal("450.00"),
        )

        self.user = User.objects.create_user(
            username="contact@hospitalbautista.org.py",
            email="contact@hospitalbautista.org.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.user, institution=self.institution)

        self.other_user = User.objects.create_user(
            username="contact@colegiosanjose.edu.py",
            email="contact@colegiosanjose.edu.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(
            user=self.other_user, institution=self.other_institution
        )

        self.unlinked_user = User.objects.create_user(
            username="nobody@example.com",
            email="nobody@example.com",
            password="S3ed!Pass99",
        )

        self.me_url = reverse("institution-me")
        self.list_url = reverse("institution-list")

    def _detail_url(self, institution_id):
        return reverse("institution-detail", args=[institution_id])

    # --- Unauthenticated -------------------------------------------------

    def test_unauthenticated_me_is_rejected(self):
        response = self.client.get(self.me_url)
        self.assertIn(response.status_code, (401, 403))

    def test_unauthenticated_list_is_rejected(self):
        response = self.client.get(self.list_url)
        self.assertIn(response.status_code, (401, 403))

    def test_unauthenticated_detail_is_rejected(self):
        response = self.client.get(self._detail_url(self.institution.id))
        self.assertIn(response.status_code, (401, 403))

    # --- Authenticated without an institution link ------------------------

    def test_authenticated_user_without_institution_is_forbidden(self):
        self.client.force_authenticate(self.unlinked_user)
        response = self.client.get(self.me_url)
        self.assertEqual(response.status_code, 403)

    # --- Authenticated, own institution ------------------------------------

    def test_me_returns_own_institution_with_contract(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.me_url)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["id"], self.institution.id)
        self.assertEqual(body["legal_name"], "Hospital Bautista")
        self.assertEqual(body["contract"]["contract_status"], "active")
        self.assertEqual(body["contract"]["station_name"], "Respira: Villa Morra")

    def test_retrieve_own_institution_by_id_succeeds(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self._detail_url(self.institution.id))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.institution.id)

    def test_list_returns_only_own_institution(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 200)
        results = response.json()
        ids = [item["id"] for item in results]
        self.assertEqual(ids, [self.institution.id])

    def test_institution_without_a_contract_returns_null_contract(self):
        contractless = Institution.objects.create(legal_name="Colegio Nuevo")
        contact = User.objects.create_user(
            username="contacto@colegionuevo.edu.py",
            email="contacto@colegionuevo.edu.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=contact, institution=contractless)

        self.client.force_authenticate(contact)
        response = self.client.get(self.me_url)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["contract"])

    # --- Authenticated, another institution's resource ---------------------

    def test_retrieve_another_institutions_detail_is_not_found(self):
        """404 like an id that does not exist, so the answer confirms nothing."""
        self.client.force_authenticate(self.user)
        foreign = self.client.get(self._detail_url(self.other_institution.id))
        missing = self.client.get(self._detail_url(999_999))

        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(foreign.json(), missing.json())

    def test_list_never_leaks_another_institution(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.list_url)

        ids = [item["id"] for item in response.json()]
        self.assertNotIn(self.other_institution.id, ids)


class InstitutionLoginTests(APITestCase):
    """Tests for /api/institution/login/ and /logout/.

    Unlike the rest of this file, these use a real ``APIClient`` session
    (never ``force_authenticate``) so a passing test proves the login view
    actually establishes a Django session an institutional user can browse
    the dashboard with — the same mechanism the admin login form uses.
    """

    def setUp(self):
        self.client = APIClient()

        self.institution = Institution.objects.create(legal_name="Hospital Bautista")
        self.user = User.objects.create_user(
            username="dashboard@hospitalbautista.org.py",
            email="dashboard@hospitalbautista.org.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.user, institution=self.institution)

        # A platform user who is not tied to any institution (e.g. an admin
        # account created for the backoffice, or simply a stray account).
        self.staff_user = User.objects.create_user(
            username="admin@example.com",
            email="admin@example.com",
            password="Adm1n!Pass99",
        )

        self.login_url = reverse("institution-login")
        self.logout_url = reverse("institution-logout")
        self.me_url = reverse("institution-me")

    def test_valid_credentials_log_in_and_return_the_institution(self):
        response = self.client.post(
            self.login_url,
            {"email": "dashboard@hospitalbautista.org.py", "password": "S3ed!Pass99"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.institution.id)

    def test_login_establishes_a_usable_session(self):
        self.client.post(
            self.login_url,
            {"email": "dashboard@hospitalbautista.org.py", "password": "S3ed!Pass99"},
            format="json",
        )

        # No force_authenticate here: this relies entirely on the session
        # cookie the login request above set on self.client.
        response = self.client.get(self.me_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.institution.id)

    def test_wrong_password_is_rejected(self):
        response = self.client.post(
            self.login_url,
            {"email": "dashboard@hospitalbautista.org.py", "password": "wrong"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)

    def test_unknown_email_is_rejected(self):
        response = self.client.post(
            self.login_url,
            {"email": "nobody@example.com", "password": "whatever123"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)

    def test_account_without_an_institution_cannot_log_in_here(self):
        response = self.client.post(
            self.login_url,
            {"email": "admin@example.com", "password": "Adm1n!Pass99"},
            format="json",
        )

        self.assertEqual(response.status_code, 403)

    def test_account_without_an_institution_gets_no_session(self):
        self.client.post(
            self.login_url,
            {"email": "admin@example.com", "password": "Adm1n!Pass99"},
            format="json",
        )

        # The 403 above must not have logged the account in regardless.
        response = self.client.get(self.me_url)
        self.assertEqual(response.status_code, 403)

    def test_logout_clears_the_session(self):
        self.client.post(
            self.login_url,
            {"email": "dashboard@hospitalbautista.org.py", "password": "S3ed!Pass99"},
            format="json",
        )

        logout_response = self.client.post(self.logout_url)
        self.assertEqual(logout_response.status_code, 204)

        me_response = self.client.get(self.me_url)
        self.assertEqual(me_response.status_code, 403)

    def test_logout_without_a_session_is_rejected(self):
        response = self.client.post(self.logout_url)
        self.assertIn(response.status_code, (401, 403))

    def test_logout_requires_a_csrf_token_but_login_does_not(self):
        """Locks in the CSRF contract the frontend must implement.

        The default ``APIClient`` skips CSRF enforcement, which is why every
        other test above uses it — but that also means it can't catch a
        frontend integration bug here, so this one opts back into real
        enforcement. Login is a POST with no session yet, so Django never
        requires a CSRF token for it; logout runs *inside* the session login
        just created, so it does, via the ``csrftoken`` cookie login sets
        (see ``get_token(request)`` in the view) sent back as the
        ``X-CSRFToken`` header.
        """
        csrf_client = APIClient(enforce_csrf_checks=True)

        login_response = csrf_client.post(
            self.login_url,
            {"email": "dashboard@hospitalbautista.org.py", "password": "S3ed!Pass99"},
            format="json",
        )
        self.assertEqual(login_response.status_code, 200)

        without_token = csrf_client.post(self.logout_url)
        self.assertEqual(without_token.status_code, 403)

        csrf_token = csrf_client.cookies["csrftoken"].value
        with_token = csrf_client.post(self.logout_url, HTTP_X_CSRFTOKEN=csrf_token)
        self.assertEqual(with_token.status_code, 204)


class InstitutionDashboardDataTests(APITestCase):
    """Tests for the consolidated GET /api/institution/dashboard/ endpoint."""

    def setUp(self):
        self.client = APIClient()
        self.now = timezone.now()

        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")

        self.institution = Institution.objects.create(legal_name="Hospital Bautista")
        self.station = Stations.seed_for_tests(
            name="Respira: Villa Morra",
            region=region,
            latitude=-25.29,
            longitude=-57.57,
            is_station_on=True,
        )
        StationDetails.objects.create(
            station=self.station,
            city="Asunción",
            specific_location="3er piso, ala este",
        )
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
            monthly_fee=Decimal("450.00"),
        )
        self.user = User.objects.create_user(
            username="contact@hospitalbautista.org.py",
            email="contact@hospitalbautista.org.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.user, institution=self.institution)

        # A second institution, fully independent, to prove no cross-leakage.
        self.other_institution = Institution.objects.create(
            legal_name="Colegio San Jose S.A."
        )
        other_station = Stations.seed_for_tests(
            name="Respira: Centro",
            region=region,
            latitude=-25.28,
            longitude=-57.48,
            is_station_on=True,
        )
        InstitutionContract.objects.create(
            institution=self.other_institution,
            station=other_station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        self.other_user = User.objects.create_user(
            username="contact@colegiosanjose.edu.py",
            email="contact@colegiosanjose.edu.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(
            user=self.other_user, institution=self.other_institution
        )
        StationReadingsGold.seed_for_tests(
            station=other_station, date_utc=self.now, aqi_pm2_5=42.0
        )

        self.unlinked_user = User.objects.create_user(
            username="nobody@example.com",
            email="nobody@example.com",
            password="S3ed!Pass99",
        )

        self.dashboard_url = reverse("institution-dashboard")

    # --- Access control -----------------------------------------------

    def test_unauthenticated_request_is_rejected(self):
        response = self.client.get(self.dashboard_url)
        self.assertIn(response.status_code, (401, 403))

    def test_user_without_institution_is_forbidden(self):
        self.client.force_authenticate(self.unlinked_user)
        response = self.client.get(self.dashboard_url)
        self.assertEqual(response.status_code, 403)

    def test_institution_without_assigned_sensor_returns_404(self):
        contractless = Institution.objects.create(legal_name="Colegio Nuevo")
        contact = User.objects.create_user(
            username="contacto@colegionuevo.edu.py",
            email="contacto@colegionuevo.edu.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=contact, institution=contractless)

        self.client.force_authenticate(contact)
        response = self.client.get(self.dashboard_url)

        self.assertEqual(response.status_code, 404)

    def test_dashboard_never_leaks_another_institutions_data(self):
        StationReadingsGold.seed_for_tests(
            station=self.station, date_utc=self.now, aqi_pm2_5=42.0
        )

        self.client.force_authenticate(self.user)
        response = self.client.get(self.dashboard_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["sensor"]["name"], "Respira: Villa Morra")
        self.assertNotEqual(response.json()["sensor"]["name"], "Respira: Centro")

    # --- Successful response structure ----------------------------------

    def test_successful_response_includes_all_sections(self):
        StationReadingsGold.seed_for_tests(
            station=self.station, date_utc=self.now, aqi_pm2_5=42.0
        )

        self.client.force_authenticate(self.user)
        response = self.client.get(self.dashboard_url)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            set(body.keys()),
            {
                "sensor",
                "available_sensors",
                "air_quality",
                "current",
                "history",
                "alert_config",
            },
        )
        self.assertEqual(
            set(body["sensor"].keys()),
            {
                "id",
                "name",
                "status",
                "location",
                "last_measurement_at",
                "supports_raw_export",
                "model",
            },
        )
        self.assertEqual(
            set(body["alert_config"].keys()),
            {"is_enabled", "alert_threshold", "sensitive_groups"},
        )

    def test_sensor_section_reflects_the_assigned_station(self):
        StationReadingsGold.seed_for_tests(
            station=self.station, date_utc=self.now, aqi_pm2_5=42.0
        )

        self.client.force_authenticate(self.user)
        body = self.client.get(self.dashboard_url).json()

        sensor = body["sensor"]
        self.assertEqual(sensor["id"], self.station.id)
        self.assertEqual(sensor["name"], "Respira: Villa Morra")
        self.assertEqual(sensor["status"], "online")
        self.assertEqual(sensor["location"]["city"], "Asunción")
        self.assertEqual(sensor["location"]["specific_location"], "3er piso, ala este")
        self.assertEqual(sensor["location"]["latitude"], -25.29)
        self.assertIsNotNone(sensor["last_measurement_at"])

    def test_sensor_status_reflects_an_offline_station(self):
        self.station.is_station_on = False
        self.station.update_for_tests(update_fields=["is_station_on"])

        self.client.force_authenticate(self.user)
        body = self.client.get(self.dashboard_url).json()

        self.assertEqual(body["sensor"]["status"], "offline")

    # --- Air quality classification --------------------------------------

    def test_air_quality_uses_the_latest_reading_and_classification(self):
        StationReadingsGold.seed_for_tests(
            station=self.station,
            date_utc=self.now - relativedelta(days=1),
            aqi_pm2_5=30.0,
        )
        StationReadingsGold.seed_for_tests(
            station=self.station, date_utc=self.now, aqi_pm2_5=120.0
        )

        self.client.force_authenticate(self.user)
        body = self.client.get(self.dashboard_url).json()

        air_quality = body["air_quality"]
        self.assertEqual(air_quality["aqi"], 120.0)
        self.assertEqual(air_quality["category"], "unhealthy_sensitive")
        self.assertEqual(
            air_quality["category_label"], "INSALUBRE PARA GRUPOS SENSIBLES"
        )
        self.assertTrue(air_quality["message"])
        self.assertTrue(air_quality["recommendations"])

    def test_missing_current_measurements_returns_null_air_quality(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.dashboard_url)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["air_quality"])
        self.assertIsNone(response.json()["sensor"]["last_measurement_at"])
        self.assertEqual(response.json()["history"], [])

    # --- History (three-month window) -------------------------------------

    def test_history_excludes_readings_older_than_three_months(self):
        StationReadingsGold.seed_for_tests(
            station=self.station,
            date_utc=self.now - relativedelta(months=4),
            aqi_pm2_5=99.0,
        )
        StationReadingsGold.seed_for_tests(
            station=self.station,
            date_utc=self.now - relativedelta(months=1),
            aqi_pm2_5=55.0,
        )

        self.client.force_authenticate(self.user)
        history = self.client.get(self.dashboard_url).json()["history"]

        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["aqi"], 55.0)

    def test_history_is_returned_in_chronological_order(self):
        StationReadingsGold.seed_for_tests(
            station=self.station,
            date_utc=self.now - relativedelta(months=2),
            aqi_pm2_5=40.0,
        )
        StationReadingsGold.seed_for_tests(
            station=self.station,
            date_utc=self.now - relativedelta(months=1),
            aqi_pm2_5=60.0,
        )
        StationReadingsGold.seed_for_tests(
            station=self.station, date_utc=self.now, aqi_pm2_5=80.0
        )

        self.client.force_authenticate(self.user)
        history = self.client.get(self.dashboard_url).json()["history"]

        dates = [point["date"] for point in history]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual([point["aqi"] for point in history], [40.0, 60.0, 80.0])

    # --- Alert configuration ------------------------------------------------

    def test_institution_without_alert_configuration_returns_a_controlled_default(self):
        self.client.force_authenticate(self.user)
        alert_config = self.client.get(self.dashboard_url).json()["alert_config"]

        self.assertEqual(
            alert_config,
            {"is_enabled": False, "alert_threshold": None, "sensitive_groups": []},
        )

    def test_configured_thresholds_and_sensitive_groups_are_returned(self):
        # These are seeded by migration 0012 alongside the rest of the fixed
        # catalog; fetched rather than created to avoid colliding with it.
        children = SensitiveGroup.objects.get(key="children")
        infants = SensitiveGroup.objects.get(key="infants")
        config = InstitutionAlertConfig.objects.create(
            institution=self.institution, is_enabled=True, alert_threshold=100
        )
        config.sensitive_groups.set([children, infants])

        self.client.force_authenticate(self.user)
        alert_config = self.client.get(self.dashboard_url).json()["alert_config"]

        self.assertTrue(alert_config["is_enabled"])
        self.assertEqual(alert_config["alert_threshold"], 100)
        self.assertEqual(
            {group["key"] for group in alert_config["sensitive_groups"]},
            {"children", "infants"},
        )


class InstitutionMultiSensorDashboardTests(APITestCase):
    """The dashboard for an institution leasing more than one sensor (RES-459).

    Three shapes have to keep working, and they are what these tests are
    organised around: an institution with no sensor, with exactly one, and with
    several. The first two are the pre-existing experience and must be
    unchanged; the third is the new one.
    """

    def setUp(self):
        self.client = APIClient()
        self.now = timezone.now()
        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")

        # Named so the expected selector order (by station name) differs from
        # creation order — otherwise an unordered queryset would pass by luck.
        self.institution = Institution.objects.create(legal_name="Hospital Bautista")
        self.station_b = Stations.seed_for_tests(
            name="Respira: Zeta", region=region, is_station_on=True
        )
        self.station_a = Stations.seed_for_tests(
            name="Respira: Alfa", region=region, is_station_on=True
        )
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station_b,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station_a,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 6, 1),
        )
        self.user = User.objects.create_user(
            username="contact@hospitalbautista.org.py",
            email="contact@hospitalbautista.org.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.user, institution=self.institution)

        # A second institution whose sensor the first must never reach.
        self.other_institution = Institution.objects.create(legal_name="Colegio Uno")
        self.foreign_station = Stations.seed_for_tests(
            name="Respira: Centro", region=region, is_station_on=True
        )
        InstitutionContract.objects.create(
            institution=self.other_institution,
            station=self.foreign_station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )

        StationReadingsGold.seed_for_tests(
            station=self.station_a, date_utc=self.now, aqi_pm2_5=30.0
        )
        StationReadingsGold.seed_for_tests(
            station=self.station_b, date_utc=self.now, aqi_pm2_5=150.0
        )
        StationReadingsGold.seed_for_tests(
            station=self.foreign_station, date_utc=self.now, aqi_pm2_5=90.0
        )

        self.dashboard_url = reverse("institution-dashboard")

    # --- The selector's own contents ---------------------------------------

    def test_available_sensors_lists_every_contracted_sensor_by_name(self):
        self.client.force_authenticate(self.user)
        body = self.client.get(self.dashboard_url).json()

        self.assertEqual(
            [sensor["name"] for sensor in body["available_sensors"]],
            ["Respira: Alfa", "Respira: Zeta"],
        )

    def test_available_sensors_excludes_other_institutions_sensors(self):
        self.client.force_authenticate(self.user)
        body = self.client.get(self.dashboard_url).json()

        self.assertNotIn(
            self.foreign_station.id,
            [sensor["id"] for sensor in body["available_sensors"]],
        )

    # --- Selecting one ------------------------------------------------------

    def test_without_a_station_the_first_sensor_answers(self):
        self.client.force_authenticate(self.user)
        body = self.client.get(self.dashboard_url).json()

        self.assertEqual(body["sensor"]["id"], self.station_a.id)

    def test_selecting_a_sensor_changes_the_reported_air_quality(self):
        self.client.force_authenticate(self.user)

        first = self.client.get(self.dashboard_url, {"station": self.station_a.id})
        second = self.client.get(self.dashboard_url, {"station": self.station_b.id})

        self.assertEqual(first.json()["sensor"]["name"], "Respira: Alfa")
        self.assertEqual(first.json()["air_quality"]["aqi"], 30.0)
        self.assertEqual(second.json()["sensor"]["name"], "Respira: Zeta")
        self.assertEqual(second.json()["air_quality"]["aqi"], 150.0)

    def test_history_follows_the_selected_sensor(self):
        self.client.force_authenticate(self.user)

        body = self.client.get(
            self.dashboard_url, {"station": self.station_b.id}
        ).json()

        self.assertTrue(body["history"])
        self.assertEqual({point["aqi"] for point in body["history"]}, {150.0})

    # --- The authorization boundary ----------------------------------------

    def test_another_institutions_station_is_a_404(self):
        """A forged id is refused, not honoured — the DoD's central claim."""
        self.client.force_authenticate(self.user)

        response = self.client.get(
            self.dashboard_url, {"station": self.foreign_station.id}
        )

        self.assertEqual(response.status_code, 404)

    def test_an_unknown_station_id_is_a_404(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.dashboard_url, {"station": 99999})
        self.assertEqual(response.status_code, 404)

    def test_a_malformed_station_id_is_a_404_not_a_500(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.dashboard_url, {"station": "not-a-number"})
        self.assertEqual(response.status_code, 404)

    # --- The shapes that must not regress ----------------------------------

    def test_a_single_sensor_institution_needs_no_selection(self):
        solo = Institution.objects.create(legal_name="Colegio Solo")
        region = Regions.objects.first()
        station = Stations.seed_for_tests(
            name="Respira: Solo", region=region, is_station_on=True
        )
        InstitutionContract.objects.create(
            institution=solo,
            station=station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        user = User.objects.create_user(
            username="solo@colegio.edu.py",
            email="solo@colegio.edu.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=user, institution=solo)

        self.client.force_authenticate(user)
        body = self.client.get(self.dashboard_url).json()

        self.assertEqual(body["sensor"]["id"], station.id)
        self.assertEqual(len(body["available_sensors"]), 1)

    def test_an_institution_with_no_sensor_still_gets_404(self):
        contractless = Institution.objects.create(legal_name="Colegio Nuevo")
        user = User.objects.create_user(
            username="nuevo@colegio.edu.py",
            email="nuevo@colegio.edu.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=user, institution=contractless)

        self.client.force_authenticate(user)

        self.assertEqual(self.client.get(self.dashboard_url).status_code, 404)


class SharedSensorDashboardTests(APITestCase):
    """The dashboard when one sensor is leased by several institutions.

    The access rules these pin down are the ones that used to be structural:
    while `InstitutionContract.station` was OneToOne, no query could reach
    another institution's sensor because no such row could exist. With sharing
    allowed, isolation rests on `resolve_institution_station` filtering by the
    caller's own contracts — so it is asserted here rather than assumed.
    """

    def setUp(self):
        self.client = APIClient()
        self.now = timezone.now()
        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")

        # One device in a school's yard, paid for by the school and the city.
        self.shared = Stations.seed_for_tests(
            name="Respira: Patio", region=region, is_station_on=True
        )
        # A second sensor the school alone leases — the co-tenant must not
        # reach it just because the two share the first one.
        self.school_only = Stations.seed_for_tests(
            name="Respira: Aula", region=region, is_station_on=True
        )

        self.school = Institution.objects.create(legal_name="Colegio San Jose")
        self.city = Institution.objects.create(legal_name="Municipalidad")

        InstitutionContract.objects.create(
            institution=self.school,
            station=self.shared,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        InstitutionContract.objects.create(
            institution=self.school,
            station=self.school_only,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        InstitutionContract.objects.create(
            institution=self.city,
            station=self.shared,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 6, 1),
        )

        self.school_user = User.objects.create_user(
            username="school@colegio.edu.py",
            email="school@colegio.edu.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.school_user, institution=self.school)
        self.city_user = User.objects.create_user(
            username="city@muni.gov.py",
            email="city@muni.gov.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.city_user, institution=self.city)

        StationReadingsGold.seed_for_tests(
            station=self.shared, date_utc=self.now, aqi_pm2_5=165.0
        )
        StationReadingsGold.seed_for_tests(
            station=self.school_only, date_utc=self.now, aqi_pm2_5=30.0
        )

        self.dashboard_url = reverse("institution-dashboard")

    def test_both_institutions_see_the_shared_sensor(self):
        for user in (self.school_user, self.city_user):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user)
                body = self.client.get(
                    self.dashboard_url, {"station": self.shared.id}
                ).json()

                self.assertEqual(body["sensor"]["id"], self.shared.id)

    def test_both_institutions_read_the_same_measurement(self):
        """One physical device reports one air quality, whoever is asking."""
        readings = []
        for user in (self.school_user, self.city_user):
            self.client.force_authenticate(user)
            body = self.client.get(
                self.dashboard_url, {"station": self.shared.id}
            ).json()
            readings.append(body["air_quality"]["aqi"])

        self.assertEqual(readings[0], readings[1])

    def test_each_selector_lists_only_that_institutions_sensors(self):
        self.client.force_authenticate(self.school_user)
        school_body = self.client.get(self.dashboard_url).json()
        self.client.force_authenticate(self.city_user)
        city_body = self.client.get(self.dashboard_url).json()

        self.assertCountEqual(
            [s["id"] for s in school_body["available_sensors"]],
            [self.shared.id, self.school_only.id],
        )
        self.assertEqual(
            [s["id"] for s in city_body["available_sensors"]], [self.shared.id]
        )

    def test_sharing_one_sensor_grants_no_access_to_the_others(self):
        """The rule the dropped unique index used to enforce for free.

        The city shares the yard sensor with the school, which is exactly the
        case where a naive "is this station contracted at all?" check would
        leak: the classroom sensor is contracted — just not to the city.
        """
        self.client.force_authenticate(self.city_user)

        response = self.client.get(self.dashboard_url, {"station": self.school_only.id})

        self.assertEqual(response.status_code, 404)

    def test_detaching_one_institution_leaves_the_other_working(self):
        InstitutionContract.objects.filter(
            institution=self.city, station=self.shared
        ).delete()

        self.client.force_authenticate(self.school_user)
        body = self.client.get(self.dashboard_url, {"station": self.shared.id}).json()
        self.assertEqual(body["sensor"]["id"], self.shared.id)

        self.client.force_authenticate(self.city_user)
        self.assertEqual(self.client.get(self.dashboard_url).status_code, 404)


class InstitutionPanelAdditionsTests(APITestCase):
    """What the redesigned panel added to the dashboard and /me (#322, #333, #334).

    ``current`` (latest PM2.5 / PM10), ``available_sensors[].aqi``,
    ``sensor.model`` and ``limits`` (MADES reference limits).
    """

    def setUp(self):
        self.client = APIClient()
        self.now = timezone.now()
        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")

        self.institution = Institution.objects.create(legal_name="Industria Ejemplo")
        self.station_b = Stations.seed_for_tests(name="Respira: Zeta", region=region)
        self.station_a = Stations.seed_for_tests(name="Respira: Alfa", region=region)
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

        other = Institution.objects.create(legal_name="Colegio Ajeno")
        self.foreign_station = Stations.seed_for_tests(
            name="Respira: Ajena", region=region
        )
        InstitutionContract.objects.create(
            institution=other,
            station=self.foreign_station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        StationReadingsGold.seed_for_tests(
            station=self.foreign_station, date_utc=self.now, aqi_pm2_5=180.0
        )

        self.client.force_authenticate(self.user)
        self.dashboard_url = reverse("institution-dashboard")

    def dashboard(self, **params):
        response = self.client.get(self.dashboard_url, params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    # --- current ------------------------------------------------------------

    def test_current_holds_the_latest_readings_pm(self):
        StationReadingsGold.seed_for_tests(
            station=self.station_a,
            date_utc=self.now - relativedelta(hours=1),
            pm2_5=50.0,
            pm10=80.0,
            aqi_pm2_5=120.0,
        )
        StationReadingsGold.seed_for_tests(
            station=self.station_a,
            date_utc=self.now,
            pm2_5=5.4,
            pm10=21.0,
            aqi_pm2_5=42.0,
        )

        body = self.dashboard()

        self.assertEqual(body["current"], {"pm25": 5.4, "pm10": 21.0})
        # The same reading the AQI comes from.
        self.assertEqual(body["air_quality"]["aqi"], 42.0)

    def test_current_follows_the_selected_sensor(self):
        StationReadingsGold.seed_for_tests(
            station=self.station_a, date_utc=self.now, pm2_5=1.0, pm10=2.0
        )
        StationReadingsGold.seed_for_tests(
            station=self.station_b, date_utc=self.now, pm2_5=3.0, pm10=4.0
        )

        body = self.dashboard(station=self.station_b.id)

        self.assertEqual(body["current"], {"pm25": 3.0, "pm10": 4.0})

    def test_current_is_an_object_of_nulls_without_a_reading(self):
        body = self.dashboard()

        self.assertEqual(body["current"], {"pm25": None, "pm10": None})
        self.assertIsNone(body["air_quality"])

    # --- available_sensors[].aqi ---------------------------------------------

    def test_each_available_sensor_carries_its_latest_aqi(self):
        StationReadingsGold.seed_for_tests(
            station=self.station_a,
            date_utc=self.now - relativedelta(hours=2),
            aqi_pm2_5=150.0,
        )
        StationReadingsGold.seed_for_tests(
            station=self.station_a, date_utc=self.now, aqi_pm2_5=42.0
        )
        StationReadingsGold.seed_for_tests(
            station=self.station_b, date_utc=self.now, aqi_pm2_5=97.0
        )

        sensors = self.dashboard()["available_sensors"]

        self.assertEqual(
            sensors,
            [
                {"id": self.station_a.id, "name": "Respira: Alfa", "aqi": 42},
                {"id": self.station_b.id, "name": "Respira: Zeta", "aqi": 97},
            ],
        )

    def test_a_sensor_without_readings_has_a_null_aqi(self):
        StationReadingsGold.seed_for_tests(
            station=self.station_a, date_utc=self.now, aqi_pm2_5=42.0
        )

        sensors = {s["id"]: s for s in self.dashboard()["available_sensors"]}

        self.assertEqual(sensors[self.station_a.id]["aqi"], 42)
        self.assertIsNone(sensors[self.station_b.id]["aqi"])

    def test_available_sensor_aqi_is_a_whole_number_rounded_half_up(self):
        StationReadingsGold.seed_for_tests(
            station=self.station_a, date_utc=self.now, aqi_pm2_5=42.5
        )
        StationReadingsGold.seed_for_tests(
            station=self.station_b, date_utc=self.now, aqi_pm2_5=97.4
        )

        sensors = {s["id"]: s for s in self.dashboard()["available_sensors"]}

        self.assertEqual(sensors[self.station_a.id]["aqi"], 43)
        self.assertEqual(sensors[self.station_b.id]["aqi"], 97)

    def test_available_sensors_never_include_a_foreign_sensors_aqi(self):
        sensors = self.dashboard()["available_sensors"]

        self.assertNotIn(self.foreign_station.id, [s["id"] for s in sensors])
        self.assertNotIn(180, [s["aqi"] for s in sensors])

    # --- sensor.model ----------------------------------------------------------

    def test_sensor_model_comes_from_the_station_details(self):
        StationDetails.objects.create(
            station=self.station_a, model="AirGradient Open Air O-1PST"
        )

        self.assertEqual(
            self.dashboard()["sensor"]["model"], "AirGradient Open Air O-1PST"
        )

    def test_sensor_model_is_null_without_details(self):
        self.assertIsNone(self.dashboard()["sensor"]["model"])

    def test_sensor_model_is_null_when_left_blank(self):
        StationDetails.objects.create(station=self.station_a, model="")

        self.assertIsNone(self.dashboard()["sensor"]["model"])

    # --- limits on /me ------------------------------------------------------

    def test_me_exposes_the_mades_limits_with_missing_ones_as_null(self):
        body = self.client.get(reverse("institution-me")).json()

        self.assertEqual(
            body["limits"],
            {
                "pm25": {"h24": 30, "annual": 15},
                "pm10": {"h24": 150, "annual": None},
            },
        )

    def test_limits_follow_the_admin_row(self):
        MadesPmLimits.objects.filter(pk=MadesPmLimits.SINGLETON_ID).update(
            pm25_h24=Decimal("50"),
            pm25_annual=Decimal("15"),
            pm10_h24=Decimal("150"),
            pm10_annual=Decimal("50"),
        )

        body = self.client.get(reverse("institution-me")).json()

        self.assertEqual(
            body["limits"],
            {
                "pm25": {"h24": 50, "annual": 15},
                "pm10": {"h24": 150, "annual": 50},
            },
        )
