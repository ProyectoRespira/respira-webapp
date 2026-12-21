"""The private_data connection's contract (WEB 05, #352).

* ``.using("private_data")`` reaches respira_private and nothing else.
* No private model can write: the ORM refuses, and the connection starts
  every transaction read-only.
* ``default`` does not resolve respira_private (the grant is infra's job; the
  backend's part is that nothing routes there and search_path excludes it).
* Tests represent the private tables without a migration (see testing.py).
* Settings: own credentials when given, the default ones only in DEBUG or
  under tests, and no alias at all in production without them.
"""

import importlib.util
import os
import sys
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import ProgrammingError, connections, router, transaction
from django.db.utils import InternalError
from django.test import SimpleTestCase
from django.utils.functional import SimpleLazyObject

from api.gold import GoldTableWriteError
from api.models import Regions, Stations

from .models import StationEnvironmentReadings
from .routers import PRIVATE_DATA_DB, PrivateDataRouter
from .service import PrivateDataUnavailable, check_read
from .testing import PrivateDataTestCase

HOUR = datetime(2026, 11, 18, 15, tzinfo=UTC)
SETTINGS_PATH = Path(__file__).resolve().parent.parent / "backend" / "settings.py"


def _search_path(alias):
    with connections[alias].cursor() as cursor:
        cursor.execute("show search_path")
        return [part.strip().strip('"') for part in cursor.fetchone()[0].split(",")]


class PrivateConnectionTests(PrivateDataTestCase):
    def test_private_search_path_is_respira_private_only(self):
        self.assertEqual(_search_path(PRIVATE_DATA_DB), ["respira_private"])

    def test_default_search_path_excludes_respira_private(self):
        self.assertNotIn("respira_private", _search_path("default"))

    def test_using_private_data_does_not_reach_gold(self):
        # respira_gold.stations exists on this database (migrations built it),
        # yet the private connection cannot name it: an unqualified table
        # resolves in respira_private or nowhere.
        Stations.seed_for_tests(name="Respira: Gold", region=None)
        with self.assertRaises(ProgrammingError):
            with transaction.atomic(using=PRIVATE_DATA_DB):
                list(Stations.objects.using(PRIVATE_DATA_DB).all())

    def test_private_models_read_through_private_data(self):
        self.assertEqual(
            router.db_for_read(StationEnvironmentReadings), PRIVATE_DATA_DB
        )
        self.assertEqual(StationEnvironmentReadings.objects.all().db, PRIVATE_DATA_DB)
        self.seed_environment(7, HOUR, co2=640.0)
        self.assertEqual(
            StationEnvironmentReadings.objects.get(station_id=7).co2, 640.0
        )

    def test_other_models_are_not_routed_to_private_data(self):
        for model in (Stations, Regions):
            with self.subTest(model=model.__name__):
                self.assertEqual(router.db_for_read(model), "default")
                self.assertEqual(router.db_for_write(model), "default")

    def test_nothing_migrates_onto_or_into_private(self):
        self.assertFalse(router.allow_migrate(PRIVATE_DATA_DB, "api"))
        self.assertFalse(router.allow_migrate(PRIVATE_DATA_DB, "auth"))
        self.assertFalse(
            router.allow_migrate_model("default", StationEnvironmentReadings)
        )
        self.assertFalse(StationEnvironmentReadings._meta.managed)

    def test_no_relation_across_the_two_connections(self):
        reading = StationEnvironmentReadings(id=1, station_id=1, date_localtime=HOUR)
        station = Stations(id=1, name="x")
        self.assertFalse(router.allow_relation(reading, station))

    def test_relations_between_other_models_are_left_to_django(self):
        # Including lazy proxies, which is what `request.user` is when a view
        # assigns it to a foreign key.
        region = Regions(id=1, name="x")
        lazy = SimpleLazyObject(lambda: Stations(id=2, name="y"))
        self.assertIsNone(PrivateDataRouter().allow_relation(lazy, region))


class PrivateWritesAreBlockedTests(PrivateDataTestCase):
    def setUp(self):
        self.row = self.seed_environment(1, HOUR, co2=500.0)

    def test_orm_writes_are_refused(self):
        writes = {
            "save": lambda: StationEnvironmentReadings(
                id=99, station_id=1, date_localtime=HOUR
            ).save(),
            "delete": self.row.delete,
            "create": lambda: StationEnvironmentReadings.objects.create(
                id=98, station_id=1, date_localtime=HOUR
            ),
            "update": lambda: StationEnvironmentReadings.objects.update(co2=1.0),
            "bulk_create": lambda: StationEnvironmentReadings.objects.bulk_create(
                [StationEnvironmentReadings(id=97, station_id=1, date_localtime=HOUR)]
            ),
            "queryset delete": StationEnvironmentReadings.objects.all().delete,
        }
        for name, write in writes.items():
            with self.subTest(write=name):
                with self.assertRaises(GoldTableWriteError):
                    write()
        self.assertEqual(StationEnvironmentReadings.objects.get().co2, 500.0)

    def test_the_connection_starts_transactions_read_only(self):
        # A fresh connection with the same settings, outside the test's own
        # transaction (which ensure_private_tables switched to read-write).
        fresh = connections.create_connection(PRIVATE_DATA_DB)
        try:
            with fresh.cursor() as cursor:
                cursor.execute("show transaction_read_only")
                self.assertEqual(cursor.fetchone()[0], "on")
                with self.assertRaises(InternalError):
                    cursor.execute("create temporary table should_not_exist (x int)")
        finally:
            fresh.close()

    def test_raw_sql_cannot_write_through_a_fresh_transaction(self):
        fresh = connections.create_connection(PRIVATE_DATA_DB)
        try:
            with fresh.cursor() as cursor, self.assertRaises(InternalError):
                cursor.execute("create schema should_not_exist")
        finally:
            fresh.close()


class ReadHealthCheckTests(PrivateDataTestCase):
    def test_check_read_reports_the_connection(self):
        result = check_read()

        self.assertEqual(result["search_path"].strip('"'), "respira_private")
        self.assertTrue(result["read_only"])
        self.assertEqual(
            result["tables"],
            {
                "station_environment_readings": False,
                "stations": False,
                "station_readings_gold": False,
            },
        )

        self.seed_environment(1, HOUR, humidity=60.0)
        self.assertTrue(check_read()["tables"]["station_environment_readings"])

    def test_command_passes_when_readable(self):
        out = StringIO()
        call_command("check_private_data", stdout=out)
        self.assertIn("private_data OK", out.getvalue())
        self.assertIn("station_environment_readings: readable, empty", out.getvalue())

    def test_command_fails_when_not_configured(self):
        with mock.patch(
            "private_data.management.commands.check_private_data.is_configured",
            return_value=False,
        ):
            with self.assertRaisesMessage(CommandError, "not configured"):
                call_command("check_private_data", stdout=StringIO())

    def test_command_fails_when_a_table_cannot_be_read(self):
        with mock.patch.object(
            StationEnvironmentReadings._meta, "db_table", "missing_table"
        ):
            with (
                self.assertLogs("private_data.service", "WARNING"),
                self.assertRaisesMessage(CommandError, "cannot read"),
            ):
                call_command("check_private_data", stdout=StringIO())

    def test_unreadable_is_reported_as_unavailable(self):
        with mock.patch.object(
            StationEnvironmentReadings._meta, "db_table", "missing_table"
        ):
            with (
                self.assertLogs("private_data.service", "WARNING") as logs,
                self.assertRaises(PrivateDataUnavailable),
            ):
                check_read()
        self.assertIn("missing_table", logs.output[0])
        # The failed read rolled back on its own: the connection still works.
        self.assertFalse(StationEnvironmentReadings.objects.exists())


class PrivateDataSettingsTests(SimpleTestCase):
    """How settings build DATABASES["private_data"] from the environment.

    Executes a fresh copy of backend/settings.py per case, with the environment and
    argv of that case; the live settings are not touched.
    """

    MAIN = {
        "BACKEND_POSTGRES_DB": "respira",
        "BACKEND_POSTGRES_USER": "backenduser",
        "BACKEND_POSTGRES_PASSWORD": "main-secret",
        "BACKEND_POSTGRES_HOST": "db.internal",
        "BACKEND_POSTGRES_PORT": "5432",
    }
    PRIVATE = {
        "BACKEND_PRIVATE_POSTGRES_USER": "backend_private_reader",
        "BACKEND_PRIVATE_POSTGRES_PASSWORD": "private-secret",
    }

    def build(self, env, *, debug=False, command="runserver"):
        environ = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("BACKEND_")
        }
        environ.update(env)
        environ["BACKEND_DEBUG"] = "true" if debug else "false"
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch.object(sys, "argv", ["manage.py", command]),
            mock.patch("dotenv.load_dotenv"),
        ):
            spec = importlib.util.spec_from_file_location(
                "backend._settings_probe", SETTINGS_PATH
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module.DATABASES

    def test_production_with_own_credentials(self):
        private = self.build({**self.MAIN, **self.PRIVATE})["private_data"]

        self.assertEqual(private["USER"], "backend_private_reader")
        self.assertEqual(private["PASSWORD"], "private-secret")
        # Host, port and database default to the main connection's.
        self.assertEqual(private["HOST"], "db.internal")
        self.assertEqual(private["PORT"], "5432")
        self.assertEqual(private["NAME"], "respira")
        self.assertIn('search_path="respira_private" ', private["OPTIONS"]["options"])
        self.assertIn("default_transaction_read_only=on", private["OPTIONS"]["options"])

    def test_host_port_and_database_can_be_overridden(self):
        private = self.build(
            {
                **self.MAIN,
                **self.PRIVATE,
                "BACKEND_PRIVATE_POSTGRES_HOST": "replica.internal",
                "BACKEND_PRIVATE_POSTGRES_PORT": "6432",
                "BACKEND_PRIVATE_POSTGRES_DB": "warehouse",
            }
        )["private_data"]

        self.assertEqual(
            (private["HOST"], private["PORT"], private["NAME"]),
            ("replica.internal", "6432", "warehouse"),
        )

    def test_ssl_options_are_shared_with_default(self):
        private = self.build(
            {**self.MAIN, **self.PRIVATE, "BACKEND_POSTGRES_SSLMODE": "require"}
        )["private_data"]

        self.assertEqual(private["OPTIONS"]["sslmode"], "require")

    def test_production_without_credentials_has_no_alias(self):
        for partial in ({}, {"BACKEND_PRIVATE_POSTGRES_USER": "reader"}):
            with self.subTest(env=partial):
                databases = self.build({**self.MAIN, **partial})
                self.assertNotIn("private_data", databases)
                self.assertIn("default", databases)

    def test_debug_falls_back_to_default_credentials(self):
        private = self.build(self.MAIN, debug=True)["private_data"]

        self.assertEqual(private["USER"], "backenduser")
        self.assertEqual(private["PASSWORD"], "main-secret")
        self.assertIn("respira_private", private["OPTIONS"]["options"])

    def test_tests_always_share_the_default_database_and_credentials(self):
        private = self.build(
            {
                **self.MAIN,
                **self.PRIVATE,
                "BACKEND_PRIVATE_POSTGRES_HOST": "replica.internal",
            },
            command="test",
        )["private_data"]

        self.assertEqual(private["USER"], "backenduser")
        self.assertEqual(private["HOST"], "db.internal")

    def test_default_search_path_is_unchanged(self):
        default = self.build({**self.MAIN, **self.PRIVATE})["default"]

        self.assertEqual(
            default["OPTIONS"]["options"],
            '-c search_path="django_admin","respira_gold","respira_control","public"',
        )

    def test_sqlite_has_no_private_alias(self):
        self.assertNotIn("private_data", self.build({}, debug=True))
