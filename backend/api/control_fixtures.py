"""Test fixtures for ``respira_control``: put gold stations in the catalog and publish them.

Test-only, like ``seed_for_tests``. Tests build gold stations directly, but
the public API only shows a station the effective policy makes public, and
that policy is resolved over the catalog. These helpers write what the
pipeline and an operator would have written: a registry entry and a catalog
row matching the gold station, and a policy for it.

Not named ``test*.py`` so the test runner does not collect it.
"""

from datetime import datetime, timedelta

from django.utils import timezone

from .control import (
    SourcePublicationPolicy,
    StationCatalog,
    StationIdRegistry,
    StationPublicationPolicy,
)

TEST_SOURCE = "test_source"

# Far enough back that no reading a test seeds predates it.
LONG_AGO = datetime(2000, 1, 1, tzinfo=timezone.get_fixed_timezone(0))


def catalog_station(station, *, sources=(TEST_SOURCE,), name=None, is_active=True):
    """Register ``station`` (a gold ``Stations`` row) and add it to the catalog.

    Its id and code are the gold row's, as the registry guarantees in a real
    deployment. A gold station seeded without a code gets one here
    (``test_station_<id>``), since the catalog is keyed by it. Idempotent.
    """
    if not station.station_code:
        station.station_code = f"test_station_{station.id}"
        station.update_for_tests(update_fields=["station_code"])
    if not StationIdRegistry.objects.filter(pk=station.station_code).exists():
        StationIdRegistry.seed_for_tests(
            station_code=station.station_code,
            station_id=station.id,
            first_seen_at=timezone.now() - timedelta(days=1),
        )
    existing = StationCatalog.objects.filter(pk=station.station_code).first()
    if existing is not None:
        return existing
    return StationCatalog.seed_for_tests(
        station_code=station.station_code,
        station_id=station.id,
        name=name or station.name,
        source_codes=sorted(sources),
        is_active=is_active,
        refreshed_at=timezone.now(),
    )


def publish_for_tests(*stations, publish_from=LONG_AGO, reason="Published by a test."):
    """Make each gold station public through an explicit station policy.

    Written directly, without an audit row: this stands for a policy that
    already exists when the test starts, not for a change the test makes.
    """
    for station in stations:
        catalog_station(station)
        StationPublicationPolicy.objects.update_or_create(
            station_code=station.station_code,
            defaults={
                "is_public": True,
                "publish_from": publish_from,
                "reason": reason,
                "updated_by": "tests@example.com",
            },
        )


def make_private_for_tests(*stations, reason="Made private by a test."):
    """Give each gold station an explicit private policy (no audit row)."""
    for station in stations:
        catalog_station(station)
        StationPublicationPolicy.objects.update_or_create(
            station_code=station.station_code,
            defaults={
                "is_public": False,
                "publish_from": None,
                "reason": reason,
                "updated_by": "tests@example.com",
            },
        )


def set_source_policy_for_tests(
    source_code, *, is_public, publish_from=LONG_AGO, reason="Set by a test."
):
    SourcePublicationPolicy.objects.update_or_create(
        source_code=source_code,
        defaults={
            "is_public": is_public,
            "publish_from": publish_from if is_public else None,
            "reason": reason,
            "updated_by": "tests@example.com",
        },
    )
