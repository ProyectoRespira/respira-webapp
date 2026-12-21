"""Refuse the ``station_code`` cutover until every reference is verified.

The gate in front of ``0039_station_code_cutover`` (WEB 02), in a migration
of its own so its writes are committed before ``0039`` alters the same
tables (PostgreSQL refuses an ``ALTER TABLE`` in a transaction that still has
pending trigger events on it).

1. Writes the codes the registry resolves without ambiguity: exactly what
   ``manage.py backfill_station_codes --apply`` writes, never a ``stale``
   row. It only catches up rows created since the operator's last
   ``--apply`` (the hourly alerts above all); anything that needs a human is
   left alone.
2. Raises ``CutoverBlocked`` unless every contract, station detail and alert
   rule holds the code the registry gives its ``station_id``. The message
   names models, primary keys and counts, never a code: it ends up in deploy
   logs, and a code can belong to a private station. Raising rolls back step
   1 too, and ``migrate`` stops before ``0039``.

A database with no contracts, details or rules passes without a registry,
which is what lets CI and a fresh dev database migrate. Reversing does
nothing: the codes it wrote are the registry's and stay right.
"""

from django.db import migrations


def fill_and_gate(apps, schema_editor):
    from api import station_codes

    using = schema_editor.connection.alias
    station_codes.apply(station_codes.plan(apps, using), apps, using)
    station_codes.assert_cutover_ready(apps, using=using)


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0037_respira_control"),
    ]

    operations = [
        migrations.RunPython(fill_and_gate, migrations.RunPython.noop),
    ]
