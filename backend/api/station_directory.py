"""Name and id for a station code, read without joining anything.

Since the ``station_code`` cutover (WEB 02) the operational models
(contracts, station details, alert rules, alerts, broadcasts and action
logs) point at a station by its code alone. They no longer hold a foreign
key to gold ``stations``, which stops listing a station once it is private,
so whatever needs the station's name or numeric id asks this module.

Three sources, each read with its own query and matched in Python, never
joined to the operational rows or to each other:

* ``respira_control.station_id_registry``: the id. It is the only map from
  code to id that never changes (ids are assigned once and never reused),
  so it wins over the other two.
* ``respira_control.station_catalog``: the name, for every station the
  pipeline currently serves, public or private.
* gold ``stations``: a fallback for both, for a database where respira-data
  has not provisioned the control schema yet (tests, a fresh dev database).
  A gold row is only used for a code it carries, never matched by id.

A code none of them knows still resolves, to a reference named after the
code and without an id: the row that points at it survives, and says which
station it was about, instead of failing because the inventory moved on.

The control reads run in savepoints and degrade to "unknown" on a database
error, so a missing grant or schema never takes down an admin page or an
API response with it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from django.db import DatabaseError, transaction

logger = logging.getLogger(__name__)


@dataclass(frozen=True, eq=False)
class StationRef:
    """What the operational models know about a station: code, id and name.

    ``id`` is the registry's stable id (what the API calls a station's id),
    or ``None`` when no source knows the code. ``station_code`` and ``pk`` are
    spelled the way the gold ``Stations`` model spells them, so code written
    against a gold row (``location_id_for_station``, ``station.pk``) accepts
    a reference too.

    Equal to anything naming the same station code, a gold row included: the
    code is the station's identity.
    """

    station_code: str
    id: int | None
    name: str

    @property
    def pk(self) -> int | None:
        return self.id

    def __str__(self) -> str:
        return self.name

    def __eq__(self, other) -> bool:
        code = getattr(other, "station_code", None)
        if code is None:
            return NotImplemented
        return bool(code) and code == self.station_code

    def __hash__(self) -> int:
        return hash(self.station_code)


def _control_rows(model, codes=None, ids=None, columns=()):
    """``values_list`` over a control relation, or ``[]`` if it cannot be read."""
    try:
        with transaction.atomic():
            queryset = model.objects.all()
            if codes is not None:
                queryset = queryset.filter(station_code__in=codes)
            if ids is not None:
                queryset = queryset.filter(station_id__in=ids)
            return list(queryset.values_list(*columns))
    except DatabaseError as error:
        # The class name only: a driver message can quote a station code.
        logger.warning(
            "%s unreadable (%s); station names fall back to gold.",
            model._meta.db_table,
            type(error).__name__,
        )
        return []


def station_refs(codes: Iterable[str]) -> dict[str, StationRef]:
    """A reference for every non-blank code in ``codes``, keyed by code."""
    from .control import StationCatalog, StationIdRegistry
    from .models import Stations

    wanted = sorted({code for code in codes if code})
    if not wanted:
        return {}

    ids: dict[str, int] = {}
    names: dict[str, str] = {}
    for code, station_id in _control_rows(
        StationIdRegistry, codes=wanted, columns=("station_code", "station_id")
    ):
        ids[code] = station_id
    for code, station_id, name in _control_rows(
        StationCatalog, codes=wanted, columns=("station_code", "station_id", "name")
    ):
        ids.setdefault(code, station_id)
        names[code] = name
    for code, station_id, name in Stations.objects.filter(
        station_code__in=wanted
    ).values_list("station_code", "id", "name"):
        ids.setdefault(code, station_id)
        names.setdefault(code, name)

    return {
        code: StationRef(
            station_code=code, id=ids.get(code), name=names.get(code, code)
        )
        for code in wanted
    }


def station_ref(code: str) -> StationRef | None:
    """The reference for one code, or ``None`` for a blank one."""
    if not code:
        return None
    return station_refs([code])[code]


def code_for_station_id(station_id) -> str | None:
    """The code the registry (or, failing it, the catalog or gold) gives an id.

    For the boundaries that still speak in numeric ids: an admin select, a
    link. The registry decides when it knows the id; gold is only asked when
    neither control relation answers, which only happens where they do not
    exist.
    """
    from .control import StationCatalog, StationIdRegistry
    from .models import Stations

    try:
        station_id = int(station_id)
    except (TypeError, ValueError):
        return None
    for model in (StationIdRegistry, StationCatalog):
        rows = _control_rows(model, ids=[station_id], columns=("station_code",))
        if rows:
            return rows[0][0]
    code = (
        Stations.objects.filter(pk=station_id)
        .values_list("station_code", flat=True)
        .first()
    )
    return code or None


def station_options() -> list[StationRef]:
    """Every station an operator may attach a record to, by name.

    The catalog (every station the pipeline serves, public or private) and
    gold, by code; a station in both is listed once, with the catalog's name
    and the registry's id. Retired stations are not offered for new records:
    existing rows keep pointing at them all the same.
    """
    from .control import StationCatalog
    from .models import Stations

    codes = {
        code
        for (code,) in _control_rows(StationCatalog, columns=("station_code",))
        if code
    }
    codes |= set(
        Stations.objects.exclude(station_code="").values_list("station_code", flat=True)
    )
    refs = station_refs(codes).values()
    return sorted(
        (ref for ref in refs if ref.id is not None),
        key=lambda ref: (ref.name.casefold(), ref.station_code),
    )


def station_name_expression(code_field: str = "station_code"):
    """The station's name for a queryset of ``station_code`` rows, as SQL.

    For admin changelists, which need to sort and search on the name: a
    correlated subquery on the catalog, then on gold, then the code itself,
    the same precedence as :func:`station_refs`. Both relations are on the
    rows' own connection; this is a subquery, not a join across databases.
    """
    from django.db.models import F, OuterRef, Subquery, TextField
    from django.db.models.functions import Cast, Coalesce

    from .control import StationCatalog
    from .models import Stations

    return Coalesce(
        Subquery(
            StationCatalog.objects.filter(station_code=OuterRef(code_field)).values(
                "name"
            )[:1],
            output_field=TextField(),
        ),
        Subquery(
            Stations.objects.filter(station_code=OuterRef(code_field)).values("name")[
                :1
            ],
            output_field=TextField(),
        ),
        Cast(F(code_field), TextField()),
        output_field=TextField(),
    )


def attach_station_refs(rows) -> list:
    """Resolve every row's station in one pass and cache it on the row.

    ``rows`` are instances of the models carrying ``station_code`` (see
    ``api.models.StationCodeReference``); their ``station`` property then
    answers from the cache instead of querying once per row.
    """
    rows = list(rows)
    refs = station_refs(row.station_code for row in rows)
    for row in rows:
        row.cache_station_ref(refs.get(row.station_code))
    return rows
