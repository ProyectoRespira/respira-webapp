"""Tests for the respira_control reflection and the publication write path (WEB 03).

Covers ``api/control.py`` (the models), ``0037_respira_control`` (state-only,
with a dev-only copy of the schema) and ``api/publication.py`` (policy and
audit written together, previews computed by the view itself). The Admin on
top of it is covered in tests_publication_admin.py.
"""

import importlib
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from .control import (
    EffectiveStationPolicy,
    SourcePublicationPolicy,
    StationCatalog,
    StationPublicationPolicy,
    StationPublicationPolicyAudit,
)
from .control_fixtures import catalog_station, set_source_policy_for_tests
from .models import Regions, Stations
from .publication import (
    SCOPE_SOURCE,
    SCOPE_STATION,
    PolicyChange,
    apply_policy_changes,
    preview_policy_changes,
    station_visibility_changed,
)

migration_0037 = importlib.import_module("api.migrations.0037_respira_control")

ACTOR = "operator@example.com"
PUBLISH_FROM = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)


class _FakeCursor:
    """Just enough of a cursor for ``_create_for_dev_databases``."""

    def __init__(self, owners, current_user="respira"):
        self.owners = owners
        self.current_user = current_user
        self.executed = []
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append(sql)
        if "pg_namespace" in sql:
            owner = self.owners.get(params[0])
            self._result = (owner,) if owner else None
        elif "current_user" in sql:
            self._result = (self.current_user,)
        else:
            self._result = None

    def fetchone(self):
        return self._result


class _FakeSchemaEditor:
    def __init__(self, cursor, vendor="postgresql"):
        class _Connection:
            pass

        self.connection = _Connection()
        self.connection.vendor = vendor
        self.connection.cursor = lambda: cursor


class DevOnlySchemaCreationTests(SimpleTestCase):
    """0037 must never create respira_control where respira-data owns it."""

    def _run(self, owners, vendor="postgresql"):
        cursor = _FakeCursor(owners)
        migration_0037._create_for_dev_databases(
            None, _FakeSchemaEditor(cursor, vendor=vendor)
        )
        return [sql for sql in cursor.executed if "CREATE" in sql]

    def test_creates_the_schema_on_a_database_the_webapp_built(self):
        # respira_gold owned by the migrating role: 0019 created it, so no
        # pipeline exists here to compete with.
        created = self._run({"respira_gold": "respira"})
        self.assertEqual(len(created), 1)
        self.assertIn("CREATE SCHEMA respira_control", created[0])

    def test_leaves_a_deployed_database_alone(self):
        # dbt created respira_gold, so the pipeline user owns it. Whether or
        # not respira_control exists yet, the webapp creates nothing.
        self.assertEqual(self._run({"respira_gold": "dbtuser"}), [])

    def test_never_touches_an_existing_respira_control(self):
        owners = {"respira_gold": "respira", "respira_control": "respira"}
        self.assertEqual(self._run(owners), [])

    def test_does_nothing_without_respira_gold(self):
        self.assertEqual(self._run({}), [])

    def test_does_nothing_off_postgresql(self):
        self.assertEqual(self._run({"respira_gold": "respira"}, vendor="sqlite"), [])

    def test_migration_writes_no_station_or_policy_data(self):
        # Policies and station ids are per-environment data, never migrations.
        self.assertNotIn("INSERT", migration_0037.DEV_DDL.upper())
        source = open(migration_0037.__file__).read()
        self.assertNotIn("respira_19", source)
        self.assertNotIn("_airbyte", source)


class _CatalogTestCase(TestCase):
    """Three catalog stations: two fed by an open source, one by Respira's."""

    def setUp(self):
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

    def effective(self, station):
        return EffectiveStationPolicy.objects.get(station_code=station.station_code)

    def publish(self, *stations, publish_from=PUBLISH_FROM, reason="Open data."):
        return apply_policy_changes(
            [
                PolicyChange(SCOPE_STATION, s.station_code, True, publish_from)
                for s in stations
            ],
            actor=ACTOR,
            reason=reason,
        )


class EffectivePolicyViewTests(_CatalogTestCase):
    """The dev copy of the view behaves as the contract says."""

    def test_a_station_without_any_policy_is_private_by_default(self):
        row = self.effective(self.fiuna)
        self.assertFalse(row.is_public)
        self.assertIsNone(row.publish_from)
        self.assertEqual(row.decision_source, "default")

    def test_a_public_source_publishes_its_stations(self):
        set_source_policy_for_tests("fiuna_airbyte", is_public=True)
        row = self.effective(self.fiuna)
        self.assertTrue(row.is_public)
        self.assertEqual(row.decision_source, "source")

    def test_a_station_policy_wins_over_its_source(self):
        set_source_policy_for_tests("fiuna_airbyte", is_public=True)
        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, "fiuna_1", False)],
            actor=ACTOR,
            reason="Sensor under maintenance.",
        )
        self.assertFalse(self.effective(self.fiuna).is_public)
        self.assertTrue(self.effective(self.fiuna_2).is_public)


class ApplyPolicyChangesTests(_CatalogTestCase):
    def test_publishing_writes_the_policy_and_its_audit_together(self):
        result = self.publish(self.respira, reason="Agreement signed.")

        policy = StationPublicationPolicy.objects.get(pk="respira_1")
        self.assertTrue(policy.is_public)
        self.assertEqual(policy.publish_from, PUBLISH_FROM)
        self.assertEqual(policy.updated_by, ACTOR)
        self.assertEqual(policy.reason, "Agreement signed.")

        audit = StationPublicationPolicyAudit.objects.get()
        self.assertEqual(audit.scope, SCOPE_STATION)
        self.assertEqual(audit.target_code, "respira_1")
        self.assertIsNone(audit.previous_is_public)
        self.assertIsNone(audit.previous_publish_from)
        self.assertTrue(audit.new_is_public)
        self.assertEqual(audit.new_publish_from, PUBLISH_FROM)
        self.assertEqual(audit.actor, ACTOR)
        self.assertEqual(audit.reason, "Agreement signed.")
        # One transaction clock for both rows.
        self.assertEqual(audit.changed_at, policy.updated_at)

        self.assertEqual(len(result.changed_impacts), 1)
        self.assertTrue(self.effective(self.respira).is_public)

    def test_the_audit_records_the_state_it_replaced(self):
        self.publish(self.respira)
        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, "respira_1", False)],
            actor="other@example.com",
            reason="Contract ended.",
        )

        latest = StationPublicationPolicyAudit.objects.order_by("-id").first()
        self.assertTrue(latest.previous_is_public)
        self.assertEqual(latest.previous_publish_from, PUBLISH_FROM)
        self.assertFalse(latest.new_is_public)
        self.assertIsNone(latest.new_publish_from)
        self.assertEqual(latest.actor, "other@example.com")
        # A private policy keeps no date behind.
        self.assertIsNone(
            StationPublicationPolicy.objects.get(pk="respira_1").publish_from
        )

    def test_an_update_refreshes_updated_at(self):
        self.publish(self.respira)
        StationPublicationPolicy.objects.filter(pk="respira_1").update(
            updated_at=timezone.now() - timedelta(days=30)
        )
        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, "respira_1", False)],
            actor=ACTOR,
            reason="Contract ended.",
        )
        policy = StationPublicationPolicy.objects.get(pk="respira_1")
        # `updated_at` is the database's transaction time and this is the
        # app's clock; a day of slack absorbs any drift between the two (a
        # Docker VM clock can lag minutes behind) while still telling a
        # refreshed value from the backdated one.
        self.assertGreater(policy.updated_at, timezone.now() - timedelta(days=1))

    def test_removing_a_station_policy_is_audited_as_removed(self):
        set_source_policy_for_tests("fiuna_airbyte", is_public=True)
        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, "fiuna_1", False)],
            actor=ACTOR,
            reason="Maintenance.",
        )
        result = apply_policy_changes(
            [PolicyChange(SCOPE_STATION, "fiuna_1", None)],
            actor=ACTOR,
            reason="Back in service.",
        )

        self.assertFalse(StationPublicationPolicy.objects.filter(pk="fiuna_1").exists())
        latest = StationPublicationPolicyAudit.objects.order_by("-id").first()
        self.assertFalse(latest.previous_is_public)
        self.assertIsNone(latest.new_is_public)
        # Following its source again, the station is public.
        self.assertTrue(result.impacts[0].after.is_public)
        self.assertEqual(result.impacts[0].after.decision_source, "source")

    def test_an_identical_policy_is_skipped_without_an_audit_row(self):
        self.publish(self.respira)
        result = self.publish(self.respira)

        self.assertEqual(result.unchanged_policies, ("respira_1",))
        self.assertEqual(StationPublicationPolicyAudit.objects.count(), 1)

    def test_publishing_without_a_date_is_refused(self):
        with self.assertRaises(ValidationError):
            self.publish(self.respira, publish_from=None)
        self.assertFalse(StationPublicationPolicy.objects.exists())
        self.assertFalse(StationPublicationPolicyAudit.objects.exists())

    def test_a_blank_reason_is_refused(self):
        with self.assertRaises(ValidationError):
            self.publish(self.respira, reason="   ")
        self.assertFalse(StationPublicationPolicy.objects.exists())

    def test_a_code_outside_the_catalog_cannot_be_published(self):
        with self.assertRaises(ValidationError):
            apply_policy_changes(
                [PolicyChange(SCOPE_STATION, "respira_typo", True, PUBLISH_FROM)],
                actor=ACTOR,
                reason="Typo.",
            )
        self.assertFalse(StationPublicationPolicy.objects.exists())

    def test_source_policies_are_set_private_not_removed(self):
        with self.assertRaises(ValidationError):
            apply_policy_changes(
                [PolicyChange(SCOPE_SOURCE, "fiuna_airbyte", None)],
                actor=ACTOR,
                reason="Remove.",
            )

    def test_a_failed_audit_write_leaves_no_policy_behind(self):
        with patch.object(
            StationPublicationPolicyAudit.objects,
            "create",
            side_effect=DatabaseError("audit unavailable"),
        ):
            with self.assertRaises(DatabaseError):
                self.publish(self.respira)
        self.assertFalse(StationPublicationPolicy.objects.exists())

    def test_the_audit_is_append_only_in_the_database(self):
        self.publish(self.respira)
        audit = StationPublicationPolicyAudit.objects.get()
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                StationPublicationPolicyAudit.objects.filter(pk=audit.pk).update(
                    reason="Rewritten."
                )
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                StationPublicationPolicyAudit.objects.filter(pk=audit.pk).delete()

    def test_a_source_change_reaches_every_station_it_feeds(self):
        result = apply_policy_changes(
            [PolicyChange(SCOPE_SOURCE, "fiuna_airbyte", True, PUBLISH_FROM)],
            actor=ACTOR,
            reason="Open data source.",
        )

        self.assertEqual(
            {impact.station_code for impact in result.changed_impacts},
            {"fiuna_1", "fiuna_2"},
        )
        audit = StationPublicationPolicyAudit.objects.get()
        self.assertEqual(audit.scope, SCOPE_SOURCE)
        self.assertEqual(audit.target_code, "fiuna_airbyte")
        self.assertTrue(SourcePublicationPolicy.objects.get().is_public)
        self.assertFalse(self.effective(self.respira).is_public)


class VisibilitySignalTests(_CatalogTestCase):
    """The hook WEB 07 connects to: sent inside the change's transaction."""

    def test_sent_with_the_stations_whose_decision_changed(self):
        received = []

        def receiver(sender, impacts, actor, reason, **kwargs):
            received.append(([i.station_code for i in impacts], actor, reason))

        station_visibility_changed.connect(receiver)
        self.addCleanup(station_visibility_changed.disconnect, receiver)

        self.publish(self.respira, reason="Agreement signed.")
        self.publish(self.respira)  # identical: nothing changes, nothing sent

        self.assertEqual(received, [(["respira_1"], ACTOR, "Agreement signed.")])

    def test_a_failing_receiver_rolls_the_change_back(self):
        def receiver(**kwargs):
            raise RuntimeError("followers could not be removed")

        station_visibility_changed.connect(receiver)
        self.addCleanup(station_visibility_changed.disconnect, receiver)

        with self.assertRaises(RuntimeError):
            self.publish(self.respira)
        self.assertFalse(StationPublicationPolicy.objects.exists())
        self.assertFalse(StationPublicationPolicyAudit.objects.exists())


class PreviewPolicyChangesTests(_CatalogTestCase):
    def test_a_preview_writes_nothing(self):
        preview = preview_policy_changes(
            [PolicyChange(SCOPE_STATION, "respira_1", True, PUBLISH_FROM)],
            actor=ACTOR,
            reason="Agreement signed.",
        )

        self.assertTrue(preview.impacts[0].after.is_public)
        self.assertFalse(preview.impacts[0].before.is_public)
        self.assertFalse(StationPublicationPolicy.objects.exists())
        self.assertFalse(StationPublicationPolicyAudit.objects.exists())
        self.assertFalse(self.effective(self.respira).is_public)

    def test_a_source_preview_counts_the_stations_it_changes(self):
        # fiuna_2 is held private by its own policy, which outranks the source.
        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, "fiuna_2", False)],
            actor=ACTOR,
            reason="Maintenance.",
        )
        preview = preview_policy_changes(
            [PolicyChange(SCOPE_SOURCE, "fiuna_airbyte", True, PUBLISH_FROM)],
            actor=ACTOR,
            reason="Open data source.",
        )

        self.assertEqual(len(preview.impacts), 2)
        self.assertEqual(
            [impact.station_code for impact in preview.changed_impacts], ["fiuna_1"]
        )

    def test_the_digest_changes_when_the_state_does(self):
        changes = [PolicyChange(SCOPE_SOURCE, "fiuna_airbyte", True, PUBLISH_FROM)]
        before = preview_policy_changes(changes, actor=ACTOR, reason="Open.").digest()
        apply_policy_changes(
            [PolicyChange(SCOPE_STATION, "fiuna_2", False)],
            actor=ACTOR,
            reason="Maintenance.",
        )
        after = preview_policy_changes(changes, actor=ACTOR, reason="Open.").digest()
        self.assertNotEqual(before, after)


class ControlModelTests(TestCase):
    def test_catalog_lists_air_quality_stations_with_their_sources(self):
        region = Regions.seed_for_tests(name="Gran Asunción", region_code="GA")
        station = Stations.seed_for_tests(
            name="FIUNA: Campus", station_code="fiuna_1", region=region
        )
        catalog_station(station, sources=["fiuna_airbyte", "airelibre_airbyte"])

        row = StationCatalog.objects.get()
        self.assertEqual(row.station_id, station.id)
        self.assertEqual(row.source_codes, ["airelibre_airbyte", "fiuna_airbyte"])
        self.assertTrue(
            StationCatalog.objects.filter(
                source_codes__contains=["fiuna_airbyte"]
            ).exists()
        )

    def test_the_control_schema_is_on_the_search_path(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('search_path')")
            self.assertIn("respira_control", cursor.fetchone()[0])
