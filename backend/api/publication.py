"""Changing who may see a station: the one write path for publication policies.

Every change to ``station_publication_policy`` or ``source_publication_policy``
goes through :func:`apply_policy_changes`, whether it comes from a bulk action
on the station list or from the source policy form. Keeping a single path is
what lets it guarantee, for every caller, what the respira-data contract asks
of the backend:

* the policy row and its audit row are written in the same transaction, so a
  change can never take effect without its history, nor be recorded without
  taking effect; both timestamps come from the transaction clock and agree;
* the audit never receives an explicit ``id`` (see
  ``StationPublicationPolicyAudit``);
* a public policy always carries ``publish_from`` and every change a reason,
  checked here and not only in the forms;
* a station is published only if it is in the catalog: the routing snapshot
  fails the whole pipeline on a public policy for an unknown code, on purpose,
  because it is most likely a typo.

What a change *does* is never computed here. Precedence between station and
source policies lives in the ``effective_station_policy`` view, which the
pipeline reads too, and this module reads it back before and after writing.
:func:`preview_policy_changes` does the same inside a savepoint that it then
rolls back, so the preview an operator confirms is the view's own answer and
cannot drift from what the pipeline will decide.

After a change, :data:`station_visibility_changed` is sent inside the same
transaction with the stations whose effective decision changed. Nothing
listens yet; it is where WEB 07 (removing public followers from a station
that becomes private) hooks in, for individual, bulk and source changes alike,
and a receiver that raises rolls the whole change back.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.contrib.postgres.functions import TransactionNow
from django.core.exceptions import ValidationError
from django.db import transaction
from django.dispatch import Signal
from django.utils import timezone

from .control import (
    EffectiveStationPolicy,
    SourcePublicationPolicy,
    StationCatalog,
    StationPublicationPolicy,
    StationPublicationPolicyAudit,
)

SCOPE_STATION = StationPublicationPolicyAudit.Scope.STATION
SCOPE_SOURCE = StationPublicationPolicyAudit.Scope.SOURCE

# Sent with ``impacts`` (a list of StationImpact whose effective decision
# changed), ``actor`` and ``reason``, inside the transaction that wrote the
# policies. See the module docstring.
station_visibility_changed = Signal()


@dataclass(frozen=True)
class EffectiveState:
    """One station's effective decision, as ``effective_station_policy`` states it."""

    is_public: bool
    publish_from: datetime | None
    decision_source: str

    def is_visible(self, now: datetime | None = None) -> bool:
        """Whether the public API shows the station at ``now``.

        A public decision with a future ``publish_from`` is scheduled, not
        visible: the view states the decision and leaves the date to its
        consumers.
        """
        now = now or timezone.now()
        return (
            self.is_public
            and self.publish_from is not None
            and self.publish_from <= now
        )

    def label(self, now: datetime | None = None) -> str:
        if not self.is_public:
            return "Private"
        if self.is_visible(now):
            return "Public"
        return "Scheduled"

    def describe(self) -> str:
        """The state in one line, for previews: visibility, date and what decided it."""
        text = self.label()
        if self.is_public and self.publish_from is not None:
            text += f" from {self.publish_from:%Y-%m-%d %H:%M} UTC"
        decided_by = EffectiveStationPolicy.DecisionSource(self.decision_source).label
        return f"{text} · {decided_by}"


# What a station without a row in the view is treated as: private by default.
# The view has one row per catalog station, so this only applies to codes that
# are not in the catalog, but it keeps "no answer" from ever reading as public.
PRIVATE_BY_DEFAULT = EffectiveState(
    is_public=False,
    publish_from=None,
    decision_source=EffectiveStationPolicy.DecisionSource.DEFAULT,
)


@dataclass(frozen=True)
class PolicyChange:
    """One requested policy write.

    ``is_public=None`` removes an explicit policy, so the target falls back to
    the next rule in the precedence (a station to its sources). Only station
    policies can be removed from the Admin: a source with no policy and a
    private one have the same effect, and the second leaves a reason behind.
    """

    scope: str
    target_code: str
    is_public: bool | None
    publish_from: datetime | None = None


@dataclass(frozen=True)
class StationImpact:
    """How one catalog station's effective decision changes."""

    station_code: str
    station_id: int
    name: str
    before: EffectiveState
    after: EffectiveState

    @property
    def changed(self) -> bool:
        return self.before != self.after


@dataclass(frozen=True)
class PolicyPreview:
    """Everything an operator confirms before a change is written.

    ``impacts`` covers every catalog station the change reaches: the selected
    stations for a station change, every station fed by the source for a
    source change. ``unchanged_policies`` names the targets whose explicit
    policy already says exactly what was asked, which are skipped rather than
    re-audited.
    """

    changes: tuple[PolicyChange, ...]
    impacts: tuple[StationImpact, ...]
    unchanged_policies: tuple[str, ...]

    @property
    def changed_impacts(self) -> tuple[StationImpact, ...]:
        return tuple(impact for impact in self.impacts if impact.changed)

    def digest(self) -> str:
        """A fingerprint of the change and of the states it was previewed against.

        Carried by the confirmation form and recomputed on submit, so a
        preview made stale by another operator's change is shown again instead
        of being applied blind.
        """
        payload = {
            "changes": [
                [c.scope, c.target_code, c.is_public, _iso(c.publish_from)]
                for c in self.changes
            ],
            "impacts": [
                [
                    impact.station_code,
                    _state_key(impact.before),
                    _state_key(impact.after),
                ]
                for impact in self.impacts
            ],
            "unchanged": list(self.unchanged_policies),
        }
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _state_key(state: EffectiveState) -> list:
    return [state.is_public, _iso(state.publish_from), state.decision_source]


# --- reads -------------------------------------------------------------------


def effective_states(station_codes=None) -> dict[str, EffectiveState]:
    """The view's decision per station code, optionally for some codes only."""
    rows = EffectiveStationPolicy.objects.all()
    if station_codes is not None:
        rows = rows.filter(station_code__in=list(station_codes))
    return {
        row.station_code: EffectiveState(
            is_public=row.is_public,
            publish_from=row.publish_from,
            decision_source=row.decision_source,
        )
        for row in rows
    }


def known_source_codes() -> list[str]:
    """Every source code a catalog station is fed by, or a policy names, sorted."""
    codes = set(SourcePublicationPolicy.objects.values_list("source_code", flat=True))
    for source_codes in StationCatalog.objects.values_list("source_codes", flat=True):
        codes.update(source_codes)
    return sorted(codes)


def stations_fed_by(source_code: str):
    """Catalog stations with ``source_code`` among their sources."""
    return StationCatalog.objects.filter(source_codes__contains=[source_code])


def _affected_catalog(changes) -> list[StationCatalog]:
    station_codes = {c.target_code for c in changes if c.scope == SCOPE_STATION}
    source_codes = {c.target_code for c in changes if c.scope == SCOPE_SOURCE}
    rows = {
        row.station_code: row
        for row in StationCatalog.objects.filter(station_code__in=station_codes)
    }
    for source_code in source_codes:
        for row in stations_fed_by(source_code):
            rows[row.station_code] = row
    return sorted(rows.values(), key=lambda row: (row.name, row.station_code))


# --- validation --------------------------------------------------------------


def _validate(changes, reason: str) -> None:
    if not changes:
        raise ValidationError("Select at least one station or source.")
    if not (reason or "").strip():
        raise ValidationError("A reason is required for every publication change.")
    catalog_codes = set(
        StationCatalog.objects.filter(
            station_code__in=[
                c.target_code for c in changes if c.scope == SCOPE_STATION
            ]
        ).values_list("station_code", flat=True)
    )
    for change in changes:
        if change.scope not in (SCOPE_STATION, SCOPE_SOURCE):
            raise ValidationError(f"Unknown policy scope {change.scope!r}.")
        if not (change.target_code or "").strip():
            raise ValidationError("A policy needs a station or source code.")
        if change.is_public and change.publish_from is None:
            raise ValidationError(
                "Publishing requires the date data may be published from."
            )
        if change.scope == SCOPE_SOURCE:
            if change.is_public is None:
                raise ValidationError(
                    "Source policies are set to private, not removed."
                )
            if len(change.target_code) > 64:
                raise ValidationError("Source codes are at most 64 characters.")
        elif change.is_public and change.target_code not in catalog_codes:
            # The routing snapshot refuses a public policy for a code missing
            # from the catalog and stops the pipeline; refusing it here keeps
            # a typo from getting that far.
            raise ValidationError("Only stations in the catalog can be published.")


# --- writes ------------------------------------------------------------------


_POLICY_MODELS: dict[str, tuple[Any, str]] = {
    SCOPE_STATION: (StationPublicationPolicy, "station_code"),
    SCOPE_SOURCE: (SourcePublicationPolicy, "source_code"),
}


def _write_policy(change: PolicyChange, *, actor: str, reason: str, audit: bool):
    """Write one policy row (and its audit row). Returns False for a no-op.

    The existing row is locked first, so two operators changing the same
    target serialise and each audit row's "previous" values are the ones its
    change actually replaced.
    """
    model, key = _POLICY_MODELS[change.scope]
    current = model.objects.select_for_update().filter(pk=change.target_code).first()
    # A private policy carries no date: the view ignores it anyway, and a
    # stale one left on the row would read as a publication date.
    publish_from = change.publish_from if change.is_public else None

    if change.is_public is None:
        if current is None:
            return False
        model.objects.filter(pk=change.target_code).delete()
    elif current is None:
        model.objects.create(
            **{key: change.target_code},
            is_public=change.is_public,
            publish_from=publish_from,
            reason=reason,
            updated_by=actor,
        )
    elif current.is_public == change.is_public and current.publish_from == publish_from:
        return False
    else:
        # `updated_at` has no update trigger; setting it is the backend's job.
        # TransactionNow keeps it equal to the audit row's `changed_at`.
        model.objects.filter(pk=change.target_code).update(
            is_public=change.is_public,
            publish_from=publish_from,
            reason=reason,
            updated_by=actor,
            updated_at=TransactionNow(),
        )

    if audit:
        StationPublicationPolicyAudit.objects.create(
            scope=change.scope,
            target_code=change.target_code,
            previous_is_public=current.is_public if current else None,
            previous_publish_from=current.publish_from if current else None,
            new_is_public=change.is_public,
            new_publish_from=publish_from,
            reason=reason,
            actor=actor,
        )
    return True


def _impacts(catalog_rows, before, after) -> tuple[StationImpact, ...]:
    return tuple(
        StationImpact(
            station_code=row.station_code,
            station_id=row.station_id,
            name=row.name,
            before=before.get(row.station_code, PRIVATE_BY_DEFAULT),
            after=after.get(row.station_code, PRIVATE_BY_DEFAULT),
        )
        for row in catalog_rows
    )


class _DiscardPreview(Exception):
    """Raised to roll back the savepoint a preview wrote into."""


def preview_policy_changes(changes, *, actor: str, reason: str) -> PolicyPreview:
    """What ``changes`` would do, without doing it.

    Writes the policies inside a savepoint, reads the view, and rolls back:
    the preview is the view's own answer rather than a reimplementation of
    its precedence. No audit row is written, and nothing is committed.
    """
    changes = tuple(changes)
    reason = (reason or "").strip()
    _validate(changes, reason)
    catalog_rows = _affected_catalog(changes)
    codes = [row.station_code for row in catalog_rows]

    unchanged: list[str] = []
    before: dict[str, EffectiveState] = {}
    after: dict[str, EffectiveState] = {}
    try:
        with transaction.atomic():
            before = effective_states(codes)
            for change in changes:
                if not _write_policy(change, actor=actor, reason=reason, audit=False):
                    unchanged.append(change.target_code)
            after = effective_states(codes)
            raise _DiscardPreview
    except _DiscardPreview:
        pass

    return PolicyPreview(
        changes=changes,
        impacts=_impacts(catalog_rows, before, after),
        unchanged_policies=tuple(unchanged),
    )


def apply_policy_changes(changes, *, actor: str, reason: str) -> PolicyPreview:
    """Write ``changes`` and their audit rows in one transaction.

    Returns what was done, in the same shape as the preview. Targets whose
    explicit policy already matches are skipped, without an audit row: the
    audit records changes, and re-recording an identical decision would bury
    the ones that mattered.
    """
    changes = tuple(changes)
    reason = (reason or "").strip()
    _validate(changes, reason)

    with transaction.atomic():
        catalog_rows = _affected_catalog(changes)
        codes = [row.station_code for row in catalog_rows]
        before = effective_states(codes)
        unchanged = [
            change.target_code
            for change in changes
            if not _write_policy(change, actor=actor, reason=reason, audit=True)
        ]
        after = effective_states(codes)
        result = PolicyPreview(
            changes=changes,
            impacts=_impacts(catalog_rows, before, after),
            unchanged_policies=tuple(unchanged),
        )
        if result.changed_impacts:
            station_visibility_changed.send(
                sender=apply_policy_changes,
                impacts=list(result.changed_impacts),
                actor=actor,
                reason=reason,
            )
    return result
