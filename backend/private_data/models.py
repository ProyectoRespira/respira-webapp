"""Unmanaged, read-only models over respira_private.

The tables are built by respira-data (dbt project ``respira_private``) and read
through the ``private_data`` connection, whose search_path is respira_private
alone — so ``db_table`` stays unqualified, and the same name asked of
``default`` resolves to nothing rather than to the private table.

Two locks keep the backend from writing them, on top of the infra role being
SELECT-only: ``ReadOnlyGoldModel`` refuses ORM writes, and the connection
starts every transaction read-only (see ``DATABASES["private_data"]``).

``respira_private`` also carries ``stations``, ``regions`` and
``station_readings_gold`` with the same columns and ids as respira_gold. The
panel reads the first and the last through the models below rather than
through ``api.models.Stations`` with ``.using("private_data")``: a model of this
app is only ever routed to ``private_data``, so a read that forgets
``.using()`` cannot quietly fall back to gold, which leaves private stations
out.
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


class PrivateStation(PrivateDataModel):
    """One station as the institutional panel sees it, private ones included.

    Mirrors ``respira_private.stations`` (respira-data
    ``respira_private__stations``): every station of the project, public or
    private, with the same ``id`` as ``api.Stations`` and as
    ``respira_control.station_id_registry`` (assigned once per
    ``station_code`` and never reused). Only the columns the backend reads.
    """

    id = models.BigIntegerField(primary_key=True)
    station_code = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    latitude = models.FloatField(null=True)
    longitude = models.FloatField(null=True)
    is_station_on = models.BooleanField(default=False)

    class Meta:
        managed = False
        db_table = "stations"

    def __str__(self):
        return self.name or self.station_code


class PrivateStationReading(PrivateDataModel):
    """Hourly PM per station, private stations included.

    Mirrors ``respira_private.station_readings_gold`` (respira-data
    ``respira_private__station_readings_gold``): gold's columns, one row per
    station and hour, unique on ``(station_id, date_localtime)``. Unlike gold
    it keeps a station's history while the station is held from publication.
    Only the columns the backend reads.
    """

    # Surrogate key of (station_id, date_localtime), built by dbt.
    id = models.BigIntegerField(primary_key=True)
    station_id = models.BigIntegerField()
    # A timestamptz despite the name: the instant the hour starts (see
    # ``private_data.service.station_pm_series``).
    date_localtime = models.DateTimeField()
    pm2_5 = models.FloatField(null=True)
    pm10 = models.FloatField(null=True)
    aqi_pm2_5 = models.FloatField(null=True)
    aqi_pm10 = models.FloatField(null=True)
    aqi_level = models.IntegerField(null=True)

    class Meta:
        managed = False
        db_table = "station_readings_gold"

    def __str__(self):
        return f"station {self.station_id} @ {self.date_localtime:%Y-%m-%d %H:%M}"
