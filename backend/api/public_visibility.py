"""Which stations the public API may show, decided on every request.

The pipeline removes a private station from gold only on its next enforced
run; until then its rows are still there, and before DATA 06 they always are.
This module is the layer that does not wait: every public endpoint that
serves station data selects stations through :func:`public_stations_for`,
which reads ``respira_control.effective_station_policy`` (the decision the
Admin writes and the pipeline reads), so a station made private disappears
from the public API on the next request.

A station is public here when, all at once:

* the view says ``is_public``;
* its ``publish_from`` has passed. A future date is a scheduled publication,
  and the station stays hidden until then;
* the gold row carries both the ``station_id`` and the ``station_code`` the
  view gives for it. The registry fixes that pair, so a gold row that
  disagrees with it is not trusted to be the station that was published.

And readings, forecasts and exports are served only from ``publish_from`` on:
the data before it was never authorised, even though gold may hold it.

**Fail-closed.** If the policy cannot be read (the view is missing, the
connection fails, a permission is revoked) nothing is public: the request is
answered 503 rather than with every station, or with none as if that were
the truth. A private station requested directly answers 404, the same as a
station that does not exist, so its existence is not revealed either. None
of this depends on who is asking: an authenticated institutional user gets
the same public answer here, and reaches its private stations only through
the institutional endpoints.

Nothing is cached across requests, deliberately: the point is that a change
in the Admin applies at once. Within one request the decision is read once
(see :func:`public_stations_for`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from functools import reduce
from operator import or_

from django.db import Error as DatabaseError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException

from .control import EffectiveStationPolicy
from .models import Stations

logger = logging.getLogger(__name__)

# Where the decision is cached on a request, so a list endpoint and the
# serializer it calls agree on one reading of the view.
_REQUEST_ATTRIBUTE = "_respira_public_stations"


class PublicationControlUnavailable(APIException):
    """The publication policy could not be read, so nothing may be served."""

    status_code = 503
    default_detail = "Station data is temporarily unavailable. Please try again later."
    default_code = "publication_control_unavailable"


@dataclass(frozen=True)
class PublicStations:
    """The stations the public API may show, read once.

    ``by_id`` maps each public ``station_id`` to its ``(station_code,
    publish_from)``. Querysets and filters are built from it rather than by
    joining the view into each query, so a failure to read the policy is
    caught in one place and answered 503 instead of surfacing as a 500 from
    whichever query happened to join it.
    """

    by_id: dict[int, tuple[str, datetime]]

    def __contains__(self, station) -> bool:
        entry = self.by_id.get(getattr(station, "id", -1))
        return entry is not None and entry[0] == station.station_code

    def publish_from(self, station_id) -> datetime | None:
        entry = self.by_id.get(station_id)
        return entry[1] if entry else None

    def _q(self, id_field, *, code_field=None, date_field=None) -> Q:
        clauses = []
        for station_id, (station_code, publish_from) in self.by_id.items():
            match: dict[str, object] = {id_field: station_id}
            if code_field:
                match[code_field] = station_code
            if date_field:
                match[f"{date_field}__gte"] = publish_from
            clauses.append(Q(**match))
        # An always-false filter when nothing is public: `pk__in=[]` makes
        # Django skip the query entirely and return nothing.
        return reduce(or_, clauses) if clauses else Q(pk__in=[])

    def stations(self, queryset=None):
        """``queryset`` (all gold stations by default) narrowed to public ones."""
        if queryset is None:
            queryset = Stations.objects.all()
        return queryset.filter(self._q("id", code_field="station_code"))

    def published_rows(self, station_path="station", date_field=None) -> Q:
        """A filter keeping rows of public stations, and only from ``publish_from``.

        ``station_path`` is the lookup path from the filtered model to its
        station foreign key (``"station"`` for readings and inference results,
        ``"inferenceresults__station"`` from an inference run); ``date_field``
        the path to the instant compared against ``publish_from``, or None
        when only the station matters.
        """
        return self._q(
            f"{station_path}_id",
            code_field=f"{station_path}__station_code",
            date_field=date_field,
        )


def public_stations(now: datetime | None = None) -> PublicStations:
    """Read the effective policy and return the stations public at ``now``.

    Raises :class:`PublicationControlUnavailable` when the policy cannot be
    read. The read runs in its own savepoint so a failure leaves the
    surrounding transaction usable for the error response.

    Logs carry no station codes: a code can belong to a private station, and
    logs travel further than this database.
    """
    now = now or timezone.now()
    try:
        with transaction.atomic():
            rows = list(
                EffectiveStationPolicy.objects.filter(
                    is_public=True,
                    publish_from__isnull=False,
                    publish_from__lte=now,
                ).values_list("station_id", "station_code", "publish_from")
            )
    except DatabaseError as error:
        logger.error(
            "Publication policy unavailable (%s); public station data withheld.",
            type(error).__name__,
        )
        raise PublicationControlUnavailable() from error
    return PublicStations(
        by_id={
            station_id: (station_code, publish_from)
            for station_id, station_code, publish_from in rows
            # Already excluded by the query; restated for the type checker.
            if publish_from is not None
        }
    )


def public_stations_for(request) -> PublicStations:
    """:func:`public_stations`, read at most once per request.

    ``request`` may be a DRF or a Django request, or None outside of one
    (which reads afresh every time).
    """
    if request is None:
        return public_stations()
    holder = getattr(request, "_request", request)
    cached = getattr(holder, _REQUEST_ATTRIBUTE, None)
    if cached is None:
        cached = public_stations()
        setattr(holder, _REQUEST_ATTRIBUTE, cached)
    return cached
