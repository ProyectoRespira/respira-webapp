"""Resolve ``station_code`` for the operational models, and gate the cutover on it.

The six operational models used to point at a station through a FK to
``stations.id``; ``0036`` gave them a ``station_code`` column beside it. This
module fills that column and says whether every row that matters has one.
``manage.py backfill_station_codes`` is the operator's way in. The cutover
that drops the FKs (``0039_station_code_cutover``) runs only once
``0038_station_code_cutover_gate`` has applied the unambiguous fills
(:func:`apply` over :func:`plan`) and passed :func:`assert_cutover_ready`.

Everything takes an ``apps`` registry so that call works with the historical
models a migration hands it. After the cutover ``station_id`` is a plain
integer, the registry id of the code, so the same reads keep working.

Where the code comes from
-------------------------
From ``respira_control.station_id_registry`` (owned by respira-data), and
only from there. It is the one place that maps an id to a code for good: ids
are assigned once, never reused, and kept when a station leaves the
inventory. Gold's ``stations`` is used only as a cross-check. Before the
registry, gold ids were a ``row_number()`` over the codes, so "the code gold
lists for this id today" is a mapping by position. It is right only if no
station was added since the row was written, and nothing here can tell
whether one was. When gold and the registry disagree about an id, the row is
reported as ambiguous and left alone.

What each status means
----------------------
``ok``         The row's code is the one the registry gives its ``station_id``.
``fill``       Blank, and the registry resolves it without ambiguity. Written
               by ``--apply``.
``stale``      Has a code, but the registry gives ``station_id`` another one:
               the station was changed in the admin after the backfill. Only
               rewritten with ``--include-stale``, after a human has looked.
``ambiguous``  The registry and gold disagree about this id or this code.
``missing``    No registry row for the id, or the registry cannot be read.

Rows without a station (a ``PushBroadcast`` to all users or to an
institution) have nothing to resolve and are left out.

Contracts, station details and alert rules must all be ``ok`` before the
cutover, whatever their status or age: once the FK is gone a row without a
code has lost its station for good. Alerts, broadcasts and action logs are
history; they are reported but do not block.

Messages and exceptions here carry model names, primary keys and counts,
never station codes. The cutover's migration output ends up in CI logs, and
a code can belong to a private station. Codes and names are only printed by
``backfill_station_codes --list``, which an operator runs on purpose, in a
shell, to review the associations.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from enum import StrEnum

from django.apps import apps as global_apps
from django.db import DatabaseError, connections, transaction

REGISTRY_TABLE = "respira_control.station_id_registry"

# Order is the order of the report.
STATION_CODE_MODELS = (
    "StationDetails",
    "InstitutionContract",
    "InstitutionAlertRule",
    "InstitutionAlert",
    "PushBroadcast",
    "ActionLog",
)
CUTOVER_BLOCKING_MODELS = frozenset(
    {"StationDetails", "InstitutionContract", "InstitutionAlertRule"}
)

_BLOCKING_IN_ORDER = tuple(
    m for m in STATION_CODE_MODELS if m in CUTOVER_BLOCKING_MODELS
)

# How many primary keys an error message lists per model before eliding.
_MAX_PKS_IN_MESSAGE = 20


class Status(StrEnum):
    OK = "ok"
    FILL = "fill"
    STALE = "stale"
    AMBIGUOUS = "ambiguous"
    MISSING = "missing"


class CutoverBlocked(RuntimeError):
    """Raised when contracts, details or rules still lack a verified code."""


@dataclass(frozen=True)
class CodeSources:
    """The registry's and gold's id/code pairs, read once per pass.

    ``registry`` is ``None`` when it cannot be used, with
    ``registry_problem`` saying why.
    """

    registry: dict[int, set[str]] | None
    registry_problem: str
    gold_code_by_id: dict[int, str]
    gold_ids_by_code: dict[str, set[int]]
    gold_name_by_id: dict[int, str]


@dataclass(frozen=True)
class RowResolution:
    model: str
    pk: int
    institution: str
    station_id: int
    current_code: str
    target_code: str | None
    status: Status
    reason: str

    @property
    def blocks_cutover(self) -> bool:
        return self.model in CUTOVER_BLOCKING_MODELS and self.status != Status.OK


def read_registry(using: str = "default") -> tuple[dict[int, set[str]] | None, str]:
    """``station_id -> codes`` from the registry, or ``None`` and the reason.

    Each check runs before the read it protects, so a database where
    respira-data has not provisioned ``respira_control`` yet (CI, a fresh dev
    database, or a deploy that got ahead of ``warehouse_bootstrap``) gets a
    reason instead of an error. The read itself is wrapped in a savepoint so
    an unexpected failure does not poison the caller's transaction, which
    in a migration is the whole migration.
    """
    connection = connections[using]
    try:
        with transaction.atomic(using=using), connection.cursor() as cursor:
            cursor.execute(
                "SELECT has_schema_privilege(oid, 'USAGE') "
                "FROM pg_catalog.pg_namespace WHERE nspname = 'respira_control'"
            )
            row = cursor.fetchone()
            if row is None:
                return None, "schema respira_control does not exist"
            if not row[0]:
                return None, "this role has no USAGE on schema respira_control"

            cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [REGISTRY_TABLE])
            if not cursor.fetchone()[0]:
                return None, f"{REGISTRY_TABLE} does not exist"

            cursor.execute("SELECT has_table_privilege(%s, 'SELECT')", [REGISTRY_TABLE])
            if not cursor.fetchone()[0]:
                return None, f"this role cannot SELECT from {REGISTRY_TABLE}"

            cursor.execute(f"SELECT station_id, station_code FROM {REGISTRY_TABLE}")
            pairs = cursor.fetchall()
    except DatabaseError as exc:
        # The class name only: a driver message can quote values.
        return None, f"reading {REGISTRY_TABLE} failed ({type(exc).__name__})"

    if not pairs:
        # An empty registry means respira-data's initial load has not run, not
        # that every station is unknown. Same distinction its own sync makes.
        return None, f"{REGISTRY_TABLE} is empty (initial load not run yet)"

    registry: dict[int, set[str]] = defaultdict(set)
    for station_id, code in pairs:
        registry[station_id].add(code)
    return dict(registry), ""


def load_code_sources(apps=global_apps, using: str = "default") -> CodeSources:
    registry, problem = read_registry(using)

    Stations = apps.get_model("api", "Stations")
    gold_code_by_id: dict[int, str] = {}
    gold_name_by_id: dict[int, str] = {}
    gold_ids_by_code: dict[str, set[int]] = defaultdict(set)
    for station_id, code, name in Stations._base_manager.using(using).values_list(
        "id", "station_code", "name"
    ):
        gold_code_by_id[station_id] = code or ""
        gold_name_by_id[station_id] = name
        if code:
            gold_ids_by_code[code].add(station_id)

    return CodeSources(
        registry=registry,
        registry_problem=problem,
        gold_code_by_id=gold_code_by_id,
        gold_ids_by_code=dict(gold_ids_by_code),
        gold_name_by_id=gold_name_by_id,
    )


def resolve(
    station_id: int, current_code: str, sources: CodeSources
) -> tuple[Status, str | None, str]:
    """Status, target code and reason for one row's ``station_id``."""
    if sources.registry is None:
        return Status.MISSING, None, f"registry unavailable: {sources.registry_problem}"

    codes = sources.registry.get(station_id, set())
    if not codes:
        return Status.MISSING, None, "station id not in the registry"
    if len(codes) > 1:
        return Status.AMBIGUOUS, None, "registry lists several codes for this id"
    (target,) = codes

    gold_code = sources.gold_code_by_id.get(station_id)
    if gold_code and gold_code != target:
        return Status.AMBIGUOUS, None, "gold lists another code for this id"
    if sources.gold_ids_by_code.get(target, set()) - {station_id}:
        return Status.AMBIGUOUS, None, "gold lists this code under another id"

    if current_code == target:
        return Status.OK, target, ""
    if not current_code:
        return Status.FILL, target, ""
    return (
        Status.STALE,
        target,
        "stored code differs from the registry's for the current station",
    )


def _institution_label(row: dict) -> str:
    return (
        row.get("institution__display_name") or row.get("institution__legal_name") or ""
    )


def plan(
    apps=global_apps,
    using: str = "default",
    model_names=STATION_CODE_MODELS,
    sources: CodeSources | None = None,
) -> list[RowResolution]:
    """Resolve every row of ``model_names`` that points at a station.

    Reads only: the operational rows, gold ``stations`` and the registry are
    queried separately and matched in Python, never joined, so this keeps
    working once gold and the private stations sit behind another connection.
    """
    if sources is None:
        sources = load_code_sources(apps, using)

    resolutions = []
    for model_name in model_names:
        Model = apps.get_model("api", model_name)
        columns = ["pk", "station_id", "station_code"]
        if any(f.name == "institution" for f in Model._meta.get_fields()):
            columns += ["institution__display_name", "institution__legal_name"]
        rows = (
            Model._base_manager.using(using)
            .filter(station_id__isnull=False)
            .order_by("pk")
            .values(*columns)
        )
        for row in rows:
            status, target, reason = resolve(
                row["station_id"], row["station_code"], sources
            )
            resolutions.append(
                RowResolution(
                    model=model_name,
                    pk=row["pk"],
                    institution=_institution_label(row),
                    station_id=row["station_id"],
                    current_code=row["station_code"],
                    target_code=target,
                    status=status,
                    reason=reason,
                )
            )
    return resolutions


def apply(
    resolutions: list[RowResolution],
    apps=global_apps,
    using: str = "default",
    include_stale: bool = False,
) -> tuple[int, int]:
    """Write the resolved codes; returns ``(written, skipped)``.

    Each update is conditional on the row still holding the ``station_id``
    and ``station_code`` it was planned from, so a row an operator edited in
    the meantime is skipped rather than overwritten, and is picked up by the
    next run. ``QuerySet.update`` leaves ``updated_at`` alone, so the backfill
    does not show up as an edit of the contract or rule.
    """
    writable = {Status.FILL} | ({Status.STALE} if include_stale else set())
    written = skipped = 0
    with transaction.atomic(using=using):
        for resolution in resolutions:
            if resolution.status not in writable:
                continue
            Model = apps.get_model("api", resolution.model)
            updated = (
                Model._base_manager.using(using)
                .filter(
                    pk=resolution.pk,
                    station_id=resolution.station_id,
                    station_code=resolution.current_code,
                )
                .update(station_code=resolution.target_code)
            )
            if updated:
                written += 1
            else:
                skipped += 1
    return written, skipped


def cutover_blockers(
    apps=global_apps, using: str = "default", sources: CodeSources | None = None
) -> list[RowResolution]:
    """Contracts, details and rules whose code is not ``ok``."""
    return [
        r for r in plan(apps, using, _BLOCKING_IN_ORDER, sources) if r.blocks_cutover
    ]


def describe_blockers(blockers: list[RowResolution]) -> str:
    """Counts and primary keys per model and status; never a station code."""
    by_model: dict[str, list[RowResolution]] = defaultdict(list)
    for blocker in blockers:
        by_model[blocker.model].append(blocker)

    lines = []
    for model_name in STATION_CODE_MODELS:
        rows = by_model.get(model_name)
        if not rows:
            continue
        counts = Counter(r.status.value for r in rows)
        summary = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
        pks = [str(r.pk) for r in rows[:_MAX_PKS_IN_MESSAGE]]
        if len(rows) > _MAX_PKS_IN_MESSAGE:
            pks.append("…")
        lines.append(f"  {model_name}: {summary} (pk {', '.join(pks)})")
    return "\n".join(lines)


def assert_cutover_ready(apps=global_apps, using: str = "default") -> None:
    """Refuse to go on while contracts, details or rules lack a verified code.

    A database with none of those rows passes even without a registry, which
    is what lets the cutover migrate CI and a fresh dev database.
    """
    blockers = cutover_blockers(apps, using)
    if blockers:
        raise CutoverBlocked(
            "The station_code cutover is blocked: these rows have no verified "
            "station code.\n"
            f"{describe_blockers(blockers)}\n"
            "Run `manage.py backfill_station_codes --list` to review them."
        )
