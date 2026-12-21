"""Models reflecting ``respira_control``, the schema respira-data owns.

``respira_control`` holds what the pipeline and this backend share to decide
which stations are public: the permanent station id registry, the station
catalog, the publication policies the Admin writes, their append-only audit,
and the routing snapshots the pipeline takes. respira-data owns the DDL
(``pipelines/sql/05_respira_control.sql`` and ``06_respira_control_views.sql``,
run by its ``warehouse_bootstrap`` as the pipeline user); the contract both
repositories follow is ``docs/respira-control-contract.md`` there.

So every model here is unmanaged. Migrations record them in the model state
only, and the backend role could not run DDL in this schema anyway: it has no
``CREATE`` on it. ``db_table`` stays unqualified, like the gold tables, and is
resolved through the fixed ``search_path`` in ``backend/settings.py``.

Two kinds of models, matching the grants the backend role holds:

* The two policy tables and the audit are written by the Admin
  (``SELECT, INSERT, UPDATE, DELETE`` on the policies; ``SELECT, INSERT`` on
  the audit). Their definitions are the contract's, field for field, so
  ``full_clean()`` validates the same named constraints the database enforces.
  They are written only through ``api.publication``, which keeps the policy
  and its audit row in one transaction.
* Everything else is read-only for the backend: the pipeline writes the
  registry, the catalog and the routing snapshots, and
  ``effective_station_policy`` is a view. Those mix in
  :class:`ReadOnlyControlModel`, which refuses writes in the ORM itself, the
  same way ``ReadOnlyGoldModel`` does for ``respira_gold``; the database would
  refuse them too, on privileges, but a clear error at the call site beats a
  permission error from production.

Tests and fresh dev databases have no pipeline to create these relations, so
``0037_respira_control`` creates them there, and only there (see that
migration for how it tells the two apart).
"""

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.functions import TransactionNow
from django.db import models
from django.db.models import Q
from django.db.models.functions import Length, Trim
from django.db.models.lookups import GreaterThan

# The schema every model in this module lives in. Kept here so settings, the
# dev-only migration and the ownership tests name it from one place.
CONTROL_SCHEMA = "respira_control"


class ControlTableWriteError(RuntimeError):
    """Raised when application code attempts to write a pipeline-owned control table."""


def _blocked(model_name, method_name):
    raise ControlTableWriteError(
        f"{model_name}.objects.{method_name}() targets a {CONTROL_SCHEMA} "
        "relation written only by the data pipeline; the backend must not "
        "write to it."
    )


class ReadOnlyControlQuerySet(models.QuerySet):
    """QuerySet whose bulk-write entry points refuse to run.

    ``bulk_create``, ``update`` and ``delete`` issue SQL directly and never go
    through an instance's ``save()``/``delete()``, so they need their own
    guard.
    """

    def bulk_create(self, *args, **kwargs):
        _blocked(self.model.__name__, "bulk_create")

    def bulk_update(self, *args, **kwargs):
        _blocked(self.model.__name__, "bulk_update")

    def update(self, *args, **kwargs):
        _blocked(self.model.__name__, "update")

    def delete(self, *args, **kwargs):
        _blocked(self.model.__name__, "delete")


class ReadOnlyControlModel(models.Model):
    """Mixin for the ``respira_control`` relations only the pipeline writes.

    Mirrors ``api.gold.ReadOnlyGoldModel`` rather than reusing it: being a
    gold model is also how the schema-ownership tests decide a table lives in
    ``respira_gold``, and these do not.
    """

    objects = ReadOnlyControlQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        _blocked(type(self).__name__, "save")

    def delete(self, *args, **kwargs):
        _blocked(type(self).__name__, "delete")

    @classmethod
    def seed_for_tests(cls, **kwargs):
        """Insert a row bypassing the write guard, for test fixtures only.

        Tests build a dev-only copy of these relations (see
        ``0037_respira_control``) and need rows the pipeline would write.
        """
        instance = cls(**kwargs)
        super(ReadOnlyControlModel, instance).save(force_insert=True)
        return instance


# ---------------------------------------------------------------------------
# Station identity (pipeline-written)
# ---------------------------------------------------------------------------


class StationIdRegistry(ReadOnlyControlModel):
    """The permanent ``station_code`` to ``station_id`` mapping.

    ``station_id`` is what the API exposes as ``stations.id``; it comes from a
    sequence only the pipeline may draw from and is never reused, which is what
    lets the backend trust an id across gold rebuilds.
    """

    station_code = models.CharField(max_length=255, primary_key=True)
    station_id = models.BigIntegerField(unique=True)
    first_seen_at = models.DateTimeField()
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "station_id_registry"
        verbose_name = "station id registry entry"
        verbose_name_plural = "station id registry"

    def __str__(self):
        return f"{self.station_code} → {self.station_id}"


class StationCatalog(ReadOnlyControlModel):
    """The current air-quality station inventory, refreshed by the pipeline.

    What the publication Admin lists: it is where every station with a policy
    decision lives, public or private. It deliberately carries no coordinates,
    which are sensitive for a private station.
    """

    station_code = models.CharField(max_length=255, primary_key=True)
    station_id = models.BigIntegerField(unique=True)
    name = models.TextField()
    source_codes = ArrayField(models.TextField())
    region_code = models.TextField(null=True, blank=True)
    is_active = models.BooleanField()
    refreshed_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "station_catalog"
        verbose_name = "station publication"
        verbose_name_plural = "station publication"

    def __str__(self):
        return self.name


class EffectiveStationPolicy(ReadOnlyControlModel):
    """The single resolution of whether a catalog station is public (a view).

    The pipeline and this backend both read this instead of each
    re-implementing the precedence (station policy, then all of the station's
    sources, then private), so they can never disagree about a station.
    ``publish_from`` may be in the future; consumers apply it, and the public
    API hides the station until then.
    """

    class DecisionSource(models.TextChoices):
        STATION = "station", "Station policy"
        SOURCE = "source", "Source policy"
        DEFAULT = "default", "Default (private)"

    station_code = models.CharField(max_length=255, primary_key=True)
    station_id = models.BigIntegerField()
    is_public = models.BooleanField()
    publish_from = models.DateTimeField(null=True, blank=True)
    decision_source = models.TextField(choices=DecisionSource.choices)

    class Meta:
        managed = False
        db_table = "effective_station_policy"
        verbose_name = "effective station policy"
        verbose_name_plural = "effective station policies"

    def __str__(self):
        return f"{self.station_code}: {'public' if self.is_public else 'private'}"


# ---------------------------------------------------------------------------
# Publication policies (written by the Admin, through api.publication)
# ---------------------------------------------------------------------------


class SourcePublicationPolicy(models.Model):
    """Whether stations fed by a data source may be published.

    A source without a row is private, and so is every station with a source
    that has none. ``updated_by`` is the actor's email rather than a foreign
    key: this schema must not depend on the backend's, and the policy must
    outlive the account that set it.
    """

    source_code = models.CharField(max_length=64, primary_key=True)
    is_public = models.BooleanField(db_default=False)
    publish_from = models.DateTimeField(null=True, blank=True)
    reason = models.TextField()
    updated_by = models.CharField(max_length=254)
    updated_at = models.DateTimeField(db_default=TransactionNow())

    class Meta:
        managed = False
        db_table = "source_publication_policy"
        verbose_name = "source publication policy"
        verbose_name_plural = "source publication policies"
        constraints = [
            models.CheckConstraint(
                condition=Q(is_public=False) | Q(publish_from__isnull=False),
                name="source_publication_policy_publish_from_required",
            ),
            models.CheckConstraint(
                condition=GreaterThan(Length(Trim("reason")), 0),
                name="source_publication_policy_reason_not_blank",
            ),
        ]

    def __str__(self):
        return self.source_code


class StationPublicationPolicy(models.Model):
    """An explicit publication decision for one station.

    Overrides its sources' policies in either direction. No foreign key to the
    catalog, on purpose: a private policy may be set for a code that has not
    reached the catalog yet.
    """

    station_code = models.CharField(max_length=255, primary_key=True)
    is_public = models.BooleanField(db_default=False)
    publish_from = models.DateTimeField(null=True, blank=True)
    reason = models.TextField()
    updated_by = models.CharField(max_length=254)
    updated_at = models.DateTimeField(db_default=TransactionNow())

    class Meta:
        managed = False
        db_table = "station_publication_policy"
        verbose_name = "station publication policy"
        verbose_name_plural = "station publication policies"
        constraints = [
            models.CheckConstraint(
                condition=Q(is_public=False) | Q(publish_from__isnull=False),
                name="station_publication_policy_publish_from_required",
            ),
            models.CheckConstraint(
                condition=GreaterThan(Length(Trim("reason")), 0),
                name="station_publication_policy_reason_not_blank",
            ),
        ]

    def __str__(self):
        return self.station_code


class StationPublicationPolicyAudit(models.Model):
    """One change to a station or source policy, as it happened.

    Append-only in the database: triggers reject ``UPDATE``, ``DELETE`` and
    ``TRUNCATE`` for every role, the owner included. Its own table rather than
    ``ActionLog``, which records what an institution did and is shown to it.

    Never set ``id`` when creating one, and never pass ids to
    ``bulk_create``: the identity column is ``generated by default``, so an
    explicit id is accepted without advancing the sequence, and once the
    sequence reaches that value every policy save fails on a row that, being
    append-only, can never be removed.
    """

    class Scope(models.TextChoices):
        STATION = "station", "station"
        SOURCE = "source", "source"

    id = models.BigAutoField(primary_key=True)
    scope = models.CharField(max_length=16, choices=Scope.choices)
    target_code = models.CharField(max_length=255)
    previous_is_public = models.BooleanField(null=True)
    previous_publish_from = models.DateTimeField(null=True)
    new_is_public = models.BooleanField(null=True)
    new_publish_from = models.DateTimeField(null=True)
    reason = models.TextField()
    actor = models.CharField(max_length=254)
    changed_at = models.DateTimeField(db_default=TransactionNow())

    class Meta:
        managed = False
        db_table = "station_publication_policy_audit"
        verbose_name = "publication policy change"
        verbose_name_plural = "publication policy history"
        ordering = ("-changed_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(scope__in=["station", "source"]),
                name="station_publication_policy_audit_scope_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["scope", "target_code", "-changed_at"],
                name="policy_audit_target_idx",
            ),
        ]

    def __str__(self):
        return f"{self.scope} {self.target_code} at {self.changed_at:%Y-%m-%d %H:%M}"


# ---------------------------------------------------------------------------
# Routing snapshots (pipeline-written)
# ---------------------------------------------------------------------------


class StationRoutingRun(ReadOnlyControlModel):
    """One routing snapshot taken by the pipeline.

    ``report`` runs only record the decision; ``enforce`` runs are the ones
    gold is reconciled to, and ``applied_at`` says when that happened. The
    backend reads these to tell whether gold already reflects a policy, never
    to decide visibility: that is ``effective_station_policy``'s job, and the
    public API applies it immediately.
    """

    run_id = models.TextField(primary_key=True)
    mode = models.CharField(max_length=16)
    created_at = models.DateTimeField()
    public_count = models.IntegerField()
    private_count = models.IntegerField()
    default_private_count = models.IntegerField()
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "station_routing_run"

    def __str__(self):
        return self.run_id


class StationRouting(ReadOnlyControlModel):
    """One station's decision within a routing snapshot."""

    pk = models.CompositePrimaryKey("run_id", "station_code")
    run_id = models.TextField()
    station_code = models.CharField(max_length=255)
    station_id = models.BigIntegerField()
    is_public = models.BooleanField()
    publish_from = models.DateTimeField(null=True, blank=True)
    decision_source = models.TextField()
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "station_routing"

    def __str__(self):
        return f"{self.run_id}: {self.station_code}"


# Every relation reflected here, for the schema-ownership tests and the
# dev-only migration. A tuple of db_table names in creation order.
CONTROL_TABLES = (
    "station_id_registry",
    "station_catalog",
    "source_publication_policy",
    "station_publication_policy",
    "station_publication_policy_audit",
    "station_routing_run",
    "station_routing",
)
CONTROL_VIEWS = ("effective_station_policy",)
