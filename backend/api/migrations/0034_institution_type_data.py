"""Convert the free-text institution types into :class:`InstitutionType` rows.

Lossless on purpose: the column was free text for months, so it holds more
than the two values the panel recognised.

* The spellings the panel already read as a school (``colegio``,
  ``educativa``, ``escuela``, ``school``, any case) go to *Colegio*, and
  ``industria`` / ``industry`` to *Industria*.
* Any other value becomes a type of its own, named exactly as it was written,
  so nothing is lost and staff can merge or rename them in the admin later.
  Its code is not ``colegio``, so the panel keeps giving it the industria
  wording, as it did before.
* Empty stays empty (no type).

Every type created here gets every panel section: no section is defined per
type yet, and this keeps each panel exactly as it is today.

The values are written here rather than imported from the models so this
migration keeps doing the same thing whatever the models later say.
"""

from django.db import migrations
from django.utils.text import slugify

ALL_SECTIONS = ["resumen", "analisis", "bitacora", "alertas", "descargas"]
SCHOOL_SPELLINGS = {"colegio", "educativa", "escuela", "school"}
INDUSTRY_SPELLINGS = {"industria", "industry"}
# Types whose code the panel recognises; on the way back they are written as
# that code, which is what the old text column needed to match.
KNOWN_CODES = {"colegio", "industria"}


def forwards(apps, schema_editor):
    InstitutionType = apps.get_model("api", "InstitutionType")
    Institution = apps.get_model("api", "Institution")

    by_code = {
        "colegio": InstitutionType.objects.create(
            code="colegio", name="Colegio", sections=ALL_SECTIONS
        ),
        "industria": InstitutionType.objects.create(
            code="industria", name="Industria", sections=ALL_SECTIONS
        ),
    }

    for institution in Institution.objects.all():
        raw = (institution.legacy_institution_type or "").strip()
        if not raw:
            continue
        spelling = raw.lower()
        if spelling in SCHOOL_SPELLINGS:
            code = "colegio"
        elif spelling in INDUSTRY_SPELLINGS:
            code = "industria"
        else:
            code = slugify(raw)[:50] or "otro"
        if code not in by_code:
            by_code[code] = InstitutionType.objects.create(
                code=code, name=raw[:100], sections=ALL_SECTIONS
            )
        institution.institution_type = by_code[code]
        institution.save(update_fields=["institution_type"])


def backwards(apps, schema_editor):
    Institution = apps.get_model("api", "Institution")
    for institution in Institution.objects.select_related("institution_type"):
        kind = institution.institution_type
        if kind is None:
            text = ""
        elif kind.code in KNOWN_CODES:
            text = kind.code
        else:
            text = kind.name
        institution.legacy_institution_type = text
        institution.save(update_fields=["legacy_institution_type"])


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0033_institution_type_model"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
