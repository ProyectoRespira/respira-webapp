"""Make ``station_code`` the station reference of the six operational models.

Second half of moving them off gold ``stations.id`` (WEB 02; the first half,
``0036``, added the column and ``backfill_station_codes`` filled it). After
this migration contracts, station details, alert rules, alerts, broadcasts
and action logs point at a station by its code alone, so they survive gold
no longer listing a private station, and nothing joins them to gold.

It only runs after ``0038_station_code_cutover_gate`` has verified that every
contract, station detail and alert rule holds the registry's code. Then:

1. Swap the uniqueness that named ``station`` for the same rule on
   ``station_code``. Neither can fail on verified rows: the registry maps
   ids to codes one to one.
2. Turn each ``station`` foreign key into a plain ``station_id`` integer.
   State only: the column, its values and its index (or, for station
   details, its unique constraint) stay exactly as they are, since the
   foreign key already had no database constraint (``db_constraint=False``).
   The API keeps answering with these ids, which the registry never changes.
3. Index ``station_code`` (unique for station details).

Reversible: going back to ``0038`` drops the new indexes and constraints,
restores the old ones and turns ``station_id`` back into the foreign key in
the model state. Nothing is lost on the way: ``station_id`` has been written
from the registry on every save since this migration, so it is still the
right id for every row.

No station code appears in this file.
"""

from django.db import migrations, models

MODELS = (
    "stationdetails",
    "institutioncontract",
    "institutionalertrule",
    "institutionalert",
    "pushbroadcast",
    "actionlog",
)

CODE_HELP = "The station's stable code (respira_control.station_id_registry)."
ID_HELP = (
    "Registry id of station_code, for the API's numeric ids. "
    "Derived from the code on save."
)


def _station_id(model_name):
    options = {"editable": False, "help_text": ID_HELP}
    if model_name == "stationdetails":
        # Was a OneToOneField: its unique constraint stays.
        options["unique"] = True
    else:
        # A foreign key's own index stays, under the same name Django gives
        # an indexed integer column.
        options["db_index"] = True
    if model_name == "pushbroadcast":
        options.update(blank=True, null=True)
    return models.BigIntegerField(**options)


def _station_code(model_name):
    options = {
        "max_length": 255,
        "db_index": True,
        "editable": False,
        "help_text": CODE_HELP,
    }
    if model_name == "stationdetails":
        options["unique"] = True
    if model_name == "pushbroadcast":
        options.update(blank=True, default="")
    return models.CharField(**options)


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0038_station_code_cutover_gate"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="institutioncontract",
            name="unique_institution_station_contract",
        ),
        migrations.RemoveConstraint(
            model_name="institutionalertrule",
            name="uniq_alert_rule_per_threshold",
        ),
        *[
            migrations.SeparateDatabaseAndState(
                state_operations=[
                    migrations.RemoveField(model_name=model_name, name="station"),
                    migrations.AddField(
                        model_name=model_name,
                        name="station_id",
                        field=_station_id(model_name),
                        preserve_default=False,
                    ),
                ],
                database_operations=[],
            )
            for model_name in MODELS
        ],
        *[
            migrations.AlterField(
                model_name=model_name,
                name="station_code",
                field=_station_code(model_name),
            )
            for model_name in MODELS
        ],
        migrations.AddConstraint(
            model_name="institutioncontract",
            constraint=models.UniqueConstraint(
                fields=("institution", "station_code"),
                condition=~models.Q(station_code=""),
                name="unique_institution_station_code_contract",
                violation_error_message=(
                    "This institution already has a contract for this sensor."
                ),
            ),
        ),
        migrations.AddConstraint(
            model_name="institutionalertrule",
            constraint=models.UniqueConstraint(
                fields=("institution", "station_code", "threshold"),
                condition=~models.Q(station_code=""),
                name="uniq_alert_rule_per_code_threshold",
                violation_error_message=(
                    "This institution already has an alert at this threshold "
                    "for this sensor."
                ),
            ),
        ),
    ]
