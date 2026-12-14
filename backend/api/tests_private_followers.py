"""Tests for WEB 07: a private station keeps no public followers and is never pushed about.

Two layers, tested separately. Making a station private from Django removes
its public follows inside the same transaction, for station, bulk and source
changes alike, and publishing it again does not bring them back. And every
sender checks the policy again at send time, so a station hidden some other
way (the policy written outside Django, which sends no signal) still reaches
nobody, and a policy that cannot be read sends nothing to public followers.
History already sent is never deleted.

Expo is the only thing stubbed, as in the sibling sender suites.
"""

import uuid
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.admin import helpers
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.permissions import sync_role_groups

from .control import StationPublicationPolicy
from .control_fixtures import (
    LONG_AGO,
    catalog_station,
    make_private_for_tests,
    publish_for_tests,
    set_source_policy_for_tests,
)
from .models import (
    DeviceFollower,
    DeviceInstallation,
    Institution,
    InstitutionAlert,
    InstitutionAlertRule,
    InstitutionAlertRuleState,
    InstitutionContract,
    PushBroadcast,
    Regions,
    SensorAlert,
    SensorAlertState,
    StationReadingsGold,
    Stations,
)
from .publication import (
    SCOPE_SOURCE,
    SCOPE_STATION,
    PolicyChange,
    apply_policy_changes,
)
from .push import (
    POLICY_UNAVAILABLE,
    broadcast_tokens,
    catch_up_follower,
    evaluate_rule,
    send_broadcast,
    send_institution_alerts,
    send_sensor_alerts,
)
from .tests_window_helpers import UnrestrictedWindowMixin
from .views import INSTALLATION_ID_HEADER

User = get_user_model()

ACTOR = "operator@example.com"

# What an unreadable policy looks like to every reader of it.
POLICY_DOWN = patch(
    "api.public_visibility.EffectiveStationPolicy.objects.filter",
    side_effect=OperationalError("connection refused"),
)


class Capture:
    """Stands in for Expo, recording what would have been sent."""

    def __init__(self):
        self.messages: list[dict] = []

    def __call__(self, messages):
        self.messages.extend(messages)
        return [{"status": "ok", "id": f"tk-{i}"} for i in range(len(messages))]

    def recipients(self) -> list[str]:
        return sorted(message["to"] for message in self.messages)


class _FollowedStationsTestCase(TestCase):
    """Three public catalog stations, each followed by its own installation.

    ``fiuna_1`` and ``fiuna_2`` are fed by the ``fiuna_airbyte`` source and
    public through it; ``respira_1`` is fed by ``respira_airbyte`` and public
    through a station policy. Every station has bad air, so any sender that
    ignored visibility would have something to say about it.
    """

    def setUp(self):
        cache.clear()
        self.region = Regions.seed_for_tests(name="Gran Asunción", region_code="GA")
        self.fiuna = self._station("FIUNA: Campus", "fiuna_1")
        self.fiuna_2 = self._station("FIUNA: Centro", "fiuna_2")
        self.respira = self._station("Respira: Villa Morra", "respira_1")
        catalog_station(self.fiuna, sources=["fiuna_airbyte"])
        catalog_station(self.fiuna_2, sources=["fiuna_airbyte"])
        catalog_station(self.respira, sources=["respira_airbyte"])
        set_source_policy_for_tests("fiuna_airbyte", is_public=True)
        publish_for_tests(self.respira)

        self.installations = {}
        for station in (self.fiuna, self.fiuna_2, self.respira):
            self._reading(station, 165)
            self.installations[station.station_code] = self._follower(
                station, f"token-{station.station_code}"
            )

    def _station(self, name, code):
        return Stations.seed_for_tests(
            name=name, station_code=code, region=self.region, is_station_on=True
        )

    def _reading(self, station, aqi):
        return StationReadingsGold.seed_for_tests(
            station=station, date_utc=timezone.now(), aqi_pm2_5=aqi
        )

    def _follower(self, station, token, installation_id=None):
        installation, _ = DeviceInstallation.register(
            installation_id or uuid.uuid4(), push_token=token
        )
        DeviceFollower.objects.create(
            installation=installation, station_code=station.station_code
        )
        return installation

    def followed_codes(self):
        return set(DeviceFollower.objects.values_list("station_code", flat=True))

    def change(self, *changes, reason="Contract ended."):
        return apply_policy_changes(list(changes), actor=ACTOR, reason=reason)


# --- follows ------------------------------------------------------------------


class PrivateStationFollowTests(_FollowedStationsTestCase):
    """The follow endpoint, from the outside: private reads as nonexistent."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.private = self._station("Respira: Private site", "respira_2")
        make_private_for_tests(self.private)

    def follow(self, station_id):
        return self.client.post(
            reverse("device-followers"),
            {"station": station_id},
            format="json",
            headers={INSTALLATION_ID_HEADER: str(uuid.uuid4())},
        )

    def test_a_private_station_is_refused_exactly_like_a_missing_one(self):
        missing_id = 99999
        self.assertFalse(Stations.objects.filter(id=missing_id).exists())

        with patch("api.views.catch_up_follower") as catch_up:
            private = self.follow(self.private.id)
            missing = self.follow(missing_id)

        self.assertEqual(private.status_code, missing.status_code)
        # The same message, but for the id each request sent.
        self.assertEqual(
            private.content.decode().replace(str(self.private.id), "<id>"),
            missing.content.decode().replace(str(missing_id), "<id>"),
        )
        self.assertFalse(
            DeviceFollower.objects.filter(station_code="respira_2").exists()
        )
        catch_up.assert_not_called()

    def test_a_station_scheduled_for_later_cannot_be_followed_yet(self):
        publish_for_tests(self.private, publish_from=timezone.now() + timedelta(days=7))
        response = self.follow(self.private.id)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            DeviceFollower.objects.filter(station_code="respira_2").exists()
        )

    def test_an_unreadable_policy_refuses_every_follow(self):
        with POLICY_DOWN, patch("api.views.catch_up_follower") as catch_up:
            response = self.follow(self.respira.id)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(DeviceFollower.objects.count(), 3)
        catch_up.assert_not_called()


# --- privatization ---------------------------------------------------------------


class PrivatizationRemovesFollowersTests(_FollowedStationsTestCase):
    def test_making_one_station_private_removes_only_its_followers(self):
        self.change(PolicyChange(SCOPE_STATION, "respira_1", False))

        self.assertEqual(self.followed_codes(), {"fiuna_1", "fiuna_2"})
        # The installation stays: it is the device, not the follow, and it may
        # follow other stations or follow again later.
        self.assertTrue(
            DeviceInstallation.objects.filter(
                pk=self.installations["respira_1"].pk
            ).exists()
        )

    def test_a_bulk_change_removes_the_followers_of_every_station_in_it(self):
        self.change(
            PolicyChange(SCOPE_STATION, "fiuna_1", False),
            PolicyChange(SCOPE_STATION, "respira_1", False),
        )
        self.assertEqual(self.followed_codes(), {"fiuna_2"})

    def test_a_source_change_removes_the_followers_of_the_stations_it_hides(self):
        # fiuna_2 has a station policy of its own, which wins over the source.
        publish_for_tests(self.fiuna_2)

        self.change(PolicyChange(SCOPE_SOURCE, "fiuna_airbyte", False))

        self.assertEqual(self.followed_codes(), {"fiuna_2", "respira_1"})

    def test_rescheduling_publication_into_the_future_removes_them_too(self):
        self.change(
            PolicyChange(
                SCOPE_STATION,
                "respira_1",
                True,
                timezone.now() + timedelta(days=30),
            ),
            reason="Publication postponed.",
        )
        self.assertNotIn("respira_1", self.followed_codes())

    def test_publishing_again_does_not_restore_them(self):
        self.change(PolicyChange(SCOPE_STATION, "respira_1", False))
        self.change(
            PolicyChange(SCOPE_STATION, "respira_1", True, LONG_AGO),
            reason="Published again.",
        )
        self.assertNotIn("respira_1", self.followed_codes())
        self.assertEqual(self.followed_codes(), {"fiuna_1", "fiuna_2"})

    def test_publishing_a_station_removes_nobody(self):
        newcomer = self._station("Respira: Sajonia", "respira_3")
        catalog_station(newcomer, sources=["respira_airbyte"])

        self.change(
            PolicyChange(SCOPE_STATION, "respira_3", True, LONG_AGO),
            reason="Agreement signed.",
        )

        self.assertEqual(self.followed_codes(), {"fiuna_1", "fiuna_2", "respira_1"})

    def test_history_already_sent_is_kept(self):
        institution = Institution.objects.create(legal_name="Colegio Privado")
        rule = InstitutionAlertRule.objects.create(
            institution=institution,
            station=self.respira,
            threshold=50,
            push_title="Aviso",
            push_body="{station}",
        )
        SensorAlert.record("respira_1", "unhealthy", 165, 1)
        InstitutionAlert.objects.create(
            institution=institution,
            station=self.respira,
            aqi_value=165,
            alert_threshold=50,
            rule=rule,
        )
        PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_STATION,
            station=self.respira,
            push_title="Mantenimiento",
            push_body="El martes.",
            recipients=1,
        )

        self.change(PolicyChange(SCOPE_STATION, "respira_1", False))

        self.assertEqual(
            SensorAlert.objects.filter(station_code="respira_1").count(), 1
        )
        self.assertEqual(InstitutionAlert.objects.filter(rule=rule).count(), 1)
        self.assertEqual(PushBroadcast.objects.filter(station=self.respira).count(), 1)
        # The rule itself is configuration, not followers: left as it was.
        rule.refresh_from_db()
        self.assertTrue(rule.is_active)

    def test_what_the_removed_followers_were_told_is_forgotten(self):
        institution = Institution.objects.create(legal_name="Colegio Privado")
        rule = InstitutionAlertRule.objects.create(
            institution=institution,
            station=self.respira,
            threshold=50,
            push_title="Aviso",
            push_body="{station}",
        )
        InstitutionAlertRuleState.objects.create(
            rule=rule, is_firing=True, last_aqi=165
        )
        SensorAlertState.objects.create(
            station_code="respira_1",
            last_level="unhealthy",
            last_alerted_level="unhealthy",
        )
        SensorAlertState.objects.create(
            station_code="fiuna_1",
            last_level="unhealthy",
            last_alerted_level="unhealthy",
        )

        self.change(PolicyChange(SCOPE_STATION, "respira_1", False))

        state = SensorAlertState.objects.get(station_code="respira_1")
        self.assertEqual(state.last_alerted_level, "")
        # What was read is still true; only what followers believed is gone.
        self.assertEqual(state.last_level, "unhealthy")
        self.assertFalse(InstitutionAlertRuleState.objects.get(rule=rule).is_firing)
        self.assertEqual(
            SensorAlertState.objects.get(station_code="fiuna_1").last_alerted_level,
            "unhealthy",
        )

    def test_a_failure_removing_them_rolls_the_policy_change_back(self):
        with patch(
            "api.public_followers.DeviceFollower.objects.filter",
            side_effect=OperationalError("lost connection"),
        ):
            with self.assertRaises(OperationalError):
                self.change(PolicyChange(SCOPE_STATION, "respira_1", False))

        self.assertIn("respira_1", self.followed_codes())
        self.assertTrue(StationPublicationPolicy.objects.get(pk="respira_1").is_public)


class PrivatizationFromTheAdminTests(_FollowedStationsTestCase):
    """The same, through the Admin screens an operator actually uses."""

    def setUp(self):
        super().setUp()
        sync_role_groups()
        superuser = User.objects.create_superuser(
            email="root@example.com", password="pw-Str0ng!42"
        )
        self.client.force_login(superuser)

    def _bulk(self, action, codes, **data):
        url = reverse("admin:api_stationcatalog_changelist")
        payload = {"action": action, helpers.ACTION_CHECKBOX_NAME: codes, **data}
        preview = self.client.post(url, {**payload, "step": "preview"})
        self.assertEqual(preview.status_code, 200)
        return self.client.post(
            url,
            {
                **payload,
                "step": "apply",
                "confirm": "on",
                "digest": preview.context["digest"],
            },
        )

    def test_the_bulk_action_removes_followers_at_once(self):
        response = self._bulk(
            "make_stations_private",
            ["fiuna_1", "respira_1"],
            reason="Contracts ended.",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.followed_codes(), {"fiuna_2"})

    def test_the_source_form_removes_followers_at_once(self):
        url = reverse("admin:api_sourcepublicationpolicy_set")
        data = {
            "source_code": "fiuna_airbyte",
            "visibility": "private",
            "reason": "Source agreement ended.",
        }
        preview = self.client.post(url, {**data, "step": "preview"})
        self.assertEqual(preview.status_code, 200)
        response = self.client.post(
            url,
            {
                **data,
                "step": "apply",
                "confirm": "on",
                "digest": preview.context["digest"],
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.followed_codes(), {"respira_1"})


# --- senders --------------------------------------------------------------------


@override_settings(SENSOR_ALERTS_ENABLED=True)
class SendersSkipPrivateStationsTests(
    UnrestrictedWindowMixin, _FollowedStationsTestCase
):
    """Policies written behind Django's back: the follows are still there.

    ``make_private_for_tests`` writes the policy directly, as respira-data or
    a SQL session would, so no signal fires and no follower is removed. The
    senders are the only thing standing between those follows and a push.
    """

    def setUp(self):
        super().setUp()
        make_private_for_tests(self.respira)
        self.institution = Institution.objects.create(legal_name="Colegio Privado")
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.respira,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )

    def _rule(self, station):
        return InstitutionAlertRule.objects.create(
            institution=self.institution,
            station=station,
            threshold=50,
            push_title="Aviso del colegio",
            push_body="{station} supera el umbral.",
        )

    def test_level_alerts_skip_the_private_station(self):
        capture = Capture()
        with patch("api.push._post_batch", side_effect=capture):
            result = send_sensor_alerts()

        self.assertEqual(capture.recipients(), ["token-fiuna_1", "token-fiuna_2"])
        self.assertEqual(result.errors, [])
        self.assertFalse(SensorAlert.objects.filter(station_code="respira_1").exists())
        self.assertFalse(
            SensorAlertState.objects.filter(station_code="respira_1").exists()
        )

    def test_a_station_hidden_during_the_run_is_not_sent(self):
        capture = Capture()
        with (
            patch("api.push._post_batch", side_effect=capture),
            patch("api.push._is_public_now", return_value=False),
        ):
            result = send_sensor_alerts()

        self.assertEqual(capture.messages, [])
        self.assertEqual(result.alerted_stations, 0)
        # Nothing was announced, so nothing is remembered as announced.
        self.assertFalse(
            SensorAlertState.objects.exclude(last_alerted_level="").exists()
        )

    def test_level_alerts_send_nothing_when_the_policy_is_unreadable(self):
        capture = Capture()
        with POLICY_DOWN, patch("api.push._post_batch", side_effect=capture):
            result = send_sensor_alerts()

        self.assertEqual(capture.messages, [])
        self.assertEqual(result.errors, [POLICY_UNAVAILABLE])
        self.assertFalse(SensorAlertState.objects.exists())

    def test_an_institutional_rule_on_a_private_station_is_skipped(self):
        rule = self._rule(self.respira)
        public_rule = self._rule(self.fiuna)

        capture = Capture()
        with patch("api.push._post_batch", side_effect=capture):
            result = send_institution_alerts()

        self.assertEqual(capture.recipients(), ["token-fiuna_1"])
        self.assertEqual(result.considered, 1)
        self.assertFalse(InstitutionAlert.objects.filter(rule=rule).exists())
        self.assertTrue(InstitutionAlert.objects.filter(rule=public_rule).exists())
        self.assertFalse(InstitutionAlertRuleState.objects.filter(rule=rule).exists())
        rule.refresh_from_db()
        self.assertTrue(rule.is_active)

    def test_evaluating_a_rule_on_a_private_station_does_nothing(self):
        # The path the Admin takes when a rule is saved.
        rule = self._rule(self.respira)
        with patch("api.push._post_batch") as post:
            self.assertIsNone(evaluate_rule(rule))
        post.assert_not_called()

    def test_a_skipped_rule_resumes_when_the_station_is_published_again(self):
        rule = self._rule(self.respira)
        with patch("api.push._post_batch", side_effect=Capture()):
            send_institution_alerts()
        publish_for_tests(self.respira)

        capture = Capture()
        with patch("api.push._post_batch", side_effect=capture):
            send_institution_alerts()

        self.assertIn("token-respira_1", capture.recipients())
        self.assertTrue(InstitutionAlert.objects.filter(rule=rule).exists())

    def test_rules_send_nothing_when_the_policy_is_unreadable(self):
        self._rule(self.fiuna)
        with POLICY_DOWN, patch("api.push._post_batch") as post:
            result = send_institution_alerts()
            self.assertIsNone(evaluate_rule(InstitutionAlertRule.objects.get()))

        post.assert_not_called()
        self.assertEqual(result.errors, [POLICY_UNAVAILABLE])
        self.assertFalse(InstitutionAlert.objects.exists())

    def test_catch_up_is_not_sent_about_a_private_station(self):
        installation = self.installations["respira_1"]
        with patch("api.push._post_batch") as post:
            self.assertFalse(catch_up_follower(installation, self.respira))
            with POLICY_DOWN:
                self.assertFalse(
                    catch_up_follower(self.installations["fiuna_1"], self.fiuna)
                )
        post.assert_not_called()
        self.assertFalse(SensorAlert.objects.exists())

    def test_a_broadcast_about_a_private_station_reaches_nobody(self):
        broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_STATION,
            station=self.respira,
            push_title="Mantenimiento",
            push_body="El martes.",
        )
        with patch("api.push._post_batch") as post:
            delivery = send_broadcast(broadcast)

        post.assert_not_called()
        self.assertEqual(delivery.accepted, 0)
        # The attempt itself stays on record.
        broadcast.refresh_from_db()
        self.assertEqual(broadcast.recipients, 0)

    def test_an_institution_broadcast_reaches_only_its_public_stations(self):
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.fiuna,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
        )
        broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_INSTITUTION,
            institution=self.institution,
            push_title="Sin clases",
            push_body="Mañana.",
        )
        self.assertEqual(broadcast_tokens(broadcast), ["token-fiuna_1"])

    def test_station_and_institution_broadcasts_reach_nobody_when_unreadable(self):
        station_broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_STATION,
            station=self.fiuna,
            push_title="Mantenimiento",
            push_body="El martes.",
        )
        institution_broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_INSTITUTION,
            institution=self.institution,
            push_title="Sin clases",
            push_body="Mañana.",
        )
        with POLICY_DOWN:
            self.assertEqual(broadcast_tokens(station_broadcast), [])
            self.assertEqual(broadcast_tokens(institution_broadcast), [])

    def test_a_platform_wide_broadcast_is_not_about_any_station(self):
        # No station data in it, so visibility does not decide its audience.
        broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_ALL,
            push_title="Nueva versión",
            push_body="Actualizá la app.",
        )
        self.assertEqual(
            sorted(broadcast_tokens(broadcast)),
            ["token-fiuna_1", "token-fiuna_2", "token-respira_1"],
        )
