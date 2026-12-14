"""Panel sections by institution type, adjustable per institution.

Locks in how the panel's pages are resolved (the type's list, an
institution's own list, or every page without a type), what
``/api/institution/me/`` serves, how the admin forms save the lists, and that
migration 0034 turned every free-text type into a type without losing any.
"""

import importlib

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from .forms import InstitutionForm, InstitutionTypeForm
from .models import (
    Institution,
    InstitutionType,
    InstitutionUser,
    PanelSection,
)

User = get_user_model()
ALL = list(PanelSection.values)


def make_type(code, sections):
    return InstitutionType.objects.create(
        code=code, name=code.title(), sections=sections
    )


class PanelSectionsResolutionTests(TestCase):
    def test_without_a_type_every_page_shows(self):
        institution = Institution.objects.create(legal_name="Sin tipo")

        self.assertEqual(institution.panel_sections(), ALL)

    def test_the_type_sets_the_default(self):
        kind = make_type("hospital", ["alertas", "resumen"])
        institution = Institution.objects.create(
            legal_name="Hospital", institution_type=kind
        )

        # In catalog order, not in the order they were stored.
        self.assertEqual(institution.panel_sections(), ["resumen", "alertas"])

    def test_an_institution_list_replaces_the_type(self):
        kind = make_type("hospital", ["resumen", "alertas"])
        institution = Institution.objects.create(
            legal_name="Hospital", institution_type=kind, sections=["descargas"]
        )

        self.assertEqual(institution.panel_sections(), ["descargas"])

    def test_a_type_change_reaches_institutions_that_follow_it(self):
        kind = make_type("hospital", ["resumen"])
        institution = Institution.objects.create(
            legal_name="Hospital", institution_type=kind
        )
        kind.sections = ["resumen", "bitacora"]
        kind.save()

        institution.refresh_from_db()
        self.assertEqual(institution.panel_sections(), ["resumen", "bitacora"])

    def test_unknown_keys_are_dropped_and_nothing_left_falls_back_to_summary(self):
        institution = Institution.objects.create(
            legal_name="Vieja", sections=["equipo-que-ya-no-existe"]
        )

        self.assertEqual(institution.panel_sections(), ["resumen"])

    def test_clean_rejects_an_empty_or_unknown_list(self):
        with self.assertRaises(ValidationError):
            InstitutionType(code="x", name="X", sections=[]).full_clean()
        with self.assertRaises(ValidationError):
            InstitutionType(code="x", name="X", sections=["nope"]).full_clean()
        with self.assertRaises(ValidationError):
            Institution(legal_name="X", sections=[]).full_clean()
        # ``None`` is "follow the type", not an empty list.
        Institution(legal_name="X", sections=None).full_clean()


class MeServesSectionsTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.institution = Institution.objects.create(legal_name="Colegio")
        user = User.objects.create_user(
            username="admin@colegio.example",
            email="admin@colegio.example",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=user, institution=self.institution)
        self.client.force_authenticate(user)

    def me(self):
        response = self.client.get(reverse("institution-me"))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_type_code_and_its_sections(self):
        self.institution.institution_type = make_type(
            "hospital", ["resumen", "alertas"]
        )
        self.institution.save()

        body = self.me()

        self.assertEqual(body["institution_type"], "hospital")
        self.assertEqual(body["sections"], ["resumen", "alertas"])

    def test_without_a_type_the_code_is_an_empty_string(self):
        body = self.me()

        self.assertEqual(body["institution_type"], "")
        self.assertEqual(body["sections"], ALL)


class InstitutionTypeFormTests(TestCase):
    def test_a_new_type_starts_with_every_section_ticked(self):
        self.assertEqual(InstitutionTypeForm().initial["sections"], ALL)

    def test_saves_the_ticked_sections_in_catalog_order(self):
        form = InstitutionTypeForm(
            data={
                "name": "Hospital",
                "code": "hospital",
                "sections": ["alertas", "resumen"],
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().sections, ["resumen", "alertas"])

    def test_requires_at_least_one_section(self):
        form = InstitutionTypeForm(data={"name": "Hospital", "code": "hospital"})

        self.assertFalse(form.is_valid())
        self.assertIn("sections", form.errors)


class InstitutionFormTests(TestCase):
    def setUp(self):
        self.kind = make_type("hospital", ["resumen", "alertas"])
        self.institution = Institution.objects.create(
            legal_name="Hospital", institution_type=self.kind
        )

    def data(self, **overrides):
        data = {"legal_name": "Hospital", "institution_type": self.kind.pk}
        data.update(overrides)
        return data

    def form(self, **overrides):
        return InstitutionForm(data=self.data(**overrides), instance=self.institution)

    def test_boxes_start_from_what_the_panel_shows_now(self):
        form = InstitutionForm(instance=self.institution)

        self.assertFalse(form.initial["customize_sections"])
        self.assertEqual(form.initial["sections"], ["resumen", "alertas"])

    def test_switch_off_follows_the_type(self):
        form = self.form(sections=["resumen", "alertas"])

        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.save().sections)

    def test_switch_on_saves_a_custom_list(self):
        form = self.form(customize_sections="on", sections=["descargas", "resumen"])

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().sections, ["resumen", "descargas"])

    def test_switch_on_with_nothing_ticked_is_an_error(self):
        form = self.form(customize_sections="on")

        self.assertFalse(form.is_valid())
        self.assertIn("sections", form.errors)

    def test_changed_boxes_without_the_switch_are_reported_not_dropped(self):
        form = self.form(sections=["resumen"])

        self.assertFalse(form.is_valid())
        self.assertIn("customize_sections", form.errors)

    def test_switching_off_returns_to_the_type(self):
        self.institution.sections = ["descargas"]
        self.institution.save()

        form = self.form(sections=["descargas"])

        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.save().sections)


class FreeTextTypeMigrationTests(TestCase):
    """0034's conversion, run against rows written the way 0033 leaves them.

    The migrated test database has already dropped the old column, so the
    function is fed stand-in model classes instead of a historical app
    registry: the same calls it makes, minus the schema.
    """

    migration = importlib.import_module("api.migrations.0034_institution_type_data")

    class FakeInstitution:
        def __init__(self, legacy):
            self.legacy_institution_type = legacy
            self.institution_type = None

        def save(self, update_fields):
            pass

    def run_forwards(self, legacy_values):
        rows = [self.FakeInstitution(value) for value in legacy_values]
        InstitutionType.objects.all().delete()

        class Institutions:
            class objects:
                @staticmethod
                def all():
                    return rows

        class Apps:
            def get_model(self, app_label, name):
                if name == "Institution":
                    return Institutions
                return django_apps.get_model(app_label, name)

        self.migration.forwards(Apps(), None)
        return rows

    def test_every_value_finds_a_type_and_none_is_lost(self):
        rows = self.run_forwards(
            [
                "Educativa",
                "school",
                " Colegio ",
                "industria",
                "Casa Particular",
                "encar",
                "",
                "   ",
            ]
        )

        codes = [
            row.institution_type.code if row.institution_type else None for row in rows
        ]
        self.assertEqual(
            codes,
            [
                "colegio",
                "colegio",
                "colegio",
                "industria",
                "casa-particular",
                "encar",
                None,
                None,
            ],
        )
        self.assertEqual(
            InstitutionType.objects.get(code="casa-particular").name, "Casa Particular"
        )

    def test_repeated_values_share_one_type_with_every_section(self):
        self.run_forwards(["Municipio", "municipio"])

        kinds = InstitutionType.objects.filter(code="municipio")
        self.assertEqual(kinds.count(), 1)
        self.assertEqual(kinds.get().sections, ALL)


class AdminPagesTests(TestCase):
    """The admin screens render and save through the real admin views."""

    def setUp(self):
        superuser = User.objects.create_superuser(
            email="staff@example.com", password="S3ed!Pass99"
        )
        self.client.force_login(superuser)
        self.kind = make_type("hospital", ["resumen", "alertas"])
        self.institution = Institution.objects.create(
            legal_name="Hospital", institution_type=self.kind
        )

    def test_type_pages_render(self):
        for url in (
            reverse("admin:api_institutiontype_changelist"),
            reverse("admin:api_institutiontype_add"),
            reverse("admin:api_institutiontype_change", args=[self.kind.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_institution_page_shows_what_the_panel_shows(self):
        response = self.client.get(
            reverse("admin:api_institution_change", args=[self.institution.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Resumen, Alertas (from its type)")

    def test_saving_a_custom_list_from_the_change_page(self):
        url = reverse("admin:api_institution_change", args=[self.institution.pk])
        page = self.client.get(url)
        form = page.context["adminform"].form
        data = {
            name: value
            for name, value in form.initial.items()
            if value is not None and name not in ("sections", "customize_sections")
        }
        data.update(
            legal_name="Hospital",
            institution_type=self.kind.pk,
            customize_sections="on",
            sections=["descargas"],
        )
        # The inlines' management forms, empty.
        for inline in page.context["inline_admin_formsets"]:
            prefix = inline.formset.prefix
            data.update(
                {
                    f"{prefix}-TOTAL_FORMS": "0",
                    f"{prefix}-INITIAL_FORMS": "0",
                }
            )

        response = self.client.post(url, data)

        self.assertEqual(response.status_code, 302, getattr(response, "context", None))
        self.institution.refresh_from_db()
        self.assertEqual(self.institution.sections, ["descargas"])
