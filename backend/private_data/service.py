"""Reads from the ``private_data`` connection, for the API to call.

Every read goes through ``private_read``, which turns the two ways the
connection can be missing into one answer, ``PrivateDataUnavailable`` (503):

* not configured — production without ``BACKEND_PRIVATE_POSTGRES_*``, where
  settings leave the alias out on purpose rather than fail at startup;
* configured but not readable — the role lacks its grant, the database is
  down, or respira-data has not built the table yet in this environment.

Neither is the caller's fault and neither should take the rest of the panel
down with it: the client hides what depends on private data and carries on.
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
from rest_framework.exceptions import APIException

from .models import StationEnvironmentReadings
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


def _metrics(row) -> dict:
    return {metric: getattr(row, metric) for metric in ENVIRONMENT_METRICS}


def station_environment(station_id: int, hours: int, now=None) -> dict:
    """A station's latest environmental reading and its last ``hours`` hours.

    ``latest`` is the station's newest row, however old, with the instant its
    hour starts as ``ts`` — ``None`` when the station has no row at all, which
    is every FIUNA and MADES station. ``has_data`` says the same thing as a
    flag.

    ``readings`` is laid out on the clock like the PM series
    (``api.views._hourly_pm_series``): one point per hour, oldest first,
    ending at the start of the current hour, with every metric ``None`` for an
    hour that has no row. A gap stays a gap. Instants are aware UTC datetimes;
    the serializer renders them in Paraguayan time.
    """
    now = now or timezone.now()
    end = _hour_start(now)
    start = end - timedelta(hours=hours - 1)
    readings = StationEnvironmentReadings.objects.filter(station_id=station_id)

    with private_read():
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
    return {"has_data": latest is not None, "latest": latest, "readings": series}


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
