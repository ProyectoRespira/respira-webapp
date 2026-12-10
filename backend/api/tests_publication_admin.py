"""Tests for the station publication Admin (WEB 03).

Everyone with a backoffice role can consult the catalog, the policies and
their history; only superusers can change them, always through a preview they
confirm, with a reason, and with a date when publishing.
"""

from django.contrib.admin import helpers
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import Role
from accounts.permissions import sync_role_groups

from .control import (
    SourcePublicationPolicy,
    StationPublicationPolicy,
    StationPublicationPolicyAudit,
)
from .control_fixtures import catalog_station
from .models import Regions, Stations

User = get_user_model()

CHANGELIST = "admin:api_stationcatalog_changelist"
SOURCE_SET = "admin:api_sourcepublicationpolicy_set"


class _PublicationAdminTestCase(TestCase):
    def setUp(self):
        sync_role_groups()
        self.superuser = User.objects.create_superuser(
            email="root@example.com", password="pw-Str0ng!42"
        )
        region = Regions.seed_for_tests(name="Gran Asunción", region_code="GA")
        self.fiuna = Stations.seed_for_tests(
            name="FIUNA: Campus", station_code="fiuna_1", region=region
        )
        self.fiuna_2 = Stations.seed_for_tests(
            name="FIUNA: Centro", station_code="fiuna_2", region=region
        )
        self.respira = Stations.seed_for_tests(
            name="Respira: Villa Morra", station_code="respira_1", region=region
        )
        catalog_station(self.fiuna, sources=["fiuna_airbyte"])
        catalog_station(self.fiuna_2, sources=["fiuna_airbyte"])
        catalog_station(self.respira, sources=["respira_airbyte"])

    def staff_with_role(self, slug):
        user = User.objects.create_user(
            email=f"{slug}@example.com",
            password="pw-Str0ng!42",
            role=Role.objects.get(slug=slug),
        )
        return User.objects.get(pk=user.pk)

    def action(self, action, codes, **data):
        payload = {
            "action": action,
            helpers.ACTION_CHECKBOX_NAME: codes,
            **data,
        }
        return self.client.post(reverse(CHANGELIST), payload)

    def preview_then_apply(self, action, codes, **data):
        preview = self.action(action, codes, step="preview", **data)
        self.assertEqual(preview.status_code, 200)
        self.assertIsNotNone(preview.context["preview"])
        return self.action(
            action,
            codes,
            step="apply",
            confirm="on",
            digest=preview.context["digest"],
            **data,
        )


class CatalogChangelistTests(_PublicationAdminTestCase):
    def test_absence_of_policy_is_shown_as_private(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse(CHANGELIST))

        self.assertEqual(response.status_code, 200)
        rows = {row.station_code: row for row in response.context["cl"].result_list}
        admin = response.context["cl"].model_admin
        self.assertEqual(admin.visibility(rows["respira_1"]), "Private")
        self.assertEqual(admin.decided_by(rows["respira_1"]), "Default (private)")
        self.assertContains(response, "fiuna_airbyte")

    def test_filters_by_visibility(self):
        StationPublicationPolicy.objects.create(
            station_code="fiuna_1",
            is_public=True,
            publish_from="2026-01-01T00:00:00Z",
            reason="Open.",
            updated_by="tests@example.com",
        )
        self.client.force_login(self.superuser)

        public = self.client.get(reverse(CHANGELIST), {"visibility": "public"})
        private = self.client.get(reverse(CHANGELIST), {"visibility": "private"})

        self.assertEqual(
            [row.station_code for row in public.context["cl"].result_list], ["fiuna_1"]
        )
        self.assertEqual(
            {row.station_code for row in private.context["cl"].result_list},
            {"fiuna_2", "respira_1"},
        )

    def test_the_station_page_shows_its_policy_history(self):
        self.client.force_login(self.superuser)
        self.preview_then_apply(
            "publish_stations",
            ["respira_1"],
            reason="Agreement signed.",
            publish_from="2026-01-01T00:00",
        )

        response = self.client.get(
            reverse("admin:api_stationcatalog_change", args=["respira_1"])
        )
        self.assertContains(response, "Agreement signed.")
        self.assertContains(response, "root@example.com")


class PermissionTests(_PublicationAdminTestCase):
    def test_staff_without_superuser_can_consult_but_not_change(self):
        # Superadmin is the strongest role and holds every model permission;
        # it is still not enough to publish a station.
        for slug in ("viewer", "editor", "admin", "superadmin"):
            with self.subTest(role=slug):
                self.client.force_login(self.staff_with_role(slug))

                listing = self.client.get(reverse(CHANGELIST))
                self.assertEqual(listing.status_code, 200)
                self.assertNotIn(
                    "publish_stations",
                    listing.context["cl"].model_admin.get_actions(listing.wsgi_request),
                )
                for page in (
                    "admin:api_sourcepublicationpolicy_changelist",
                    "admin:api_stationpublicationpolicy_changelist",
                    "admin:api_stationpublicationpolicyaudit_changelist",
                ):
                    self.assertEqual(self.client.get(reverse(page)).status_code, 200)

                # The action is not offered, so posting it changes nothing.
                self.action(
                    "publish_stations",
                    ["respira_1"],
                    step="apply",
                    confirm="on",
                    reason="Sneaky.",
                    publish_from="2026-01-01T00:00",
                )
                self.assertEqual(self.client.get(reverse(SOURCE_SET)).status_code, 403)
                self.assertEqual(
                    self.client.post(
                        reverse(SOURCE_SET),
                        {"source_code": "fiuna_airbyte", "visibility": "public"},
                    ).status_code,
                    403,
                )
                self.assertFalse(StationPublicationPolicy.objects.exists())
                self.assertFalse(SourcePublicationPolicy.objects.exists())

    def test_nobody_edits_policies_or_history_through_django_forms(self):
        self.client.force_login(self.superuser)
        for name in (
            "admin:api_stationcatalog_add",
            "admin:api_sourcepublicationpolicy_add",
            "admin:api_stationpublicationpolicy_add",
            "admin:api_stationpublicationpolicyaudit_add",
        ):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)


class StationActionTests(_PublicationAdminTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.superuser)

    def test_first_pass_lists_the_selection_and_asks_for_a_reason(self):
        response = self.action("publish_stations", ["respira_1"], index="0")

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "admin/api/publication/change_preview.html")
        self.assertContains(response, "Respira: Villa Morra")
        self.assertIsNone(response.context["preview"])

    def test_publishing_requires_a_date_and_a_reason(self):
        response = self.action("publish_stations", ["respira_1"], step="preview")

        form = response.context["form"]
        self.assertIn("reason", form.errors)
        self.assertIn("publish_from", form.errors)
        self.assertIsNone(response.context["preview"])

    def test_preview_shows_the_change_without_writing_it(self):
        response = self.action(
            "publish_stations",
            ["respira_1", "fiuna_1"],
            step="preview",
            reason="Agreement signed.",
            publish_from="2026-01-01T00:00",
        )

        preview = response.context["preview"]
        self.assertEqual(len(preview.changed_impacts), 2)
        self.assertContains(response, "Public from 2026-01-01 00:00 UTC")
        self.assertFalse(StationPublicationPolicy.objects.exists())

    def test_applying_requires_confirmation(self):
        preview = self.action(
            "publish_stations",
            ["respira_1"],
            step="preview",
            reason="Agreement signed.",
            publish_from="2026-01-01T00:00",
        )
        response = self.action(
            "publish_stations",
            ["respira_1"],
            step="apply",
            digest=preview.context["digest"],
            reason="Agreement signed.",
            publish_from="2026-01-01T00:00",
        )

        self.assertIn("confirm", response.context["form"].errors)
        self.assertFalse(StationPublicationPolicy.objects.exists())

    def test_confirmed_publication_writes_policy_and_audit(self):
        response = self.preview_then_apply(
            "publish_stations",
            ["respira_1", "fiuna_1"],
            reason="Agreement signed.",
            publish_from="2026-01-01T00:00",
        )

        self.assertRedirects(
            response, reverse(CHANGELIST), fetch_redirect_response=False
        )
        self.assertEqual(
            set(
                StationPublicationPolicy.objects.filter(is_public=True).values_list(
                    "station_code", flat=True
                )
            ),
            {"respira_1", "fiuna_1"},
        )
        audits = StationPublicationPolicyAudit.objects.all()
        self.assertEqual(len(audits), 2)
        for audit in audits:
            self.assertEqual(audit.actor, "root@example.com")
            self.assertEqual(audit.reason, "Agreement signed.")
            self.assertIsNone(audit.previous_is_public)
            self.assertTrue(audit.new_is_public)

    def test_a_stale_preview_is_shown_again_instead_of_applied(self):
        preview = self.action(
            "remove_station_policies",
            ["fiuna_1"],
            step="preview",
            reason="Follow the source again.",
        )
        # Someone else changes the source in the meantime.
        SourcePublicationPolicy.objects.create(
            source_code="fiuna_airbyte",
            is_public=True,
            publish_from="2026-01-01T00:00:00Z",
            reason="Open.",
            updated_by="other@example.com",
        )
        StationPublicationPolicy.objects.create(
            station_code="fiuna_1",
            is_public=False,
            reason="Held private.",
            updated_by="other@example.com",
        )

        response = self.action(
            "remove_station_policies",
            ["fiuna_1"],
            step="apply",
            confirm="on",
            digest=preview.context["digest"],
            reason="Follow the source again.",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["stale_preview"])
        self.assertTrue(StationPublicationPolicy.objects.filter(pk="fiuna_1").exists())
        self.assertFalse(StationPublicationPolicyAudit.objects.exists())

    def test_making_stations_private_takes_no_date(self):
        self.preview_then_apply(
            "publish_stations",
            ["respira_1"],
            reason="Agreement signed.",
            publish_from="2026-01-01T00:00",
        )
        response = self.preview_then_apply(
            "make_stations_private", ["respira_1"], reason="Contract ended."
        )

        self.assertEqual(response.status_code, 302)
        policy = StationPublicationPolicy.objects.get(pk="respira_1")
        self.assertFalse(policy.is_public)
        self.assertIsNone(policy.publish_from)
        latest = StationPublicationPolicyAudit.objects.order_by("-id").first()
        self.assertTrue(latest.previous_is_public)
        self.assertFalse(latest.new_is_public)


class SourcePolicyViewTests(_PublicationAdminTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.superuser)

    def post(self, **data):
        return self.client.post(reverse(SOURCE_SET), data)

    def test_sources_without_a_policy_are_listed_as_private(self):
        response = self.client.get(
            reverse("admin:api_sourcepublicationpolicy_changelist")
        )
        self.assertEqual(
            response.context["sources_without_policy"],
            [("fiuna_airbyte", 2), ("respira_airbyte", 1)],
        )
        self.assertContains(response, "Set a source policy")

    def test_the_form_labels_each_source_with_its_current_policy(self):
        response = self.client.get(reverse(SOURCE_SET), {"source": "fiuna_airbyte"})
        self.assertContains(response, "fiuna_airbyte (no policy: private)")

    def test_preview_says_how_many_stations_the_source_reaches(self):
        StationPublicationPolicy.objects.create(
            station_code="fiuna_2",
            is_public=False,
            reason="Maintenance.",
            updated_by="tests@example.com",
        )
        response = self.post(
            source_code="fiuna_airbyte",
            visibility="public",
            publish_from="2026-01-01T00:00",
            reason="Open data source.",
            step="preview",
        )

        preview = response.context["preview"]
        self.assertEqual(len(preview.impacts), 2)
        self.assertEqual(len(preview.changed_impacts), 1)
        self.assertContains(response, "This source feeds <strong>2</strong>")
        self.assertFalse(SourcePublicationPolicy.objects.exists())

    def test_publishing_a_source_requires_a_date(self):
        response = self.post(
            source_code="fiuna_airbyte",
            visibility="public",
            reason="Open data source.",
            step="preview",
        )
        self.assertIn("publish_from", response.context["form"].errors)

    def test_confirmed_source_change_is_written_with_its_audit(self):
        data = {
            "source_code": "fiuna_airbyte",
            "visibility": "public",
            "publish_from": "2026-01-01T00:00",
            "reason": "Open data source.",
        }
        preview = self.post(step="preview", **data)
        response = self.post(
            step="apply", confirm="on", digest=preview.context["digest"], **data
        )

        self.assertRedirects(
            response,
            reverse("admin:api_sourcepublicationpolicy_changelist"),
            fetch_redirect_response=False,
        )
        policy = SourcePublicationPolicy.objects.get()
        self.assertTrue(policy.is_public)
        audit = StationPublicationPolicyAudit.objects.get()
        self.assertEqual(audit.scope, "source")
        self.assertEqual(audit.target_code, "fiuna_airbyte")
        self.assertEqual(audit.actor, "root@example.com")
