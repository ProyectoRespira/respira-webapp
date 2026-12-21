"""Tests for the Station Administration modules in Django Admin.

Covers the backoffice that replaces the operational Google Spreadsheet and
station_status_seed.csv: the station changelist, the StationDetails pages
the station page links to, and the StationOverride module.
"""

from datetime import date

from django.contrib.admin import helpers
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .admin import DBT_RUN_NOTICE
from .control import StationCatalog, StationIdRegistry
from .models import (
    Institution,
    InstitutionContract,
    PanelSection,
    Regions,
    StationDetails,
    StationOverride,
    Stations,
)

User = get_user_model()


class StationAdminTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="admin@example.com", password="pw-Str0ng!42"
        )
        self.client.force_login(self.superuser)

        self.asuncion = Regions.seed_for_tests(name="Gran Asunción", region_code="GA")
        self.encarnacion = Regions.seed_for_tests(name="Encarnación", region_code="EN")

        self.station = Stations.seed_for_tests(
            name="Respira: Villa Morra",
            region=self.asuncion,
            latitude=-25.29,
            longitude=-57.57,
            is_station_on=True,
        )
        self.other_station = Stations.seed_for_tests(
            name="MADES: Costanera",
            region=self.encarnacion,
            latitude=-27.33,
            longitude=-55.87,
            is_station_on=False,
        )

        self.changelist_url = reverse("admin:api_stations_changelist")
        self.change_url = reverse("admin:api_stations_change", args=[self.station.pk])

    def test_changelist_renders_configured_columns(self):
        response = self.client.get(self.changelist_url)

        self.assertEqual(response.status_code, 200)
        # The action checkbox comes from the activate/deactivate actions; bulk
        # delete is still unavailable, since stations cannot be deleted at all.
        self.assertEqual(
            list(response.context["cl"].list_display),
            [
                "action_checkbox",
                "name",
                "region",
                "is_station_on",
                "is_pattern_station",
            ],
        )
        self.assertContains(response, "Respira: Villa Morra")
        # Regions render by name rather than as "Regions object (1)".
        self.assertContains(response, "Gran Asunción")

    def test_search_by_station_name(self):
        response = self.client.get(self.changelist_url, {"q": "Villa Morra"})

        results = list(response.context["cl"].result_list)
        self.assertEqual(results, [self.station])

    def test_filter_by_region(self):
        response = self.client.get(
            self.changelist_url, {"region__id__exact": self.encarnacion.pk}
        )

        results = list(response.context["cl"].result_list)
        self.assertEqual(results, [self.other_station])

    def test_filter_by_station_status(self):
        response = self.client.get(self.changelist_url, {"is_station_on__exact": "1"})

        results = list(response.context["cl"].result_list)
        self.assertEqual(results, [self.station])

    def test_station_page_links_to_its_details(self):
        # No details yet: the page offers to add them for this station.
        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 200)
        add_url = reverse("admin:api_stationdetails_add")
        self.assertContains(response, f"{add_url}?station={self.station.pk}")

        details = StationDetails.objects.create(
            station=self.station, serial_number="SN-001"
        )
        response = self.client.get(self.change_url)
        self.assertContains(
            response, reverse("admin:api_stationdetails_change", args=[details.pk])
        )

    def test_the_details_page_opens_on_the_linked_station(self):
        response = self.client.get(
            reverse("admin:api_stationdetails_add"), {"station": self.station.pk}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["adminform"].form["station"].value(), str(self.station.pk)
        )
        for field in (
            "serial_number",
            "sensor_type",
            "model",
            "city",
            "specific_location",
            "locality",
            "environment_type",
            "connectivity",
            "power_source",
            "installation_date",
            "responsible",
            "contact_info",
            "notes",
        ):
            self.assertContains(response, f'name="{field}"')

    def test_details_can_be_created_for_a_station(self):
        response = self.client.post(
            reverse("admin:api_stationdetails_add"),
            {
                "station": str(self.station.pk),
                "serial_number": "SN-001",
                "sensor_type": "PMS5003",
                "model": "Respira v2",
                "city": "Asunción",
                "specific_location": "Azara esq. Estados Unidos",
                "locality": "Villa Morra",
                "environment_type": "urban background",
                "connectivity": "wifi",
                "power_source": "grid",
                "installation_date": "2025-03-14",
                "responsible": "Equipo de campo",
                "contact_info": "campo@proyectorespira.net",
                "notes": "Requiere escalera.",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        details = StationDetails.objects.get(station=self.station)
        self.assertEqual(details.station_code, self.station.station_code)
        self.assertEqual(details.station_id, self.station.pk)
        self.assertEqual(details.serial_number, "SN-001")
        self.assertEqual(details.responsible, "Equipo de campo")

    def test_details_can_be_edited(self):
        details = StationDetails.objects.create(
            station=self.station, serial_number="SN-001"
        )

        self.client.post(
            reverse("admin:api_stationdetails_change", args=[details.pk]),
            {"station": str(self.station.pk), "serial_number": "SN-002"},
            follow=True,
        )

        details.refresh_from_db()
        self.assertEqual(details.serial_number, "SN-002")

    def test_a_station_gets_one_details_record(self):
        StationDetails.objects.create(station=self.station, serial_number="SN-001")

        response = self.client.post(
            reverse("admin:api_stationdetails_add"),
            {"station": str(self.station.pk), "serial_number": "SN-002"},
        )

        # A form error on the station, not an IntegrityError.
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["adminform"].form.errors["station"])
        self.assertEqual(StationDetails.objects.count(), 1)

    def test_a_private_station_gold_does_not_list_can_have_details(self):
        # Gold stops listing a private station; the catalog still does, and
        # that is enough to choose it.
        StationIdRegistry.seed_for_tests(
            station_code="respira_private_1",
            station_id=9001,
            first_seen_at=timezone.now(),
        )
        StationCatalog.seed_for_tests(
            station_code="respira_private_1",
            station_id=9001,
            name="Colegio privado",
            source_codes=["respira_airbyte"],
            is_active=True,
            refreshed_at=timezone.now(),
        )

        self.client.post(
            reverse("admin:api_stationdetails_add"),
            {"station": "9001", "city": "Luque"},
            follow=True,
        )

        details = StationDetails.objects.get(station_code="respira_private_1")
        self.assertEqual((details.station_id, details.city), (9001, "Luque"))
        self.assertEqual(details.station.name, "Colegio privado")

    def test_station_fields_cannot_be_modified_through_the_admin(self):
        # `stations` is written by the dbt pipeline: even a superuser posting new
        # values for its fields must not change them.
        self.client.post(
            self.change_url,
            {
                "name": "Tampered name",
                "region": str(self.encarnacion.pk),
                "latitude": "0",
                "longitude": "0",
                "is_station_on": "on",
                "is_pattern_station": "on",
            },
            follow=True,
        )

        self.station.refresh_from_db()
        self.assertEqual(self.station.name, "Respira: Villa Morra")
        self.assertEqual(self.station.region, self.asuncion)
        self.assertEqual(self.station.latitude, -25.29)
        self.assertEqual(self.station.longitude, -57.57)
        self.assertTrue(self.station.is_station_on)
        self.assertFalse(self.station.is_pattern_station)

    def test_stations_cannot_be_added_or_deleted(self):
        self.assertEqual(
            self.client.get(reverse("admin:api_stations_add")).status_code, 403
        )
        self.assertEqual(
            self.client.get(
                reverse("admin:api_stations_delete", args=[self.station.pk])
            ).status_code,
            403,
        )
        self.assertEqual(Stations.objects.count(), 2)


class StationLeasingTests(TestCase):
    """Who leases a sensor: listed on the station page, managed per institution.

    The station page shows every institution leasing the device, each linked
    to its contract. Contracts are added from the Institution page (or the
    contract changelist), where the sensor is chosen by name; a sensor may be
    shared, but one institution cannot list it twice.
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="admin@example.com", password="pw-Str0ng!42"
        )
        self.client.force_login(self.superuser)

        region = Regions.seed_for_tests(name="Gran Asunción", region_code="GA")
        self.station = Stations.seed_for_tests(
            name="Respira: Villa Morra",
            region=region,
            latitude=-25.29,
            longitude=-57.57,
            is_station_on=True,
        )
        self.school = Institution.objects.create(legal_name="Colegio San José")
        self.city_hall = Institution.objects.create(legal_name="Municipalidad")
        self.change_url = reverse("admin:api_stations_change", args=[self.station.pk])

    def _contract_payload(self, institution, **overrides):
        payload = {
            "institution": str(institution.pk),
            "station": str(self.station.pk),
            "contract_status": "active",
            "start_date": "2026-01-01",
            "end_date": "",
            "monthly_fee": "",
            "signed_contract_url": "",
        }
        payload.update(overrides)
        return payload

    def _institution_payload(self, rows):
        payload = {
            "legal_name": self.school.legal_name,
            "display_name": "",
            # Unchanged from what the page shows, so the institution keeps
            # following its (absent) type rather than customising sections.
            "sections": list(PanelSection.values),
            "contracts-TOTAL_FORMS": str(len(rows)),
            "contracts-INITIAL_FORMS": "0",
            "contracts-MIN_NUM_FORMS": "0",
            "contracts-MAX_NUM_FORMS": "1000",
            "users-TOTAL_FORMS": "0",
            "users-INITIAL_FORMS": "0",
            "users-MIN_NUM_FORMS": "0",
            "users-MAX_NUM_FORMS": "1000",
        }
        for i, row in enumerate(rows):
            for key, value in row.items():
                payload[f"contracts-{i}-{key}"] = value
        return payload

    def test_station_page_lists_every_leasing_institution(self):
        first = InstitutionContract.objects.create(
            institution=self.school, station=self.station, start_date=date(2026, 1, 1)
        )
        second = InstitutionContract.objects.create(
            institution=self.city_hall,
            station=self.station,
            start_date=date(2026, 6, 1),
        )

        response = self.client.get(self.change_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Colegio San José")
        self.assertContains(response, "Municipalidad")
        for contract in (first, second):
            self.assertContains(
                response,
                reverse("admin:api_institutioncontract_change", args=[contract.pk]),
            )

    def test_two_institutions_can_lease_the_same_sensor(self):
        for institution in (self.school, self.city_hall):
            response = self.client.post(
                reverse("admin:api_institutioncontract_add"),
                self._contract_payload(institution),
                follow=True,
            )
            self.assertEqual(response.status_code, 200)

        self.assertCountEqual(
            InstitutionContract.objects.filter(station=self.station).values_list(
                "institution__legal_name", flat=True
            ),
            ["Colegio San José", "Municipalidad"],
        )
        self.assertEqual(
            set(InstitutionContract.objects.values_list("station_code", "station_id")),
            {(self.station.station_code, self.station.pk)},
        )
        # The whole point: one device stays one row in the dbt-owned table.
        self.assertEqual(Stations.objects.count(), 1)

    def test_the_same_institution_cannot_lease_a_sensor_twice(self):
        InstitutionContract.objects.create(
            institution=self.school, station=self.station, start_date=date(2026, 1, 1)
        )

        response = self.client.post(
            reverse("admin:api_institutioncontract_add"),
            self._contract_payload(self.school, start_date="2026-06-01"),
        )

        # Refused as a form error on the page, not an IntegrityError traceback.
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["adminform"].form.errors["station"])
        self.assertEqual(InstitutionContract.objects.count(), 1)

    def test_the_institution_page_refuses_one_sensor_twice_in_one_save(self):
        row = {
            "id": "",
            "station": str(self.station.pk),
            "contract_status": "active",
            "start_date": "2026-01-01",
            "end_date": "",
            "monthly_fee": "",
        }

        response = self.client.post(
            reverse("admin:api_institution_change", args=[self.school.pk]),
            self._institution_payload([row, {**row, "start_date": "2026-06-01"}]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(InstitutionContract.objects.count(), 0)

    def test_the_institution_page_attaches_a_sensor_by_name(self):
        response = self.client.post(
            reverse("admin:api_institution_change", args=[self.school.pk]),
            self._institution_payload(
                [
                    {
                        "id": "",
                        "station": str(self.station.pk),
                        "contract_status": "active",
                        "start_date": "2026-01-01",
                        "end_date": "",
                        "monthly_fee": "",
                    }
                ]
            ),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        contract = InstitutionContract.objects.get(institution=self.school)
        self.assertEqual(contract.station_code, self.station.station_code)


class StationStatusOverrideActionTests(TestCase):
    """Activate / Deactivate on the station changelist.

    A station's status is owned by the dbt pipeline, so these actions only
    record the operator's decision as a StationOverride: `stations` is never
    written, and the operator is told a dbt run is needed for it to land.
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="admin@example.com", password="pw-Str0ng!42"
        )
        self.client.force_login(self.superuser)

        # Migration 0006 seeds the three stations that station_status_seed.csv
        # held off. Clear them so each test asserts only on the rows it creates;
        # the seeding itself is covered by tests_station_migrations.
        StationOverride.objects.all().delete()

        self.region = Regions.seed_for_tests(name="Gran Asunción", region_code="GA")
        self.station = Stations.seed_for_tests(
            name="Respira: Villa Morra",
            station_code="airelibre_d87553",
            region=self.region,
            is_station_on=True,
        )
        self.changelist_url = reverse("admin:api_stations_changelist")

    def _post(self, action, confirm=False, note=None, stations=None):
        payload = {
            "action": action,
            helpers.ACTION_CHECKBOX_NAME: [
                str(station.pk) for station in (stations or [self.station])
            ],
        }
        if confirm:
            payload["confirm"] = "yes"
        if note is not None:
            payload["note"] = note
        return self.client.post(self.changelist_url, payload)

    def _messages(self, response):
        return [str(message) for message in get_messages(response.wsgi_request)]

    def test_both_actions_are_offered_on_the_changelist(self):
        response = self.client.get(self.changelist_url)

        self.assertEqual(
            sorted(response.context["action_form"].fields["action"].choices)[1:],
            [
                ("activate_stations", "Activate selected stations"),
                ("deactivate_stations", "Deactivate selected stations"),
            ],
        )

    def test_deactivating_asks_for_confirmation_before_changing_anything(self):
        response = self._post("deactivate_stations")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Respira: Villa Morra")
        self.assertContains(response, "airelibre_d87553")
        self.assertContains(response, DBT_RUN_NOTICE)
        # Nothing is written until the operator confirms.
        self.assertFalse(StationOverride.objects.exists())

    def test_the_confirmation_page_explains_what_each_action_does(self):
        # `is_station_on` is derived by the pipeline from the source status *and*
        # recent readings, so an override can hold a station off but cannot bring
        # a silent one back. The operator has to be told which is about to happen.
        deactivating = self._post("deactivate_stations")
        self.assertContains(deactivating, "will be held inactive")

        activating = self._post("activate_stations")
        self.assertContains(activating, "The forced shutdown is lifted")
        self.assertContains(
            activating, "does not bring back a sensor that stopped reporting"
        )

    def test_deactivating_records_an_override(self):
        response = self._post(
            "deactivate_stations", confirm=True, note="Sensor retired from the site"
        )

        override = StationOverride.objects.get(station_code="airelibre_d87553")
        self.assertEqual(override.field, StationOverride.STATUS_FIELD)
        self.assertEqual(override.value, StationOverride.Status.INACTIVE)
        self.assertEqual(override.note, "Sensor retired from the site")
        # Unprocessed, so the next pipeline run picks it up.
        self.assertFalse(override.processed)
        self.assertRedirects(response, self.changelist_url)

    def test_activating_records_an_override(self):
        self._post("activate_stations", confirm=True, note="Back online after repair")

        override = StationOverride.objects.get(station_code="airelibre_d87553")
        self.assertEqual(override.field, StationOverride.STATUS_FIELD)
        self.assertEqual(override.value, StationOverride.Status.ACTIVE)

    def test_reactivating_updates_the_existing_override(self):
        self._post("deactivate_stations", confirm=True, note="Sensor retired")
        StationOverride.objects.update(processed=True)

        self._post("activate_stations", confirm=True, note="Back online after repair")

        # One row per station and field, rewritten in place — not a second row
        # the pipeline would have to disambiguate.
        override = StationOverride.objects.get(station_code="airelibre_d87553")
        self.assertEqual(StationOverride.objects.count(), 1)
        self.assertEqual(override.value, StationOverride.Status.ACTIVE)
        self.assertEqual(override.note, "Back online after repair")
        self.assertFalse(override.processed)

    def test_the_reason_is_mandatory(self):
        response = self._post("deactivate_stations", confirm=True, note="   ")

        self.assertEqual(response.status_code, 200)
        self.assertFormError(
            response.context["form"], "note", "This field is required."
        )
        self.assertFalse(StationOverride.objects.exists())

    def test_a_successful_operation_reports_the_dbt_run_requirement(self):
        response = self._post(
            "deactivate_stations", confirm=True, note="Sensor retired"
        )

        self.assertIn(DBT_RUN_NOTICE, self._messages(response))

    def test_the_stations_table_is_never_written(self):
        self._post("deactivate_stations", confirm=True, note="Sensor retired")

        self.station.refresh_from_db()
        self.assertTrue(self.station.is_station_on)

    def test_a_station_without_a_code_cannot_be_overridden(self):
        # Only possible before the pipeline has rebuilt `stations` with the
        # station_code column.
        unmapped = Stations.seed_for_tests(
            name="MADES: Costanera", region=self.region, station_code=""
        )

        response = self._post("deactivate_stations", stations=[self.station, unmapped])

        # The whole selection is refused: applying it to part of it would leave
        # the operator with no indication that a station was skipped.
        self.assertRedirects(response, self.changelist_url)
        self.assertFalse(StationOverride.objects.exists())
        self.assertIn(
            "No station code on: MADES: Costanera. The pipeline sets it; wait "
            "for the next dbt run.",
            self._messages(response),
        )

    def test_several_stations_are_overridden_at_once(self):
        other = Stations.seed_for_tests(
            name="MADES: Costanera",
            station_code="mades_open_ic08p0002",
            region=self.region,
        )

        self._post(
            "deactivate_stations",
            confirm=True,
            note="Network maintenance",
            stations=[self.station, other],
        )

        self.assertEqual(
            sorted(StationOverride.objects.values_list("station_code", flat=True)),
            ["airelibre_d87553", "mades_open_ic08p0002"],
        )

    def test_the_actions_require_permission_to_write_overrides(self):
        viewer = User.objects.create_user(
            email="viewer@example.com", password="pw-Str0ng!42", is_staff=True
        )
        viewer.user_permissions.add(
            *Permission.objects.filter(
                codename__in=("view_stations", "view_stationoverride")
            )
        )
        self.client.force_login(viewer)

        # No actions are offered at all, and posting one anyway writes nothing.
        response = self.client.get(self.changelist_url)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["action_form"])

        self._post("deactivate_stations", confirm=True, note="Sensor retired")
        self.assertFalse(StationOverride.objects.exists())


class StationOverrideAdminTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="admin@example.com", password="pw-Str0ng!42"
        )
        self.client.force_login(self.superuser)

        # Migration 0006 seeds the three stations that station_status_seed.csv
        # held off. Clear them so each test asserts only on the rows it creates;
        # the seeding itself is covered by tests_station_migrations.
        StationOverride.objects.all().delete()

        self.override = StationOverride.objects.create(
            station_code="airelibre_d87553",
            field="status",
            value="inactive",
            note="FP-UNA San Lorenzo: inconsistent data",
        )
        self.changelist_url = reverse("admin:api_stationoverride_changelist")

    def test_changelist_renders_configured_columns(self):
        response = self.client.get(self.changelist_url)

        self.assertEqual(response.status_code, 200)
        columns = [field for field in response.context["cl"].list_display]
        self.assertEqual(
            columns,
            [
                "action_checkbox",
                "station_code",
                "field",
                "value",
                "change_date",
                "processed",
            ],
        )
        self.assertContains(response, "airelibre_d87553")

    def test_search_by_station_code(self):
        StationOverride.objects.create(
            station_code="mades_open_ic08p0002", field="status", value="inactive"
        )

        response = self.client.get(self.changelist_url, {"q": "airelibre"})

        self.assertEqual(list(response.context["cl"].result_list), [self.override])

    def test_filter_by_processed(self):
        processed = StationOverride.objects.create(
            station_code="mades_open_ic08p0002",
            field="status",
            value="inactive",
            processed=True,
        )

        response = self.client.get(self.changelist_url, {"processed__exact": "1"})

        self.assertEqual(list(response.context["cl"].result_list), [processed])

    def test_override_can_be_created_from_the_admin(self):
        self.client.post(
            reverse("admin:api_stationoverride_add"),
            {
                "station_code": "mades_open_lvafyatdnok8ew",
                "field": "status",
                "value": "inactive",
                "note": "Shut down by MADES request",
                "change_date_0": "2026-07-29",
                "change_date_1": "12:00:00",
            },
            follow=True,
        )

        created = StationOverride.objects.get(station_code="mades_open_lvafyatdnok8ew")
        self.assertEqual(created.value, "inactive")
        # `processed` is owned by the pipeline, so it starts false and is not
        # part of the form.
        self.assertFalse(created.processed)

    def test_processed_is_read_only(self):
        change_url = reverse(
            "admin:api_stationoverride_change", args=[self.override.pk]
        )

        self.client.post(
            change_url,
            {
                "station_code": self.override.station_code,
                "field": self.override.field,
                "value": self.override.value,
                "note": self.override.note,
                "change_date_0": "2026-07-29",
                "change_date_1": "12:00:00",
                "processed": "on",
            },
            follow=True,
        )

        self.override.refresh_from_db()
        self.assertFalse(self.override.processed)


class RegionsAdminTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="admin@example.com", password="pw-Str0ng!42"
        )
        self.client.force_login(self.superuser)
        Regions.seed_for_tests(name="Gran Asunción", region_code="GA")

    def test_changelist_renders(self):
        response = self.client.get(reverse("admin:api_regions_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Gran Asunción")

    def test_regions_stay_fully_read_only(self):
        # Unlike Stations, Regions has no editable inline, so it keeps the
        # ReadOnlyModelAdmin contract.
        self.assertEqual(
            self.client.get(reverse("admin:api_regions_add")).status_code, 403
        )

    def test_admin_index_lists_every_station_module(self):
        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("admin:api_stations_changelist"))
        self.assertContains(response, reverse("admin:api_regions_changelist"))
        self.assertContains(response, reverse("admin:api_stationoverride_changelist"))
