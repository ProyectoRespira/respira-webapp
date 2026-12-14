"""Public followers exist only for stations the public may see (WEB 07).

A :class:`DeviceFollower` is a public, unauthenticated subscription: whoever
holds it is told about the station's air. A station made private must stop
reaching them at once, so when a publication change takes a station out of
public view this removes its followers, inside the transaction that made the
change (see :data:`api.publication.station_visibility_changed`). Individual,
bulk and per-source changes all arrive here, because they all go through
:func:`api.publication.apply_policy_changes`; a receiver that raises rolls
the policy change back with it.

"Out of public view" is what the public API already uses: not public, or
public from a date still to come. A station rescheduled into the future is
hidden until then, and the follow endpoint refuses it in the meantime, so the
followers it has are ones it could not have gained now.

Removed, not suspended. Publishing the station again does not bring them back:
whoever follows it afterwards chooses to, knowing what it is now. Nothing is
kept to restore them from, which is also why this is not a flag on the row.

What is kept: everything already sent. :class:`SensorAlert`,
:class:`InstitutionAlert` and :class:`PushBroadcast` rows are history and are
not touched. What is reset is the alerting *memory* that describes what the
removed followers were last told (``SensorAlertState.last_alerted_level`` and
``InstitutionAlertRuleState.is_firing``): nobody believes it any more, and
leaving it would have a republished station announce a recovery from a
warning its new followers never received, or stay silent through the first
crossing they should hear about.

The senders check visibility again before every send (see :mod:`api.push`),
so a policy changed outside Django, which sends no signal, still reaches no
public follower; its follows are simply left in place.
"""

from __future__ import annotations

import logging

from django.db.models import Q
from django.dispatch import receiver
from django.utils import timezone

from .models import DeviceFollower, InstitutionAlertRuleState, SensorAlertState
from .publication import station_visibility_changed

logger = logging.getLogger(__name__)


@receiver(
    station_visibility_changed,
    dispatch_uid="api.public_followers.remove_followers_of_hidden_stations",
)
def remove_followers_of_hidden_stations(sender, impacts, **kwargs) -> None:
    """Delete the public follows of every station the change took out of view.

    ``impacts`` only lists stations whose effective decision changed. One that
    stays hidden but changes how (a station policy now deciding instead of its
    source, say) is included too, which is harmless: it has no followers left
    to delete, unless it gained them before WEB 04 guarded the follow endpoint,
    in which case they should go as well.
    """
    now = timezone.now()
    hidden = [impact for impact in impacts if not impact.after.is_visible(now)]
    if not hidden:
        return

    codes = [impact.station_code for impact in hidden]
    station_ids = [impact.station_id for impact in hidden]

    removed, _ = DeviceFollower.objects.filter(station_code__in=codes).delete()

    SensorAlertState.objects.filter(station_code__in=codes).exclude(
        last_alerted_level=""
    ).update(last_alerted_level="", updated_at=now)
    # By id as well as code: a rule's `station_code` stays blank until the
    # backfill has run, while its `station` id is what the senders use today.
    InstitutionAlertRuleState.objects.filter(
        Q(rule__station_code__in=codes) | Q(rule__station_id__in=station_ids),
        is_firing=True,
    ).update(is_firing=False, updated_at=now)

    # Counts only: a station code can belong to a private station, and logs
    # travel further than this database.
    logger.info(
        "Removed %d public follow(s) of %d station(s) taken out of public view.",
        removed,
        len(hidden),
    )
