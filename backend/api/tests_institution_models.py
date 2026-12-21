"""Tests for the Sensor Leasing models (Institution, InstitutionContract).

Like StationDetails/StationOverride (see tests_station_models.py), these
models are admin-owned rather than written by the dbt pipeline, so what
matters here is that the schema persists every documented field and that the
uniqueness rules hold at the database level.
"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase

from .models import (
    Institution,
    InstitutionContract,
    InstitutionType,
    InstitutionUser,
    Regions,
    Stations,
    get_institution_for_user,
)

User = get_user_model()


class InstitutionModelTests(TestCase):
    def test_every_documented_field_persists(self):
        institution = Institution.objects.create(
            legal_name="Colegio San Jose S.A.",
            display_name="Colegio San Jose",
            institution_type=InstitutionType.objects.get(code="colegio"),
            contact_name="Maria Gonzalez",
            contact_email="maria@colegiosanjose.edu.py",
            contact_phone="+595 981 000000",
            address="Av. Mariscal Lopez 1234",
            city="Asuncion",
            notes="Renueva contrato cada marzo.",
        )

        institution.refresh_from_db()
        self.assertEqual(institution.legal_name, "Colegio San Jose S.A.")
        self.assertEqual(institution.display_name, "Colegio San Jose")
        self.assertEqual(institution.institution_type.code, "colegio")
        self.assertEqual(institution.contact_name, "Maria Gonzalez")
        self.assertEqual(institution.contact_email, "maria@colegiosanjose.edu.py")
        self.assertEqual(institution.contact_phone, "+595 981 000000")
        self.assertEqual(institution.address, "Av. Mariscal Lopez 1234")
        self.assertEqual(institution.city, "Asuncion")
        self.assertEqual(institution.notes, "Renueva contrato cada marzo.")

    def test_only_legal_name_is_required(self):
        institution = Institution.objects.create(legal_name="Hospital Bautista")

        self.assertEqual(institution.display_name, "")
        self.assertEqual(institution.contact_email, "")

    def test_str_prefers_display_name(self):
        with_display = Institution.objects.create(
            legal_name="Colegio San Jose S.A.", display_name="Colegio San Jose"
        )
        without_display = Institution.objects.create(legal_name="Hospital Bautista")

        self.assertEqual(str(with_display), "Colegio San Jose")
        self.assertEqual(str(without_display), "Hospital Bautista")


class InstitutionContractModelTests(TestCase):
    def setUp(self):
        self.region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")
        self.station = Stations.seed_for_tests(
            name="Respira: Villa Morra",
            region=self.region,
            latitude=-25.29,
            longitude=-57.57,
        )
        self.other_station = Stations.seed_for_tests(
            name="Respira: Recoleta",
            region=self.region,
            latitude=-25.28,
            longitude=-57.58,
        )
        self.institution = Institution.objects.create(legal_name="Hospital Bautista")
        self.other_institution = Institution.objects.create(
            legal_name="Colegio San Jose S.A."
        )

    def test_every_documented_field_persists(self):
        contract = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            monthly_fee=Decimal("450.00"),
            signed_contract_url="https://drive.example.com/contracts/hb-2026.pdf",
        )

        contract.refresh_from_db()
        self.assertEqual(contract.institution, self.institution)
        self.assertEqual(contract.station, self.station)
        self.assertEqual(contract.contract_status, "active")
        self.assertEqual(contract.start_date, date(2026, 1, 1))
        self.assertEqual(contract.end_date, date(2026, 12, 31))
        self.assertEqual(contract.monthly_fee, Decimal("450.00"))
        self.assertEqual(
            contract.signed_contract_url,
            "https://drive.example.com/contracts/hb-2026.pdf",
        )
        self.assertIsNotNone(contract.created_at)
        self.assertIsNotNone(contract.updated_at)

    def test_defaults_to_draft_status(self):
        contract = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            start_date=date(2026, 1, 1),
        )

        self.assertEqual(contract.contract_status, "draft")
        self.assertIsNone(contract.end_date)
        self.assertIsNone(contract.monthly_fee)
        self.assertEqual(contract.signed_contract_url, "")

    def test_updated_at_changes_on_save(self):
        contract = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            start_date=date(2026, 1, 1),
        )
        first_updated_at = contract.updated_at

        contract.contract_status = InstitutionContract.ContractStatus.ACTIVE
        contract.save()

        self.assertGreater(contract.updated_at, first_updated_at)

    def test_an_institution_can_lease_several_sensors(self):
        """One contract per sensor, so an institution may hold several.

        The inverse of what this asserted while an institution was limited to
        one sensor: the unique index on `institution_id` is gone, and each
        contract carries its own term.
        """
        first = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            start_date=date(2026, 1, 1),
        )
        second = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.other_station,
            start_date=date(2026, 6, 1),
        )

        self.assertEqual(self.institution.contracts.count(), 2)
        self.assertCountEqual(
            [first.station_id, second.station_id],
            [self.station.id, self.other_station.id],
        )

    def test_two_institutions_can_share_one_sensor(self):
        """A sensor may be leased by several institutions, each on its terms.

        The inverse of what this asserted while a station was limited to one
        contract: a device installed at a school but paid for with the
        municipality is under contract to both, and each contract carries its
        own start date and fee.
        """
        first = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            start_date=date(2026, 1, 1),
            monthly_fee=Decimal("150.00"),
        )
        second = InstitutionContract.objects.create(
            institution=self.other_institution,
            station=self.station,
            start_date=date(2026, 6, 1),
            monthly_fee=Decimal("90.00"),
        )

        self.assertEqual(
            InstitutionContract.objects.filter(station=self.station).count(), 2
        )
        self.assertCountEqual(
            [first.institution_id, second.institution_id],
            [self.institution.id, self.other_institution.id],
        )

    def test_one_institution_cannot_hold_the_same_sensor_twice(self):
        # Sharing across institutions is the point; a duplicate *within* one
        # institution would double the sensor in its selector and in every
        # notification fan-out.
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            start_date=date(2026, 1, 1),
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                InstitutionContract.objects.create(
                    institution=self.institution,
                    station=self.station,
                    start_date=date(2026, 6, 1),
                )

    def test_contract_has_no_relation_to_the_dbt_table(self):
        # Since the cutover the station is its code: no relation to gold for
        # a join to follow, or to lose when gold stops listing the station.
        self.assertFalse(InstitutionContract._meta.get_field("station_id").is_relation)

    def test_a_contract_survives_its_station_leaving_gold(self):
        contract = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            start_date=date(2026, 1, 1),
        )
        code, station_id = self.station.station_code, self.station.id
        self.station.delete_for_tests()

        contract = InstitutionContract.objects.get(pk=contract.pk)
        self.assertEqual(
            (contract.station_code, contract.station_id), (code, station_id)
        )
        # Named after its code once no source knows the station any more.
        self.assertEqual(contract.station.name, code)
        self.assertEqual(
            InstitutionContract.objects.filter(station_code=code).count(), 1
        )

    def test_str_describes_the_contract(self):
        contract = InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            start_date=date(2026, 1, 1),
        )

        self.assertEqual(str(contract), "Hospital Bautista — Respira: Villa Morra")


class InstitutionUserModelTests(TestCase):
    """Tests for the User <-> Institution link and its resolver helper."""

    def setUp(self):
        self.institution = Institution.objects.create(legal_name="Hospital Bautista")
        self.other_institution = Institution.objects.create(
            legal_name="Colegio San Jose S.A."
        )
        self.user = User.objects.create_user(
            username="contact@hospitalbautista.org.py",
            email="contact@hospitalbautista.org.py",
            password="S3ed!Pass99",
        )

    def test_links_a_user_to_an_institution(self):
        link = InstitutionUser.objects.create(
            user=self.user, institution=self.institution
        )

        link.refresh_from_db()
        self.assertEqual(link.user, self.user)
        self.assertEqual(link.institution, self.institution)

    def test_an_institution_can_have_several_users(self):
        second_user = User.objects.create_user(
            username="other@hospitalbautista.org.py",
            email="other@hospitalbautista.org.py",
            password="S3ed!Pass99",
        )
        InstitutionUser.objects.create(user=self.user, institution=self.institution)
        InstitutionUser.objects.create(user=second_user, institution=self.institution)

        self.assertEqual(
            InstitutionUser.objects.filter(institution=self.institution).count(), 2
        )

    def test_a_user_cannot_be_linked_to_two_institutions(self):
        InstitutionUser.objects.create(user=self.user, institution=self.institution)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                InstitutionUser.objects.create(
                    user=self.user, institution=self.other_institution
                )

    def test_str_describes_the_link(self):
        link = InstitutionUser.objects.create(
            user=self.user, institution=self.institution
        )

        self.assertEqual(str(link), f"{self.user} → {self.institution}")

    def test_resolver_returns_the_linked_institution(self):
        InstitutionUser.objects.create(user=self.user, institution=self.institution)

        self.assertEqual(get_institution_for_user(self.user), self.institution)

    def test_resolver_returns_none_for_a_user_without_a_link(self):
        self.assertIsNone(get_institution_for_user(self.user))

    def test_resolver_returns_none_for_an_anonymous_user(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertIsNone(get_institution_for_user(AnonymousUser()))

    def test_resolver_returns_none_for_none(self):
        self.assertIsNone(get_institution_for_user(None))
