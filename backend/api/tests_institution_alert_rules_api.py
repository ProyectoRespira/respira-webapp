"""Tests for the panel's alert rule API (`/api/alert-rules/`, #336).

The rules themselves — how a threshold fires, re-arms and what reaches the
device — are covered in ``tests_institution_alert_rules``. These cover what the
panel adds on top: who may read and write, and above all isolation. A sensor
can be leased by two institutions at once, so the fixture always includes one
shared sensor with a rule from each side: an institution must never see,
create against, or pause the other's.

Expo is the only thing stubbed, as in the sibling modules.
"""

from datetime import date
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from .models import (
    DeviceFollower,
    DeviceInstallation,
    Institution,
    InstitutionAlert,
    InstitutionAlertRule,
    InstitutionAlertRuleState,
    InstitutionContract,
    InstitutionRole,
    InstitutionUser,
    Regions,
    StationReadingsGold,
    Stations,
)
from .push import send_institution_alerts
from .control_fixtures import publish_for_tests
from .tests_window_helpers import UnrestrictedWindowMixin

User = get_user_model()
PASSWORD = "S3ed!Pass99"

INSTALLATION_A = "8f14e45f-ceea-467e-bd97-1a2b3c4d5e6f"
INSTALLATION_B = "2c1f9b4a-77d3-4e21-9a5c-6b0e8d3f1a2b"
INSTALLATION_C = "5d6e7f80-1a2b-4c3d-8e9f-0a1b2c3d4e5f"
INSTALLATION_D = "9a8b7c6d-5e4f-4a3b-9c2d-1e0f2a3b4c5d"


class Capture:
    """Stands in for Expo, recording what would have been sent."""

    def __init__(self):
        self.messages: list[dict] = []

    def __call__(self, messages):
        self.messages.extend(messages)
        return [{"status": "ok", "id": f"tk-{i}"} for i in range(len(messages))]


class AlertRuleApiTestCase(UnrestrictedWindowMixin, APITestCase):
    """Two institutions, one sensor each of their own and one they share."""

    def setUp(self):
        self.client = APIClient()
        region = Regions.seed_for_tests(name="Gran Asunción", region_code="GA")

        self.own_station = Stations.seed_for_tests(
            name="Planta Norte",
            region=region,
            station_code="RSP-001",
            is_station_on=True,
        )
        self.shared_station = Stations.seed_for_tests(
            name="Acceso Sur",
            region=region,
            station_code="RSP-002",
            is_station_on=True,
        )
        self.other_station = Stations.seed_for_tests(
            name="Colegio Central",
            region=region,
            station_code="RSP-003",
            is_station_on=True,
        )
        # Only public stations are notified about (see tests_private_followers).
        publish_for_tests(self.own_station, self.shared_station, self.other_station)

        self.institution = Institution.objects.create(legal_name="Industria Ejemplo")
        self.other = Institution.objects.create(legal_name="Municipalidad")
        self._contract(self.institution, self.own_station)
        self._contract(self.institution, self.shared_station)
        self._contract(self.other, self.shared_station)
        self._contract(self.other, self.other_station)

        self.admin_user = self._user("admin@industria.example", self.institution)
        self.member_user = self._user(
            "member@industria.example", self.institution, InstitutionRole.MEMBER
        )
        self.other_admin = self._user("admin@muni.example", self.other)
        self.unlinked_user = User.objects.create_user(
            username="nobody@example.com", email="nobody@example.com", password=PASSWORD
        )

        self.own_rule = self._rule(self.institution, self.own_station, 50)
        self.shared_rule = self._rule(self.institution, self.shared_station, 80)
        self.other_shared_rule = self._rule(self.other, self.shared_station, 100)
        self.other_rule = self._rule(self.other, self.other_station, 60)

        self.list_url = reverse("alert-rules-list")

    def _contract(self, institution, station):
        return InstitutionContract.objects.create(
            institution=institution,
            station=station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )

    def _user(self, email, institution, role=InstitutionRole.ADMIN):
        user = User.objects.create_user(username=email, email=email, password=PASSWORD)
        InstitutionUser.objects.create(user=user, institution=institution, role=role)
        return user

    def _rule(self, institution, station, threshold, **kwargs):
        return InstitutionAlertRule.objects.create(
            institution=institution,
            station=station,
            threshold=threshold,
            push_title=kwargs.pop("push_title", "Aire regular"),
            push_body=kwargs.pop("push_body", "El aire en {station} superó el umbral."),
            **kwargs,
        )

    def _follower(self, installation_id, station, token):
        installation, _ = DeviceInstallation.register(installation_id, push_token=token)
        DeviceFollower.objects.create(
            installation=installation, station_code=station.station_code
        )
        return installation

    def _reading(self, station, aqi):
        StationReadingsGold.seed_for_tests(
            station=station, date_utc=timezone.now(), aqi_pm2_5=aqi
        )

    def detail_url(self, rule):
        return reverse("alert-rules-detail", args=[rule.pk])

    def pause_url(self, rule):
        return reverse("alert-rules-pause", args=[rule.pk])

    def resume_url(self, rule):
        return reverse("alert-rules-resume", args=[rule.pk])

    def create(self, **overrides):
        payload = {
            "station": self.own_station.pk,
            "threshold": 120,
            "push_title": "Aire insalubre en planta",
            "push_body": "Suspender tareas al aire libre en {station}.",
            **overrides,
        }
        return self.client.post(self.list_url, payload, format="json")


class ListAlertRulesTests(AlertRuleApiTestCase):
    def test_an_admin_lists_only_their_own_rules(self):
        self.client.force_authenticate(self.admin_user)
        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 200)
        # Ordered by sensor name, then threshold: "Acceso Sur" before
        # "Planta Norte".
        self.assertEqual(
            [rule["id"] for rule in response.json()],
            [self.shared_rule.pk, self.own_rule.pk],
        )

    def test_a_member_may_list(self):
        self.client.force_authenticate(self.member_user)
        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 2)

    def test_the_other_institutions_rule_on_a_shared_sensor_is_not_listed(self):
        self.client.force_authenticate(self.admin_user)
        response = self.client.get(self.list_url, {"station": self.shared_station.pk})

        self.assertEqual(
            [rule["id"] for rule in response.json()], [self.shared_rule.pk]
        )

    def test_the_other_institution_sees_only_its_own_on_the_shared_sensor(self):
        self.client.force_authenticate(self.other_admin)
        response = self.client.get(self.list_url, {"station": self.shared_station.pk})

        self.assertEqual(
            [rule["id"] for rule in response.json()], [self.other_shared_rule.pk]
        )

    def test_a_station_outside_the_callers_contracts_matches_nothing(self):
        # Not a fallback to the unfiltered list: a forged id must not be
        # rewarded with every rule the institution has.
        self.client.force_authenticate(self.admin_user)

        for station in (self.other_station.pk, 999999, "not-a-number"):
            with self.subTest(station=station):
                response = self.client.get(self.list_url, {"station": station})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), [])

    def test_a_rule_on_a_sensor_no_longer_under_contract_is_not_listed(self):
        InstitutionContract.objects.filter(
            institution=self.institution, station=self.own_station
        ).delete()

        self.client.force_authenticate(self.admin_user)
        response = self.client.get(self.list_url)

        self.assertEqual(
            [rule["id"] for rule in response.json()], [self.shared_rule.pk]
        )

    def test_the_payload_shape(self):
        self.client.force_authenticate(self.admin_user)
        rule = self.client.get(self.list_url).json()[1]

        self.assertEqual(
            rule,
            {
                "id": self.own_rule.pk,
                "station": self.own_station.pk,
                "station_name": "Planta Norte",
                "threshold": 50,
                "push_title": "Aire regular",
                "push_body": "El aire en {station} superó el umbral.",
                "is_active": True,
                "is_firing": False,
                "last_notified_at": None,
                "recipient_devices": 0,
                "created_at": rule["created_at"],
                "updated_at": rule["updated_at"],
            },
        )

    def test_recipient_devices_counts_followers_that_can_receive_a_push(self):
        self._follower(INSTALLATION_A, self.shared_station, "token-a")
        self._follower(INSTALLATION_B, self.shared_station, "token-b")
        # Follows, but has no token: a firing rule would not reach it.
        self._follower(INSTALLATION_C, self.shared_station, "")
        self._follower(INSTALLATION_D, self.own_station, "token-d")

        self.client.force_authenticate(self.admin_user)
        counts = {
            rule["id"]: rule["recipient_devices"]
            for rule in self.client.get(self.list_url).json()
        }

        self.assertEqual(counts, {self.shared_rule.pk: 2, self.own_rule.pk: 1})

    def test_firing_state_is_reported(self):
        notified_at = timezone.now()
        InstitutionAlertRuleState.objects.create(
            rule=self.own_rule,
            is_firing=True,
            last_aqi=63,
            last_notified_at=notified_at,
        )

        self.client.force_authenticate(self.admin_user)
        rule = self.client.get(self.detail_url(self.own_rule)).json()

        self.assertTrue(rule["is_firing"])
        self.assertIsNotNone(rule["last_notified_at"])

    def test_listing_does_not_query_per_rule(self):
        self.client.force_authenticate(self.admin_user)
        # Warm-up: the first request also caches the caller's institution link
        # on the user, which would make the later count look smaller.
        self.client.get(self.list_url)
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.list_url)

        for threshold in (150, 200, 250):
            self._rule(self.institution, self.own_station, threshold)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.list_url)

        self.assertEqual(len(response.json()), 5)
        self.assertEqual(len(many), len(few))

    def test_unauthenticated_is_rejected(self):
        response = self.client.get(self.list_url)

        self.assertIn(response.status_code, (401, 403))

    def test_a_user_without_an_institution_is_rejected(self):
        self.client.force_authenticate(self.unlinked_user)
        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 403)


class RetrieveAlertRuleTests(AlertRuleApiTestCase):
    def test_a_member_may_retrieve_their_own_rule(self):
        self.client.force_authenticate(self.member_user)
        response = self.client.get(self.detail_url(self.own_rule))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.own_rule.pk)

    def test_another_institutions_rule_is_a_404(self):
        self.client.force_authenticate(self.admin_user)

        for rule in (self.other_rule, self.other_shared_rule):
            with self.subTest(rule=rule.pk):
                response = self.client.get(self.detail_url(rule))
                self.assertEqual(response.status_code, 404)


class CreateAlertRuleTests(AlertRuleApiTestCase):
    def test_an_admin_creates_a_rule_for_their_own_institution(self):
        self.client.force_authenticate(self.admin_user)
        response = self.create()

        self.assertEqual(response.status_code, 201)
        rule = InstitutionAlertRule.objects.get(pk=response.json()["id"])
        self.assertEqual(rule.institution, self.institution)
        self.assertEqual(rule.station, self.own_station)
        self.assertEqual(rule.threshold, 120)
        self.assertTrue(rule.is_active)
        self.assertEqual(response.json()["station_name"], "Planta Norte")

    def test_an_institution_in_the_payload_is_ignored(self):
        self.client.force_authenticate(self.admin_user)
        response = self.create(institution=self.other.pk)

        self.assertEqual(response.status_code, 201)
        rule = InstitutionAlertRule.objects.get(pk=response.json()["id"])
        self.assertEqual(rule.institution, self.institution)

    def test_a_member_cannot_create(self):
        self.client.force_authenticate(self.member_user)
        before = InstitutionAlertRule.objects.count()
        response = self.create()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(InstitutionAlertRule.objects.count(), before)

    def test_a_user_without_an_institution_cannot_create(self):
        self.client.force_authenticate(self.unlinked_user)
        response = self.create()

        self.assertEqual(response.status_code, 403)

    def test_another_institutions_sensor_is_refused_like_a_missing_one(self):
        # Same answer for "not yours" and "does not exist", so the error does
        # not tell a caller which station ids another institution leases.
        self.client.force_authenticate(self.admin_user)
        foreign = self.create(station=self.other_station.pk)
        missing = self.create(station=999999)

        self.assertEqual(foreign.status_code, 400)
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(foreign.json(), missing.json())
        self.assertEqual(
            foreign.json()["station"],
            ["This station is not assigned to your institution."],
        )
        self.assertFalse(
            InstitutionAlertRule.objects.filter(
                institution=self.institution, station=self.other_station
            ).exists()
        )

    def test_a_shared_sensor_accepts_a_threshold_the_other_institution_uses(self):
        # The duplicate check is per institution: the municipality's rule at
        # 100 on the shared sensor does not block the company's own.
        self.client.force_authenticate(self.admin_user)
        response = self.create(station=self.shared_station.pk, threshold=100)

        self.assertEqual(response.status_code, 201)

    def test_a_second_rule_at_the_same_threshold_is_refused(self):
        self.client.force_authenticate(self.admin_user)
        response = self.create(threshold=self.own_rule.threshold)

        self.assertEqual(response.status_code, 400)
        self.assertIn("threshold", response.json())

    def test_another_threshold_on_the_same_sensor_is_allowed(self):
        # Escalating advice: a caution at one AQI, a stronger message higher up.
        self.client.force_authenticate(self.admin_user)
        response = self.create(threshold=self.own_rule.threshold + 50)

        self.assertEqual(response.status_code, 201)

    def test_thresholds_outside_the_aqi_scale_are_refused(self):
        self.client.force_authenticate(self.admin_user)

        for threshold in (0, -5, 500, 1000):
            with self.subTest(threshold=threshold):
                response = self.create(threshold=threshold)
                self.assertEqual(response.status_code, 400)
                self.assertIn("threshold", response.json())

    def test_title_and_body_are_required(self):
        self.client.force_authenticate(self.admin_user)

        for field in ("push_title", "push_body"):
            with self.subTest(field=field):
                response = self.create(**{field: "   "})
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())

    def test_overlong_copy_is_refused(self):
        self.client.force_authenticate(self.admin_user)

        self.assertEqual(self.create(push_title="x" * 101).status_code, 400)
        self.assertEqual(self.create(push_body="x" * 501).status_code, 400)

    def test_a_rule_can_be_created_paused(self):
        self.client.force_authenticate(self.admin_user)
        response = self.create(is_active=False)

        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()["is_active"])


class EvaluateOnCreateTests(AlertRuleApiTestCase):
    """A rule created for air already over it notifies now, as in the admin."""

    def setUp(self):
        super().setUp()
        self._follower(INSTALLATION_A, self.own_station, "token-a")
        self.client.force_authenticate(self.admin_user)

    @override_settings(SENSOR_ALERTS_ENABLED=True)
    def test_air_already_over_the_threshold_notifies_right_away(self):
        self._reading(self.own_station, 130)

        capture = Capture()
        with patch("api.push._post_batch", capture):
            response = self.create(threshold=120)

        self.assertEqual(response.status_code, 201)
        self.assertEqual([m["to"] for m in capture.messages], ["token-a"])
        self.assertEqual(capture.messages[0]["title"], "Aire insalubre en planta")
        self.assertTrue(response.json()["is_firing"])
        self.assertIsNotNone(response.json()["last_notified_at"])
        self.assertEqual(response.json()["recipient_devices"], 1)
        self.assertTrue(
            InstitutionAlert.objects.filter(rule_id=response.json()["id"]).exists()
        )

    @override_settings(SENSOR_ALERTS_ENABLED=True)
    def test_clean_air_notifies_nobody(self):
        self._reading(self.own_station, 30)

        capture = Capture()
        with patch("api.push._post_batch", capture):
            response = self.create(threshold=120)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(capture.messages, [])
        self.assertFalse(response.json()["is_firing"])

    @override_settings(SENSOR_ALERTS_ENABLED=True)
    def test_a_rule_created_paused_notifies_nobody(self):
        self._reading(self.own_station, 130)

        capture = Capture()
        with patch("api.push._post_batch", capture):
            response = self.create(threshold=120, is_active=False)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(capture.messages, [])

    @override_settings(SENSOR_ALERTS_ENABLED=False)
    def test_nothing_is_sent_where_alerts_are_switched_off(self):
        self._reading(self.own_station, 130)

        capture = Capture()
        with patch("api.push._post_batch", capture):
            response = self.create(threshold=120)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(capture.messages, [])

    @override_settings(SENSOR_ALERTS_ENABLED=True)
    def test_an_unreachable_push_service_does_not_lose_the_rule(self):
        self._reading(self.own_station, 130)

        with (
            patch(
                "api.push._post_batch",
                side_effect=requests.ConnectionError("expo down"),
            ),
            self.assertLogs("api.views", level="ERROR"),
        ):
            response = self.create(threshold=120)

        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()["is_firing"])
        self.assertTrue(
            InstitutionAlertRule.objects.filter(pk=response.json()["id"]).exists()
        )


class PauseResumeAlertRuleTests(AlertRuleApiTestCase):
    def test_an_admin_pauses_and_resumes_a_rule(self):
        self.client.force_authenticate(self.admin_user)

        paused = self.client.post(self.pause_url(self.own_rule))
        self.assertEqual(paused.status_code, 200)
        self.assertFalse(paused.json()["is_active"])
        self.own_rule.refresh_from_db()
        self.assertFalse(self.own_rule.is_active)

        resumed = self.client.post(self.resume_url(self.own_rule))
        self.assertEqual(resumed.status_code, 200)
        self.assertTrue(resumed.json()["is_active"])
        self.own_rule.refresh_from_db()
        self.assertTrue(self.own_rule.is_active)

    def test_pausing_twice_is_harmless(self):
        self.client.force_authenticate(self.admin_user)
        self.client.post(self.pause_url(self.own_rule))
        response = self.client.post(self.pause_url(self.own_rule))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["is_active"])

    def test_a_member_cannot_pause_or_resume(self):
        self.client.force_authenticate(self.member_user)

        self.assertEqual(
            self.client.post(self.pause_url(self.own_rule)).status_code, 403
        )
        self.own_rule.refresh_from_db()
        self.assertTrue(self.own_rule.is_active)

        self.own_rule.is_active = False
        self.own_rule.save()
        self.assertEqual(
            self.client.post(self.resume_url(self.own_rule)).status_code, 403
        )
        self.own_rule.refresh_from_db()
        self.assertFalse(self.own_rule.is_active)

    def test_another_institutions_rule_cannot_be_paused(self):
        # Including the one on the sensor both institutions lease.
        self.client.force_authenticate(self.admin_user)

        for rule in (self.other_shared_rule, self.other_rule):
            with self.subTest(rule=rule.pk):
                response = self.client.post(self.pause_url(rule))
                self.assertEqual(response.status_code, 404)
                rule.refresh_from_db()
                self.assertTrue(rule.is_active)

    def test_another_institutions_paused_rule_cannot_be_resumed(self):
        self.other_shared_rule.is_active = False
        self.other_shared_rule.save()

        self.client.force_authenticate(self.admin_user)
        response = self.client.post(self.resume_url(self.other_shared_rule))

        self.assertEqual(response.status_code, 404)
        self.other_shared_rule.refresh_from_db()
        self.assertFalse(self.other_shared_rule.is_active)

    def test_pause_is_post_only(self):
        self.client.force_authenticate(self.admin_user)
        response = self.client.get(self.pause_url(self.own_rule))

        self.assertEqual(response.status_code, 405)

    def test_rules_cannot_be_edited_or_deleted_through_the_api(self):
        self.client.force_authenticate(self.admin_user)
        url = self.detail_url(self.own_rule)

        self.assertEqual(
            self.client.patch(url, {"threshold": 10}, format="json").status_code,
            405,
        )
        self.assertEqual(self.client.delete(url).status_code, 405)

    @override_settings(SENSOR_ALERTS_ENABLED=True)
    def test_a_paused_rule_is_skipped_by_the_scheduled_sender(self):
        self._follower(INSTALLATION_A, self.own_station, "token-a")
        self._reading(self.own_station, 90)
        self.client.force_authenticate(self.admin_user)
        self.client.post(self.pause_url(self.own_rule))

        capture = Capture()
        with patch("api.push._post_batch", capture):
            send_institution_alerts()

        self.assertEqual(capture.messages, [])

        self.client.post(self.resume_url(self.own_rule))
        with patch("api.push._post_batch", capture):
            send_institution_alerts()

        self.assertEqual([m["to"] for m in capture.messages], ["token-a"])


class AlertRuleSchemaTests(AlertRuleApiTestCase):
    def test_the_endpoints_are_documented_in_the_openapi_schema(self):
        response = self.client.get(reverse("schema"))

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("/api/alert-rules/", body)
        self.assertIn("/api/alert-rules/{id}/pause/", body)
        self.assertIn("/api/alert-rules/{id}/resume/", body)
