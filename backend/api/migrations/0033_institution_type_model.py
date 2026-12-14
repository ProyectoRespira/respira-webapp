"""Turn ``Institution.institution_type`` into an admin-editable type.

Until now it was free text the panel matched against "colegio" / "industria".
It becomes a foreign key to :class:`~api.models.InstitutionType`, which also
carries the panel sections an institution of that type sees by default, and
``Institution.sections`` lets one institution replace them with its own.

Three migrations rather than one, because PostgreSQL refuses to ALTER a table
in the same transaction that has just updated rows holding a deferred foreign
key ("pending trigger events"):

* 0033 (this one) adds the new table and columns and keeps the old text in
  ``legacy_institution_type``;
* 0034 converts that text into types;
* 0035 drops the old column.

All of it is Django-owned and lands in ``django_admin``, like 0032.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0032_mades_pm_limits"),
    ]

    operations = [
        migrations.CreateModel(
            name="InstitutionType",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "code",
                    models.SlugField(
                        help_text=(
                            'Lowercase identifier. "colegio" and "industria" get '
                            "their own texts in the panel; any other code gets "
                            "the industria texts."
                        ),
                        unique=True,
                    ),
                ),
                ("name", models.CharField(max_length=100)),
                (
                    "sections",
                    models.JSONField(
                        default=list,
                        help_text=(
                            "Panel pages shown by default to institutions of this type."
                        ),
                    ),
                ),
            ],
            options={
                "db_table": "institution_type",
                "ordering": ("name",),
            },
        ),
        migrations.RenameField(
            model_name="institution",
            old_name="institution_type",
            new_name="legacy_institution_type",
        ),
        migrations.AddField(
            model_name="institution",
            name="institution_type",
            field=models.ForeignKey(
                blank=True,
                help_text="Sets the panel's default sections and its wording.",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="institutions",
                to="api.institutiontype",
            ),
        ),
        migrations.AddField(
            model_name="institution",
            name="sections",
            field=models.JSONField(
                blank=True,
                help_text=(
                    "Panel pages for this institution only, instead of its type's."
                ),
                null=True,
            ),
        ),
    ]
