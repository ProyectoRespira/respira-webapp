"""Test support for code that reads the ``private_data`` connection.

The respira_private tables belong to respira-data's dbt, so there is no Django
migration for them and none must be added: a migration would compete with the
pipeline's DDL wherever both run. Tests create a minimal copy instead, inside
their own transaction and only when the table is missing (``to_regclass``), so
the copy rolls back with the test class and never shadows a real table.

The column lists mirror respira-data's ``respira_private__stations``,
``respira_private__station_readings_gold`` and
``respira_private__station_environment_readings`` (schema.yml and README),
trimmed to what the backend reads; keep them in step when that contract
changes.
"""

from itertools import count

from django.db import connections
from django.test import TestCase

from .models import PrivateStation, PrivateStationReading, StationEnvironmentReadings
from .routers import PRIVATE_DATA_DB

PRIVATE_SCHEMA = "respira_private"

STATION_ENVIRONMENT_READINGS_DDL = f"""
create table {PRIVATE_SCHEMA}.station_environment_readings (
    id bigint primary key,
    station_id bigint not null,
    date_localtime timestamptz not null,
    co2 double precision,
    voc_index double precision,
    nox_index double precision,
    temperature_c double precision,
    humidity double precision,
    unique (station_id, date_localtime)
)
"""

STATIONS_DDL = f"""
create table {PRIVATE_SCHEMA}.stations (
    id bigint primary key,
    station_code text not null unique,
    name text not null,
    latitude double precision,
    longitude double precision,
    is_station_on boolean not null default false
)
"""

STATION_READINGS_GOLD_DDL = f"""
create table {PRIVATE_SCHEMA}.station_readings_gold (
    id bigint primary key,
    station_id bigint not null,
    date_localtime timestamptz not null,
    pm2_5 double precision,
    pm10 double precision,
    aqi_pm2_5 double precision,
    aqi_pm10 double precision,
    aqi_level integer,
    unique (station_id, date_localtime)
)
"""

PRIVATE_TABLES = (
    (StationEnvironmentReadings, STATION_ENVIRONMENT_READINGS_DDL),
    (PrivateStation, STATIONS_DDL),
    (PrivateStationReading, STATION_READINGS_GOLD_DDL),
)


def ensure_private_tables() -> None:
    """Create respira_private and its tables on the test database if missing.

    Has to be the first statement of the private connection's transaction:
    that connection starts every transaction read-only, and Postgres only lets
    a transaction switch to read-write before it has run a query.
    """
    with connections[PRIVATE_DATA_DB].cursor() as cursor:
        cursor.execute("set transaction read write")
        cursor.execute(f"create schema if not exists {PRIVATE_SCHEMA}")
        for model, ddl in PRIVATE_TABLES:
            cursor.execute(
                "select to_regclass(%s)", [f"{PRIVATE_SCHEMA}.{model._meta.db_table}"]
            )
            if cursor.fetchone()[0] is None:
                cursor.execute(ddl)


class PrivateDataTestCase(TestCase):
    """A TestCase that may read and seed the private tables.

    Both connections are wrapped in the test transaction. The private one is
    switched to read-write for the class (see ``ensure_private_tables``) so
    tests can seed rows; production code never gets that switch. Seed in
    ``setUp`` or in a test, not in an override of ``setUpTestData`` that reads
    the private connection before calling ``super()``.
    """

    databases = {"default", PRIVATE_DATA_DB}

    _ids = count(1)

    @classmethod
    def setUpTestData(cls):
        ensure_private_tables()
        super().setUpTestData()

    @classmethod
    def seed_environment(cls, station_id, when, **metrics):
        """One hourly row, as dbt would write it. Unset metrics are null."""
        return StationEnvironmentReadings.seed_for_tests(
            id=next(cls._ids), station_id=station_id, date_localtime=when, **metrics
        )

    @classmethod
    def seed_private_station(cls, station, **fields):
        """``station`` as respira_private lists it: same id, code and name.

        ``station`` is anything with ``id`` and ``station_code`` (a gold
        ``Stations`` row, a ``StationRef``); ``fields`` override the copy.
        """
        values = {
            "id": station.id,
            "station_code": station.station_code,
            "name": getattr(station, "name", "") or station.station_code,
            "latitude": getattr(station, "latitude", None),
            "longitude": getattr(station, "longitude", None),
            "is_station_on": bool(getattr(station, "is_station_on", False)),
            **fields,
        }
        return PrivateStation.seed_for_tests(**values)

    @classmethod
    def seed_private_reading(cls, station_id, when, **values):
        """One hourly PM row in respira_private, as dbt would write it."""
        return PrivateStationReading.seed_for_tests(
            id=next(cls._ids), station_id=station_id, date_localtime=when, **values
        )
