"""Add ``station_code`` beside ``station`` on the six operational models.

First half of moving these models off ``stations.id`` (WEB 01). Gold will stop
listing private stations, so a FK into it can no longer be how a contract,
its rules or its history find their station; the station's code can.

Schema only, and purely additive: the columns land in ``django_admin`` with
the tables they belong to, ``station`` and its FK are untouched, and reversing
drops the columns without losing anything ``station`` does not still hold.

The columns are filled by ``manage.py backfill_station_codes``, not here:

* The code is read from ``respira_control.station_id_registry``, which
  respira-data provisions. It does not exist in CI or in a fresh dev database,
  and in a deployed environment it may be provisioned after this migration
  ran. The registry is required because it is the only stable map from id
  to code: gold ids used to be a ``row_number()``, so reading the code that
  gold lists for an id today would be a mapping by position.
* The result has to be reviewed before it is written, and the same pass
  has to be rerun until the cutover, so it cannot be a migration that runs
  once.

No station code appears in this file: every value comes from the database
the command runs against.
"""

from django.db import migrations, models


def _station_code_field():
    # Spelled out rather than imported from api.models, so this migration keeps
    # adding the same column whatever the model later says.
    return models.CharField(
        blank=True,
        default="",
        editable=False,
        help_text=(
            "The station's stable code, copied from the station id registry "
            "by the backfill_station_codes command. Blank until resolved."
        ),
        max_length=255,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0035_remove_legacy_institution_type"),
    ]

    operations = [
        migrations.AddField(
            model_name=model_name,
            name="station_code",
            field=_station_code_field(),
        )
        for model_name in (
            "stationdetails",
            "institutioncontract",
            "institutionalert",
            "institutionalertrule",
            "pushbroadcast",
            "actionlog",
        )
    ]
