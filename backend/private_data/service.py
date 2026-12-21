"""Reads from the ``private_data`` connection, for the API to call.

Every read goes through ``private_read``, which turns the two ways the
connection can be missing into one answer, ``PrivateDataUnavailable`` (503):

* not configured — production without ``BACKEND_PRIVATE_POSTGRES_*``, where
  settings leave the alias out on purpose rather than fail at startup;
* configured but not readable — the role lacks its grant, the database is
  down, or respira-data has not built the table yet in this environment.

Neither is the caller's fault and neither should take the rest of the panel
down with it: the client hides what depends on private data and carries on.

Nothing here decides *who* may read a station. Callers resolve the station
against the institution's valid contracts on ``default`` first
(``api.models.resolve_institution_station``) and hand the result in: a
``station_code`` the server derived, never one the client sent. The service
then finds that code in ``respira_private.stations`` and reads by the id it
finds there.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.apps import apps
from django.conf import settings
from django.db import DatabaseError, connections, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound

from .models import PrivateStation, PrivateStationReading, StationEnvironmentReadings
from .routers import PRIVATE_DATA_APP, PRIVATE_DATA_DB

logger = logging.getLogger(__name__)

# The metrics of ``StationEnvironmentReadings``, in the order the API lists
# them. Named after the table's columns, which carry their unit.
ENVIRONMENT_METRICS = ("co2", "voc_index", "nox_index", "temperature_c", "humidity")


class PrivateDataUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Private institutional data is temporarily unavailable."
    default_code = "private_data_unavailable"


def is_configured() -> bool:
    """Whether settings defined the ``private_data`` alias at all."""
    return PRIVATE_DATA_DB in settings.DATABASES


@contextmanager
def private_read() -> Iterator[None]:
    """Run the enclosed reads on ``private_data``, or raise 503.

    One transaction (read-only, as every transaction on that connection
    starts) for all the reads inside, so they see the same snapshot of a table
    dbt may be merging into at that moment. A database error rolls it back
    and surfaces as ``PrivateDataUnavailable``; it is logged, since in an
    environment that *is* configured it means the grant, the network or the
    table is wrong.
    """
    if not is_configured():
        raise PrivateDataUnavailable()
    try:
        with transaction.atomic(using=PRIVATE_DATA_DB):
            yield
    except DatabaseError as error:
        logger.warning("private_data read failed: %s", error)
        raise PrivateDataUnavailable() from error


def _hour_start(moment):
    return moment.astimezone(dt_timezone.utc).replace(minute=0, second=0, microsecond=0)


def _private_station(station) -> PrivateStation:
    """``station``'s row in respira_private.stations. Call inside ``private_read``.

    Looked up by ``station_code``, the station's identity; the id read here is
    the one every private table is keyed by. ``station`` is what the caller
    resolved against the contracts (a ``StationRef``): its id comes from the
    registry, and respira-data builds the private ids from that same registry,
    so the two must agree. If they ever do not, something upstream reassigned
    an id, and reading by either one could show one institution another
    station's data: refuse (503) and log, rather than guess.

    A code respira_private does not list is a 404: the sensor is contracted
    but the pipeline has nothing for it, which the panel shows like a sensor
    it cannot find.
    """
    row = PrivateStation.objects.filter(station_code=station.station_code).first()
    if row is None:
        raise NotFound("This institution does not have an assigned sensor.")
    if station.id is not None and row.id != station.id:
        logger.error(
            "respira_private.stations id %s for %s does not match the registry id %s",
            row.id,
            station.station_code,
            station.id,
        )
        raise PrivateDataUnavailable()
    return row


def _hour_window(hours: int, now=None):
    """The first and last hour starts of a ``hours``-long series ending now."""
    end = _hour_start(now or timezone.now())
    return end - timedelta(hours=hours - 1), end


def station_pm_series(station, hours: int, now=None) -> dict:
    """The last ``hours`` hours of PM2.5 / PM10 for ``station``, from respira_private.

    Read from the private copy of ``station_readings_gold`` so a private
    station, and a station held from publication, have their series too.
    Returns ``{"station": <id>, "readings": [...]}``, the id being the one
    respira_private keys the station by.

    The series is laid out on the clock, not on the rows that happen to exist:
    every hour of the window is present, and an hour the pipeline has no
    reading for carries ``None``. That keeps a gap visible as a gap — a chart
    drawing only the rows it got would join the hours on either side of an
    outage as if the air had been measured in between.

    The window ends at the start of the current hour. That hour's average is
    rarely in yet, so the last point is usually null; it is kept so the series
    always ends "now" and a client never mistakes a late pipeline for a
    shorter period.

    About time: ``date_localtime`` is, despite its name, a ``timestamptz`` —
    the instant the hour starts, as dbt truncates it from the measurement
    time — so Django reads it as an aware UTC datetime and the instants here
    are true instants. They are only *rendered* in Paraguayan time, by the
    serializer. Whole-hour offsets make the UTC and local hour boundaries
    coincide, so bucketing in UTC is exact.
    """
    start, end = _hour_window(hours, now)
    with private_read():
        private_station = _private_station(station)
        rows = list(
            PrivateStationReading.objects.filter(
                station_id=private_station.id,
                date_localtime__gte=start,
                date_localtime__lt=end + timedelta(hours=1),
            )
            .order_by("date_localtime")
            .values_list("date_localtime", "pm2_5", "pm10")
        )

    by_hour = {_hour_start(moment): (pm25, pm10) for moment, pm25, pm10 in rows}
    series = []
    for offset in range(hours):
        hour = start + timedelta(hours=offset)
        pm25, pm10 = by_hour.get(hour, (None, None))
        series.append({"ts": hour, "pm25": pm25, "pm10": pm10})
    return {"station": private_station.id, "readings": series}


def latest_pm_readings(stations) -> dict[str, PrivateStationReading]:
    """Each station's newest hourly PM row in respira_private, keyed by code.

    For a list of the caller's own stations (``StationRef``s resolved from
    their valid contracts on ``default``), so the stations are matched in
    respira_private by code like :func:`_private_station` does, and read in
    two queries whatever their number: the private ``stations`` rows, then
    one ``DISTINCT ON`` over ``station_readings_gold`` for the newest row of
    each.

    A station missing from the result has nothing to show: respira_private
    does not list it, it has no rows, or its private id disagrees with the
    registry's. The last is logged as an error and left out, as the single
    station reads refuse it, but without failing the whole list over one
    station: nothing is read by an id that might be someone else's.

    Raises ``PrivateDataUnavailable`` like every read here.
    """
    stations = [station for station in stations if station.id is not None]
    if not stations:
        return {}

    with private_read():
        private_ids = dict(
            PrivateStation.objects.filter(
                station_code__in=[station.station_code for station in stations]
            ).values_list("station_code", "id")
        )
        codes_by_id = {}
        for station in stations:
            private_id = private_ids.get(station.station_code)
            if private_id is None:
                continue
            if private_id != station.id:
                logger.error(
                    "respira_private.stations id %s for %s does not match the "
                    "registry id %s",
                    private_id,
                    station.station_code,
                    station.id,
                )
                continue
            codes_by_id[private_id] = station.station_code
        if not codes_by_id:
            return {}
        rows = list(
            PrivateStationReading.objects.filter(station_id__in=list(codes_by_id))
            .order_by("station_id", "-date_localtime")
            .distinct("station_id")
        )

    return {codes_by_id[row.station_id]: row for row in rows}


def _metrics(row) -> dict:
    return {metric: getattr(row, metric) for metric in ENVIRONMENT_METRICS}


def station_environment(station, hours: int, now=None) -> dict:
    """A station's latest environmental reading and its last ``hours`` hours.

    ``station`` is resolved like :func:`station_pm_series`'s, and the result
    carries the same ``station`` id.

    ``latest`` is the station's newest row, however old, with the instant its
    hour starts as ``ts`` — ``None`` when the station has no row at all, which
    is every FIUNA and MADES station. ``has_data`` says the same thing as a
    flag.

    ``readings`` is laid out on the clock like the PM series
    (:func:`station_pm_series`): one point per hour, oldest first, ending at
    the start of the current hour, with every metric ``None`` for an hour that
    has no row. A gap stays a gap. Instants are aware UTC datetimes; the
    serializer renders them in Paraguayan time.
    """
    start, end = _hour_window(hours, now)

    with private_read():
        private_station = _private_station(station)
        readings = StationEnvironmentReadings.objects.filter(
            station_id=private_station.id
        )
        latest_row = readings.order_by("-date_localtime").first()
        rows = list(
            readings.filter(
                date_localtime__gte=start,
                date_localtime__lt=end + timedelta(hours=1),
            ).order_by("date_localtime")
        )

    by_hour = {_hour_start(row.date_localtime): _metrics(row) for row in rows}
    empty = dict.fromkeys(ENVIRONMENT_METRICS)
    series = []
    for offset in range(hours):
        hour = start + timedelta(hours=offset)
        series.append({"ts": hour, **by_hour.get(hour, empty)})

    latest = (
        {"ts": latest_row.date_localtime, **_metrics(latest_row)}
        if latest_row is not None
        else None
    )
    return {
        "station": private_station.id,
        "has_data": latest is not None,
        "latest": latest,
        "readings": series,
    }


def check_read() -> dict:
    """Prove the connection can read every private table, or raise 503.

    For deploy checks (``manage.py check_private_data``), not for requests:
    it reports who the connection is and what it resolves to, then reads one
    row from each table — ``exists()``, which needs the SELECT grant but no
    ordering, so it stays cheap on a large table.
    """
    with private_read():
        with connections[PRIVATE_DATA_DB].cursor() as cursor:
            cursor.execute(
                # The connection's default, which is what settings configure;
                # a test may have switched its own transaction to read-write.
                "select current_user, current_setting('search_path'), "
                "current_setting('default_transaction_read_only')"
            )
            user, search_path, read_only = cursor.fetchone()
        tables = {}
        for model in apps.get_app_config(PRIVATE_DATA_APP).get_models():
            tables[model._meta.db_table] = model._default_manager.exists()
    return {
        "user": user,
        "search_path": search_path,
        "read_only": read_only == "on",
        "tables": tables,
    }
