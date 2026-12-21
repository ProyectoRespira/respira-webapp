"""Tests for the station_code backfill and the cutover gate (WEB 01).

The registry lives in ``respira_control``, which respira-data provisions.
Since 0037 the test database has a dev copy of it, created empty by that
migration; an empty registry reads as "initial load not run yet", which is
what the tests without one rely on. Each test that needs entries writes them
inside its own transaction, so they disappear with the rollback. On a
database without the schema (before 0037), a minimal copy is created there
instead, transactionally too.
"""

from datetime import date
from io import StringIO

from django.core.management import CommandError, call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase

from . import station_codes
from .forms import InstitutionAlertRuleForm
from .models import (
    ActionLog,
    Institution,
    InstitutionAlert,
    InstitutionAlertRule,
    InstitutionContract,
    PushBroadcast,
    StationDetails,
    Stations,
)
from .station_codes import Status


def create_registry(pairs=()):
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('respira_control.station_id_registry')")
        if cursor.fetchone()[0] is None:
            cursor.execute("CREATE SCHEMA IF NOT EXISTS respira_control")
            cursor.execute(
                "CREATE TABLE respira_control.station_id_registry ("
                " station_code varchar(255) PRIMARY KEY,"
                " station_id bigint NOT NULL UNIQUE,"
                " first_seen_at timestamptz NOT NULL DEFAULT now(),"
                " retired_at timestamptz NULL)"
            )
    register(*pairs)


def register(*pairs):
    with connection.cursor() as cursor:
        for code, station_id in pairs:
            cursor.execute(
                "INSERT INTO respira_control.station_id_registry"
                " (station_code, station_id) VALUES (%s, %s)",
                [code, station_id],
            )


class StationCodeTestCase(TestCase):
    def setUp(self):
        self.villa_morra = Stations.seed_for_tests(
            id=101, name="Villa Morra", station_code="respira_vm"
        )
        self.recoleta = Stations.seed_for_tests(
            id=102, name="Recoleta", station_code="respira_rc"
        )
        self.institution = Institution.objects.create(legal_name="Hospital Bautista")

    def contract(self, station_id, station_code="", **kwargs):
        # Written the way a row looked before the cutover: an id, plus
        # whatever code the backfill (or an admin edit since) left on it. The
        # code goes in with `update`, since `save` now derives the id from it.
        contract = InstitutionContract.objects.create(
            institution=self.institution,
            station_id=station_id,
            start_date=date(2026, 1, 1),
            **kwargs,
        )
        if station_code:
            InstitutionContract.objects.filter(pk=contract.pk).update(
                station_code=station_code
            )
            contract.refresh_from_db()
        return contract

    def resolution(self, obj):
        (match,) = [
            r
            for r in station_codes.plan()
            if r.model == type(obj).__name__ and r.pk == obj.pk
        ]
        return match


class ResolveTests(StationCodeTestCase):
    def test_a_blank_code_is_filled_from_the_registry(self):
        create_registry([("respira_vm", 101)])
        contract = self.contract(101)

        r = self.resolution(contract)
        self.assertEqual((r.status, r.target_code), (Status.FILL, "respira_vm"))

    def test_a_station_gold_no_longer_lists_still_resolves(self):
        # A retired station keeps its registry row; its contract must not lose
        # its station just because gold stopped listing it.
        create_registry([("respira_vm", 101), ("respira_old", 7)])
        contract = self.contract(7)

        r = self.resolution(contract)
        self.assertEqual((r.status, r.target_code), (Status.FILL, "respira_old"))

    def test_an_id_the_registry_does_not_know_is_missing(self):
        create_registry([("respira_vm", 101)])
        contract = self.contract(102)

        r = self.resolution(contract)
        self.assertEqual(r.status, Status.MISSING)
        self.assertIsNone(r.target_code)

    def test_without_a_registry_nothing_resolves_from_gold_alone(self):
        # Gold lists respira_vm for id 101, but before the registry that id
        # was a row_number(): taking it would be a mapping by position.
        contract = self.contract(101)

        r = self.resolution(contract)
        self.assertEqual(r.status, Status.MISSING)
        # The test database's registry is 0037's empty dev copy; without
        # 0037 there is no schema at all. Either way, nothing resolves.
        self.assertIn("registry unavailable", r.reason)

    def test_an_empty_registry_counts_as_unavailable(self):
        create_registry()
        contract = self.contract(101)

        r = self.resolution(contract)
        self.assertEqual(r.status, Status.MISSING)
        self.assertIn("initial load", r.reason)

    def test_gold_and_registry_disagreeing_about_the_id_is_ambiguous(self):
        create_registry([("respira_other", 101)])
        contract = self.contract(101)

        r = self.resolution(contract)
        self.assertEqual(r.status, Status.AMBIGUOUS)
        self.assertIsNone(r.target_code)

    def test_gold_listing_the_code_under_another_id_is_ambiguous(self):
        # The registry puts respira_vm on 103, which gold does not list, while
        # gold shows respira_vm on 101: gold was built from another numbering.
        create_registry([("respira_vm", 103)])
        contract = self.contract(103)

        r = self.resolution(contract)
        self.assertEqual(r.status, Status.AMBIGUOUS)
        self.assertIn("under another id", r.reason)

    def test_a_code_matching_the_registry_is_ok(self):
        create_registry([("respira_vm", 101)])
        contract = self.contract(101, station_code="respira_vm")

        self.assertEqual(self.resolution(contract).status, Status.OK)

    def test_a_code_for_another_station_is_stale(self):
        # The station was changed in the admin after the backfill ran.
        create_registry([("respira_vm", 101), ("respira_rc", 102)])
        contract = self.contract(102, station_code="respira_vm")

        r = self.resolution(contract)
        self.assertEqual((r.status, r.target_code), (Status.STALE, "respira_rc"))

    def test_a_broadcast_without_a_station_is_left_out(self):
        create_registry([("respira_vm", 101)])
        PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_ALL, push_title="t", push_body="b"
        )

        self.assertEqual(station_codes.plan(), [])

    def test_the_registry_read_leaves_the_transaction_usable(self):
        station_codes.read_registry()

        # A failed statement would make this raise InFailedSqlTransaction.
        self.assertTrue(Institution.objects.exists())


class ApplyTests(StationCodeTestCase):
    def test_apply_writes_every_model_and_is_idempotent(self):
        create_registry([("respira_vm", 101)])
        rule = InstitutionAlertRule.objects.create(
            institution=self.institution,
            station_id=101,
            threshold=50,
            push_title="t",
            push_body="b",
        )
        alert = InstitutionAlert.objects.create(
            institution=self.institution, station_id=101, aqi_value=120
        )
        rows = [
            StationDetails.objects.create(station_id=101),
            self.contract(101),
            rule,
            alert,
            PushBroadcast.objects.create(
                scope=PushBroadcast.SCOPE_STATION,
                station_id=101,
                push_title="t",
                push_body="b",
            ),
            ActionLog.objects.create(
                institution=self.institution, station_id=101, note="Closed windows"
            ),
        ]

        written, skipped = station_codes.apply(station_codes.plan())
        self.assertEqual((written, skipped), (6, 0))
        for row in rows:
            row.refresh_from_db()
            self.assertEqual(row.station_code, "respira_vm", type(row).__name__)

        self.assertEqual(station_codes.apply(station_codes.plan()), (0, 0))

    def test_apply_does_not_touch_updated_at(self):
        create_registry([("respira_vm", 101)])
        contract = self.contract(101)
        before = contract.updated_at

        station_codes.apply(station_codes.plan())

        contract.refresh_from_db()
        self.assertEqual(contract.updated_at, before)

    def test_stale_rows_are_kept_unless_asked(self):
        create_registry([("respira_vm", 101), ("respira_rc", 102)])
        contract = self.contract(102, station_code="respira_vm")

        station_codes.apply(station_codes.plan())
        contract.refresh_from_db()
        self.assertEqual(contract.station_code, "respira_vm")

        station_codes.apply(station_codes.plan(), include_stale=True)
        contract.refresh_from_db()
        self.assertEqual(contract.station_code, "respira_rc")

    def test_ambiguous_and_missing_rows_are_never_written(self):
        create_registry([("respira_other", 101)])
        ambiguous = self.contract(101)
        missing = self.contract(102)

        station_codes.apply(station_codes.plan(), include_stale=True)

        for contract in (ambiguous, missing):
            contract.refresh_from_db()
            self.assertEqual(contract.station_code, "")

    def test_a_row_edited_after_planning_is_skipped(self):
        create_registry([("respira_vm", 101), ("respira_rc", 102)])
        contract = self.contract(101)
        resolutions = station_codes.plan()

        InstitutionContract.objects.filter(pk=contract.pk).update(station_id=102)
        self.assertEqual(station_codes.apply(resolutions), (0, 1))

        contract.refresh_from_db()
        self.assertEqual(contract.station_code, "")


class CutoverGateTests(StationCodeTestCase):
    def test_an_empty_database_passes_without_a_registry(self):
        # CI and a fresh dev database: nothing to resolve, nothing to block.
        station_codes.assert_cutover_ready()

    def test_unresolved_contracts_details_and_rules_block(self):
        create_registry([("respira_vm", 101)])
        contract = self.contract(102)
        details = StationDetails.objects.create(station_id=102)

        with self.assertRaises(station_codes.CutoverBlocked) as raised:
            station_codes.assert_cutover_ready()

        message = str(raised.exception)
        self.assertIn(f"InstitutionContract: 1 missing (pk {contract.pk})", message)
        self.assertIn(f"StationDetails: 1 missing (pk {details.pk})", message)

    def test_a_stale_contract_blocks(self):
        create_registry([("respira_vm", 101), ("respira_rc", 102)])
        self.contract(102, station_code="respira_vm")

        with self.assertRaises(station_codes.CutoverBlocked):
            station_codes.assert_cutover_ready()

    def test_history_does_not_block(self):
        create_registry([("respira_vm", 101)])
        ActionLog.objects.create(
            institution=self.institution, station_id=102, note="Closed windows"
        )
        InstitutionAlert.objects.create(
            institution=self.institution, station_id=102, aqi_value=120
        )

        station_codes.assert_cutover_ready()

    def test_the_gate_passes_once_backfilled(self):
        create_registry([("respira_vm", 101)])
        self.contract(101)

        station_codes.apply(station_codes.plan())

        station_codes.assert_cutover_ready()

    def test_the_message_never_names_a_station_code(self):
        # It ends up in CI logs, and the code may be a private station's.
        create_registry([("respira_vm", 101), ("respira_rc", 102)])
        self.contract(102, station_code="respira_vm")

        with self.assertRaises(station_codes.CutoverBlocked) as raised:
            station_codes.assert_cutover_ready()

        self.assertNotIn("respira_", str(raised.exception))

    def test_the_gate_works_with_a_migrations_historical_models(self):
        # The cutover calls it from a RunPython, with the apps it is handed.
        create_registry([("respira_vm", 101)])
        self.contract(102)
        apps = (
            MigrationLoader(connection)
            .project_state(("api", "0036_station_code_on_operational_models"))
            .apps
        )

        with self.assertRaises(station_codes.CutoverBlocked):
            station_codes.assert_cutover_ready(apps)


class CommandTests(StationCodeTestCase):
    def run_command(self, *args):
        out = StringIO()
        call_command("backfill_station_codes", *args, stdout=out)
        return out.getvalue()

    def test_without_apply_nothing_is_written(self):
        create_registry([("respira_vm", 101)])
        contract = self.contract(101)

        output = self.run_command()

        contract.refresh_from_db()
        self.assertEqual(contract.station_code, "")
        self.assertIn("Not ready for the cutover", output)

    def test_apply_then_check_passes(self):
        create_registry([("respira_vm", 101)])
        contract = self.contract(101)

        self.assertIn("Wrote 1 station code(s).", self.run_command("--apply"))
        contract.refresh_from_db()
        self.assertEqual(contract.station_code, "respira_vm")

        output = self.run_command("--check")
        self.assertIn("verified station code", output)
        self.assertIn("Wrote 0", self.run_command("--apply"))

    def test_check_fails_while_a_contract_is_unresolved(self):
        create_registry([("respira_vm", 101)])
        self.contract(102)

        with self.assertRaises(CommandError):
            self.run_command("--apply", "--check")

    def test_the_report_says_the_registry_is_missing(self):
        self.contract(101)

        output = self.run_command()

        self.assertIn("Registry unavailable", output)

    def test_default_output_has_counts_but_no_codes(self):
        create_registry([("respira_vm", 101)])
        self.contract(101)

        output = self.run_command("--apply")

        self.assertNotIn("respira_vm", output)

    def test_list_shows_what_an_operator_needs_to_review(self):
        create_registry([("respira_vm", 101), ("respira_rc", 102)])
        self.contract(102, station_code="respira_vm")

        output = self.run_command("--list")

        self.assertIn("stale", output)
        self.assertIn("Hospital Bautista", output)
        self.assertIn("'Recoleta'", output)
        self.assertIn("stored=respira_vm registry=respira_rc", output)

    def test_include_stale_needs_apply(self):
        with self.assertRaises(CommandError):
            self.run_command("--include-stale")


class FieldTests(TestCase):
    def test_the_admin_form_does_not_offer_the_code(self):
        # The form uses fields = "__all__"; a free-text code beside the
        # station select could only ever disagree with it.
        self.assertNotIn("station_code", InstitutionAlertRuleForm().fields)
