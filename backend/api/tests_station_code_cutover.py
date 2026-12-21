"""Tests for the station_code cutover (WEB 02).

What the issue asks of it:

* the six operational models survive their station leaving gold;
* adding a station does not change existing associations;
* shared contracts keep working;
* no ORM join goes from an operational table to gold;
* the API keeps answering with the registry's numeric ids;

and of its migrations: ``0038`` refuses to run until every contract, station
detail and alert rule holds a verified code, and ``0039`` keeps every id and
can be reversed.
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from private_data.testing import PrivateDataTestCase

from .control import StationCatalog, StationIdRegistry
from .models import (
    ActionLog,
    Institution,
    InstitutionAlert,
    InstitutionAlertRule,
    InstitutionContract,
    InstitutionUser,
    PushBroadcast,
    StationDetails,
    StationReadingsGold,
    Stations,
    get_institution_contracts,
    resolve_institution_station,
)
from .station_codes import CutoverBlocked

User = get_user_model()


def register_private_station(code, station_id, name):
    """A station only the control schema knows: registry and catalog, no gold row."""
    StationIdRegistry.seed_for_tests(
        station_code=code, station_id=station_id, first_seen_at=timezone.now()
    )
    StationCatalog.seed_for_tests(
        station_code=code,
        station_id=station_id,
        name=name,
        source_codes=["respira_airbyte"],
        is_active=True,
        refreshed_at=timezone.now(),
    )


class CutoverTestCase(TestCase):
    def setUp(self):
        self.station = Stations.seed_for_tests(
            id=101, name="Respira: Villa Morra", station_code="respira_vm"
        )
        self.school = Institution.objects.create(legal_name="Colegio San José")
        self.city_hall = Institution.objects.create(legal_name="Municipalidad")
        self.user = User.objects.create_user(
            email="panel@colegio.edu.py", password="S3ed!Pass99"
        )
        InstitutionUser.objects.create(user=self.user, institution=self.school)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def contract(self, institution, station, **kwargs):
        return InstitutionContract.objects.create(
            institution=institution,
            station=station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
            **kwargs,
        )


class SurvivesGoldTests(CutoverTestCase):
    def test_every_model_keeps_its_station_when_gold_drops_it(self):
        contract = self.contract(self.school, self.station)
        details = StationDetails.objects.create(station=self.station, city="Asunción")
        rule = InstitutionAlertRule.objects.create(
            institution=self.school,
            station=self.station,
            threshold=100,
            push_title="Aire",
            push_body="{station}",
        )
        alert = InstitutionAlert.objects.create(
            institution=self.school, station=self.station, aqi_value=120, rule=rule
        )
        broadcast = PushBroadcast.objects.create(
            scope=PushBroadcast.SCOPE_STATION,
            institution=self.school,
            station=self.station,
            push_title="Mantenimiento",
            push_body="Martes",
        )
        log = ActionLog.objects.create(
            institution=self.school, station=self.station, note="Ventanas cerradas"
        )

        self.station.delete_for_tests()

        for row in (contract, details, rule, alert, broadcast, log):
            row = type(row).objects.get(pk=row.pk)
            self.assertEqual(
                (row.station_code, row.station_id), ("respira_vm", 101), type(row)
            )
            self.assertEqual(row.station.station_code, "respira_vm")

    def test_a_private_station_keeps_its_name_and_id_from_the_catalog(self):
        register_private_station("respira_private_1", 9001, "Colegio privado")
        contract = self.contract(
            self.school,
            resolve_station("respira_private_1"),
        )

        contract = InstitutionContract.objects.get(pk=contract.pk)
        self.assertEqual(contract.station_id, 9001)
        self.assertEqual(contract.station.name, "Colegio privado")

        response = self.client.get(reverse("institution-me"))
        self.assertEqual(
            [(c["station"], c["station_name"]) for c in response.json()["contracts"]],
            [(9001, "Colegio privado")],
        )


def resolve_station(code):
    from .station_directory import station_ref

    return station_ref(code)


class AssociationsTests(CutoverTestCase):
    def test_adding_a_station_changes_no_association(self):
        contract = self.contract(self.school, self.station)
        before = InstitutionContract.objects.values_list(
            "station_code", "station_id"
        ).get(pk=contract.pk)

        # A station sorting before it, as a row_number() would have numbered.
        Stations.seed_for_tests(
            id=100, name="AireLibre: Aaa", station_code="airelibre_a"
        )

        after = InstitutionContract.objects.values_list(
            "station_code", "station_id"
        ).get(pk=contract.pk)
        self.assertEqual(before, after)
        self.assertEqual(
            resolve_institution_station(self.school).station_code, "respira_vm"
        )

    def test_a_shared_sensor_serves_both_institutions(self):
        self.contract(self.school, self.station)
        self.contract(self.city_hall, self.station)

        for institution in (self.school, self.city_hall):
            station = resolve_institution_station(institution, 101)
            self.assertEqual(station.station_code, "respira_vm")

    def test_the_id_is_derived_from_the_code_on_save(self):
        contract = self.contract(self.school, self.station)
        InstitutionContract.objects.filter(pk=contract.pk).update(station_id=5)

        contract.refresh_from_db()
        contract.save()

        contract.refresh_from_db()
        self.assertEqual(contract.station_id, 101)


class NoCrossDatabaseJoinTests(CutoverTestCase):
    def test_resolving_contracts_never_joins_the_stations_table(self):
        self.contract(self.school, self.station)

        with CaptureQueriesContext(connection) as queries:
            contracts = get_institution_contracts(self.school)
            [contract.station.name for contract in contracts]
            resolve_institution_station(self.school, 101)

        for query in queries:
            sql = query["sql"]
            if "institution_contract" in sql:
                self.assertNotIn('"stations"', sql)
                self.assertNotIn("station_catalog", sql)


class NumericIdTests(CutoverTestCase, PrivateDataTestCase):
    def test_dashboard_and_readings_answer_in_registry_ids(self):
        self.contract(self.school, self.station)
        StationReadingsGold.seed_for_tests(
            station=self.station, date_utc=timezone.now(), aqi_pm2_5=40
        )
        # The readings come from respira_private, keyed by the same id.
        self.seed_private_station(self.station)

        dashboard = self.client.get(reverse("institution-dashboard")).json()
        self.assertEqual(dashboard["sensor"]["id"], 101)
        self.assertEqual([s["id"] for s in dashboard["available_sensors"]], [101])

        readings = self.client.get(reverse("institution-readings"), {"station": 101})
        self.assertEqual(readings.status_code, 200)
        self.assertEqual(readings.json()["station"], 101)

    def test_an_action_log_takes_and_returns_the_numeric_id(self):
        self.contract(self.school, self.station)

        response = self.client.post(
            reverse("action-logs-list"), {"station": 101, "note": "Ventanas"}
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["station"], 101)
        self.assertEqual(ActionLog.objects.get().station_code, "respira_vm")

    def test_a_station_outside_the_contracts_is_refused_by_id(self):
        Stations.seed_for_tests(id=202, name="Otro", station_code="respira_other")
        self.contract(self.school, self.station)

        response = self.client.post(
            reverse("action-logs-list"), {"station": 202, "note": "Ventanas"}
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(ActionLog.objects.exists())


class CutoverMigrationTests(TransactionTestCase):
    """``0038`` gates and ``0039`` swaps, on the historical models."""

    before = [("api", "0037_respira_control")]
    gate = [("api", "0038_station_code_cutover_gate")]
    after = [("api", "0039_station_code_cutover")]

    def setUp(self):
        self.executor = MigrationExecutor(connection)
        self.executor.migrate(self.before)
        self.old_apps = self._apps(self.before)

    def tearDown(self):
        # The rows go before migrating forward again: an unverified contract
        # left behind would block the gate on the way back to the latest.
        with connection.cursor() as cursor:
            for table in (
                "institution_alert",
                "institution_contract",
                "institution",
                "stations",
                "respira_control.station_id_registry",
            ):
                cursor.execute(f"DELETE FROM {table}")
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def _apps(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        return executor.loader.project_state(target).apps

    def _migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target)
        return self._apps(target)

    def _register(self, *pairs):
        with connection.cursor() as cursor:
            for code, station_id in pairs:
                cursor.execute(
                    "INSERT INTO respira_control.station_id_registry"
                    " (station_code, station_id) VALUES (%s, %s)",
                    [code, station_id],
                )

    def _old_rows(self):
        Stations = self.old_apps.get_model("api", "Stations")
        Institution = self.old_apps.get_model("api", "Institution")
        Contract = self.old_apps.get_model("api", "InstitutionContract")
        Alert = self.old_apps.get_model("api", "InstitutionAlert")
        Stations.objects.create(id=101, name="Villa Morra", station_code="respira_vm")
        institution = Institution.objects.create(legal_name="Colegio")
        contract = Contract.objects.create(
            institution=institution, station_id=101, start_date=date(2026, 1, 1)
        )
        alert = Alert.objects.create(
            institution=institution, station_id=101, aqi_value=120
        )
        return contract.pk, alert.pk

    def test_an_unverified_contract_blocks_the_cutover(self):
        self._old_rows()

        with self.assertRaises(CutoverBlocked):
            self._migrate(self.gate)

        # Nothing moved: still on 0037, the contract still without a code.
        Contract = self._apps(self.before).get_model("api", "InstitutionContract")
        self.assertEqual(Contract.objects.get().station_code, "")

    def test_the_cutover_fills_verifies_and_keeps_every_id(self):
        contract_pk, alert_pk = self._old_rows()
        self._register(("respira_vm", 101))

        new_apps = self._migrate(self.after)

        Contract = new_apps.get_model("api", "InstitutionContract")
        Alert = new_apps.get_model("api", "InstitutionAlert")
        self.assertEqual(
            Contract.objects.values_list("station_code", "station_id").get(
                pk=contract_pk
            ),
            ("respira_vm", 101),
        )
        # History created since the operator's last --apply is caught up too.
        self.assertEqual(
            Alert.objects.values_list("station_code", "station_id").get(pk=alert_pk),
            ("respira_vm", 101),
        )
        self.assertFalse(Contract._meta.get_field("station_id").is_relation)

    def test_the_cutover_is_reversible(self):
        contract_pk, _ = self._old_rows()
        self._register(("respira_vm", 101))
        self._migrate(self.after)

        old_apps = self._migrate(self.before)

        Contract = old_apps.get_model("api", "InstitutionContract")
        contract = Contract.objects.get(pk=contract_pk)
        self.assertTrue(Contract._meta.get_field("station").is_relation)
        self.assertEqual(
            (contract.station_id, contract.station_code), (101, "respira_vm")
        )
        self.assertEqual(contract.station.name, "Villa Morra")
