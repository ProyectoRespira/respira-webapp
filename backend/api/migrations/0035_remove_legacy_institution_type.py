"""Drop the free-text type column 0034 converted into ``InstitutionType``.

A migration of its own so it runs in a separate transaction from 0034's
updates (see 0033). Reversing restores the column empty, and 0034's reverse
fills it back in.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0034_institution_type_data"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="institution",
            name="legacy_institution_type",
        ),
    ]
