"""Unmanaged, read-only models over respira_private.

The tables are built by respira-data (dbt project ``respira_private``) and read
through the ``private_data`` connection, whose search_path is respira_private
alone — so ``db_table`` stays unqualified, and the same name asked of
``default`` resolves to nothing rather than to the private table.

Two locks keep the backend from writing them, on top of the infra role being
SELECT-only: ``ReadOnlyGoldModel`` refuses ORM writes, and the connection
starts every transaction read-only (see ``DATABASES["private_data"]``).

``respira_private`` also carries ``stations``, ``regions`` and
``station_readings_gold`` with the same columns and ids as respira_gold. They
need no models here: ``api.models.Stations`` and friends read them with
``.using("private_data")``.
"""

from django.db import models

from api.gold import ReadOnlyGoldModel


class PrivateDataModel(ReadOnlyGoldModel):
    """Base for every model of this app: read-only, routed to private_data."""

    class Meta:
        abstract = True


class StationEnvironmentReadings(PrivateDataModel):
    """Hourly CO2, VOC index, NOx index, temperature and humidity per station.

    Mirrors ``respira_private.station_environment_readings``
    (respira-data ``respira_private__station_environment_readings``): one row
    per station and hour with at least one sample, unique on
    ``(station_id, date_localtime)``. Nothing is filled: an hour without
    samples has no row, and a metric without samples in an hour is null.

    AirGradient sensors only (station_code ``respira_<locationId>``); FIUNA and
    MADES stations have no rows. ``station_id`` is the shared station id, the
    same as ``api.Stations.id`` — a plain integer rather than a foreign key,
    because the two tables live behind different connections.

    The VOC and NOx values are Sensirion indices on a 1–500 scale where 100 is
    the sensor's own average over the last 24 hours. They are not
    concentrations and have no unit.
    """

    # Surrogate key of (station_id, date_localtime), built by dbt.
    id = models.BigIntegerField(primary_key=True)
    station_id = models.BigIntegerField()
    # A timestamptz despite the name: the instant the hour starts, built like
    # station_readings_gold.date_localtime.
    date_localtime = models.DateTimeField()
    co2 = models.FloatField(null=True, help_text="CO2 in ppm.")
    voc_index = models.FloatField(
        null=True, help_text="VOC index, 1–500 (100 = the sensor's 24 h average)."
    )
    nox_index = models.FloatField(
        null=True, help_text="NOx index, 1–500 (not a concentration)."
    )
    temperature_c = models.FloatField(null=True, help_text="Temperature in °C.")
    humidity = models.FloatField(null=True, help_text="Relative humidity in %.")

    class Meta:
        managed = False
        db_table = "station_environment_readings"

    def __str__(self):
        return f"station {self.station_id} @ {self.date_localtime:%Y-%m-%d %H:%M}"
