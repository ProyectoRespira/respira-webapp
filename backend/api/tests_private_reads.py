"""Private reads for the institutional panel, authorized by valid contracts (#353).

What is locked in:

* The panel's hourly PM series and environmental readings come from
  respira_private, for public and private stations alike.
* Which station may be read is decided on ``default``, from the caller's
  contracts, before the private connection is touched, and only a *valid*
  contract counts: ``active``, ``start_date <= today``, ``end_date`` empty or
  not passed. Anything else (another institution's sensor, a draft, a
  cancelled or an expired contract, one that has not started or has ended)
  is the same 404.
* "Today" is the date in Paraguay (UTC-3 all year), not in UTC.
* Nothing the client sends picks the station but the ``station`` id, and that
  is only ever matched against the caller's own valid contracts.
"""

from datetime import UTC, date, datetime, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from private_data.testing import PrivateDataTestCase

from .control import StationCatalog, StationIdRegistry
from .models import (
    ActionLog,
    Institution,
    InstitutionContract,
    InstitutionUser,
    Stations,
    contract_today,
    get_institution_contracts,
    get_institution_station_codes,
    resolve_institution_station,
)
from .station_directory import station_ref

User = get_user_model()

# 12:30 in Asunción on 2026-11-18; the current hour starts at 15:00 UTC.
NOW = datetime(2026, 11, 18, 15, 30, tzinfo=UTC)
CURRENT_HOUR = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)
TODAY = date(2026, 11, 18)

PRIVATE_CODE = "respira_private_colegio"
PRIVATE_ID = 9001

Status = InstitutionContract.ContractStatus


def at(moment):
    """Freeze ``timezone.now`` (and so the contracts' "today") at ``moment``."""
    return mock.patch("django.utils.timezone.now", return_value=moment)


class PrivateReadsTestCase(PrivateDataTestCase):
    def setUp(self):
        self.client = APIClient()
        self.readings_url = reverse("institution-readings")
        self.environment_url = reverse("institution-environment")

        clock = at(NOW)
        clock.start()
        self.addCleanup(clock.stop)

        # A public station: in gold, in respira_private.
        self.public = Stations.seed_for_tests(
            id=101, name="Respira: Pública", station_code="respira_public"
        )
        # A private station: gold never lists it; the control schema and
        # respira_private do, with the registry's id.
        StationIdRegistry.seed_for_tests(
            station_code=PRIVATE_CODE, station_id=PRIVATE_ID, first_seen_at=NOW
        )
        StationCatalog.seed_for_tests(
            station_code=PRIVATE_CODE,
            station_id=PRIVATE_ID,
            name="Colegio privado",
            source_codes=["respira_airbyte"],
            is_active=True,
            refreshed_at=NOW,
        )
        self.private = station_ref(PRIVATE_CODE)
        self.seed_private_station(self.public)
        self.seed_private_station(self.private, name="Colegio privado")

        for station, value in ((self.public, 11.0), (self.private, 22.0)):
            self.seed_private_reading(
                station.id, CURRENT_HOUR - timedelta(hours=1), pm2_5=value, pm10=value
            )
            self.seed_environment(
                station.id, CURRENT_HOUR - timedelta(hours=1), co2=value * 100
            )

        self.org, self.user = self.institution(
            "Industria Ejemplo", "a@industria.example"
        )
        self.other_org, self.other_user = self.institution(
            "Colegio Ajeno", "b@ajeno.example"
        )
        for station in (self.public, self.private):
            self.contract(self.org, station)

    def institution(self, name, email):
        institution = Institution.objects.create(legal_name=name)
        user = User.objects.create_user(
            username=email, email=email, password="S3ed!Pass99"
        )
        InstitutionUser.objects.create(user=user, institution=institution)
        return institution, user

    def contract(self, institution, station, **fields):
        values = {
            "contract_status": Status.ACTIVE,
            "start_date": date(2026, 1, 1),
            **fields,
        }
        return InstitutionContract.objects.create(
            institution=institution, station=station, **values
        )

    def read(self, url, user=None, **params):
        self.client.force_authenticate(user or self.user)
        return self.client.get(url, params)

    def assert_reads(self, station, user=None):
        readings = self.read(self.readings_url, user, station=station.id, period="24h")
        environment = self.read(self.environment_url, user, station=station.id)
        self.assertEqual(readings.status_code, 200, readings.content)
        self.assertEqual(environment.status_code, 200, environment.content)
        self.assertEqual(readings.json()["station"], station.id)
        self.assertEqual(environment.json()["station"], station.id)
        return readings.json(), environment.json()

    def assert_404(self, station, user=None, **params):
        for url in (self.readings_url, self.environment_url):
            with self.subTest(url=url, station=station):
                response = self.read(url, user, station=station, **params)
                self.assertEqual(response.status_code, 404, response.content)


class AuthorizedReadsTests(PrivateReadsTestCase):
    def test_an_authorized_institution_reads_its_public_station(self):
        readings, environment = self.assert_reads(self.public)

        self.assertEqual(readings["readings"][-2]["pm25"], 11.0)
        self.assertEqual(environment["latest"]["co2"], 1100.0)

    def test_an_authorized_institution_reads_its_private_station(self):
        readings, environment = self.assert_reads(self.private)

        self.assertEqual(readings["readings"][-2]["pm25"], 22.0)
        self.assertEqual(environment["latest"]["co2"], 2200.0)

    def test_the_private_station_is_one_gold_never_lists(self):
        self.assertFalse(Stations.objects.filter(station_code=PRIVATE_CODE).exists())
        self.assert_reads(self.private)

    def test_another_institution_gets_a_404_for_both(self):
        for station in (self.public, self.private):
            self.assert_404(station.id, user=self.other_user)
        # Nor does it fall back to anything without a station.
        self.assertEqual(self.read(self.readings_url, self.other_user).status_code, 404)

    def test_a_shared_contract_grants_both_institutions(self):
        self.contract(self.other_org, self.private)

        own, _ = self.assert_reads(self.private)
        shared, _ = self.assert_reads(self.private, user=self.other_user)

        self.assertEqual(own, shared)
        # The co-tenant gets the shared sensor, not the rest of the first
        # institution's contracts.
        self.assert_404(self.public.id, user=self.other_user)

    def test_a_station_respira_private_does_not_list_is_a_404(self):
        lonely = Stations.seed_for_tests(
            id=303, name="Sin datos", station_code="respira_none"
        )
        self.contract(self.org, lonely)

        self.assert_404(lonely.id)

    def test_an_id_mismatch_between_registry_and_private_fails_closed(self):
        # respira_private keys the station by another id than the registry:
        # reading by either could show someone else's data.
        drifted = Stations.seed_for_tests(
            id=404, name="Desfasada", station_code="respira_drift"
        )
        self.contract(self.org, drifted)
        self.seed_private_station(drifted, id=405)
        self.seed_private_reading(405, CURRENT_HOUR, pm2_5=1.0)

        for url in (self.readings_url, self.environment_url):
            with self.subTest(url=url):
                with self.assertLogs("private_data.service", "ERROR"):
                    response = self.read(url, station=drifted.id)
                self.assertEqual(response.status_code, 503)


class ContractValidityTests(PrivateReadsTestCase):
    """Only an active, started, not-ended contract opens a station."""

    def test_draft_cancelled_and_expired_contracts_are_a_404(self):
        for status in (Status.DRAFT, Status.CANCELLED, Status.EXPIRED):
            with self.subTest(status=status):
                contract = self.contract(
                    self.other_org, self.private, contract_status=status
                )
                self.assert_404(self.private.id, user=self.other_user)
                contract.delete()

    def test_an_active_contract_past_its_end_date_is_a_404(self):
        self.contract(self.other_org, self.private, end_date=TODAY - timedelta(days=1))

        self.assert_404(self.private.id, user=self.other_user)

    def test_an_active_contract_that_has_not_started_is_a_404(self):
        self.contract(
            self.other_org, self.private, start_date=TODAY + timedelta(days=1)
        )

        self.assert_404(self.private.id, user=self.other_user)

    def test_the_end_date_is_the_last_day_of_access(self):
        self.contract(self.other_org, self.private, end_date=TODAY)

        self.assert_reads(self.private, user=self.other_user)

    def test_the_start_date_is_the_first_day_of_access(self):
        self.contract(self.other_org, self.private, start_date=TODAY)

        self.assert_reads(self.private, user=self.other_user)

    def test_an_invalid_contract_is_not_the_default_station_either(self):
        # No `station` given: the first *valid* contract stands in, never an
        # expired one.
        self.contract(
            self.other_org,
            self.private,
            contract_status=Status.EXPIRED,
        )

        self.assertEqual(self.read(self.readings_url, self.other_user).status_code, 404)

    def test_an_invalid_contract_is_left_out_of_the_sensor_list(self):
        expired = self.contract(
            self.other_org, self.public, end_date=TODAY - timedelta(days=1)
        )
        current = self.contract(self.other_org, self.private)

        self.assertEqual(get_institution_contracts(self.other_org), [current])
        self.assertEqual(get_institution_station_codes(self.other_org), {PRIVATE_CODE})
        # The admin's pickers still see both, to configure ahead of time.
        self.assertCountEqual(
            get_institution_contracts(self.other_org, valid_only=False),
            [expired, current],
        )

    def test_a_contract_ends_at_midnight_in_paraguay_not_in_utc(self):
        self.contract(self.other_org, self.private, end_date=TODAY)

        # 01:00 UTC on the 19th is still 22:00 on the 18th in Asunción.
        with at(datetime(2026, 11, 19, 1, 0, tzinfo=UTC)):
            self.assert_reads(self.private, user=self.other_user)
        # 03:00 UTC on the 19th is midnight there: the contract is over.
        with at(datetime(2026, 11, 19, 3, 0, tzinfo=UTC)):
            self.assert_404(self.private.id, user=self.other_user)

    def test_a_contract_starts_at_midnight_in_paraguay_not_in_utc(self):
        self.contract(
            self.other_org, self.private, start_date=TODAY + timedelta(days=1)
        )

        # 00:30 UTC on the 19th is the 18th in Asunción: not yet.
        with at(datetime(2026, 11, 19, 0, 30, tzinfo=UTC)):
            self.assert_404(self.private.id, user=self.other_user)
        with at(datetime(2026, 11, 19, 3, 0, tzinfo=UTC)):
            self.assert_reads(self.private, user=self.other_user)


class ContractTodayTests(PrivateDataTestCase):
    def test_today_is_utc_minus_three_all_year(self):
        # Paraguay dropped DST in 2024: the day turns over at 03:00 UTC in
        # January and in July alike.
        for month in (1, 7):
            with self.subTest(month=month):
                before = datetime(2026, month, 15, 2, 59, tzinfo=UTC)
                after = datetime(2026, month, 15, 3, 0, tzinfo=UTC)
                self.assertEqual(contract_today(before), date(2026, month, 14))
                self.assertEqual(contract_today(after), date(2026, month, 15))

    def test_today_follows_the_clock(self):
        with at(datetime(2026, 7, 1, 1, 0, tzinfo=UTC)):
            self.assertEqual(contract_today(), date(2026, 6, 30))

    def test_valid_on_and_is_valid_on_agree(self):
        institution = Institution.objects.create(legal_name="Reglas")
        station = Stations.seed_for_tests(id=505, station_code="respira_rules")
        cases = [
            (Status.ACTIVE, date(2026, 1, 1), None, True),
            (Status.ACTIVE, TODAY, TODAY, True),
            (Status.ACTIVE, TODAY + timedelta(days=1), None, False),
            (Status.ACTIVE, date(2026, 1, 1), TODAY - timedelta(days=1), False),
            (Status.DRAFT, date(2026, 1, 1), None, False),
            (Status.CANCELLED, date(2026, 1, 1), None, False),
            (Status.EXPIRED, date(2026, 1, 1), None, False),
        ]
        for status, start, end, expected in cases:
            with self.subTest(status=status, start=start, end=end):
                contract = InstitutionContract.objects.create(
                    institution=institution,
                    station=station,
                    contract_status=status,
                    start_date=start,
                    end_date=end,
                )
                self.assertIs(contract.is_valid_on(TODAY), expected)
                self.assertIs(
                    InstitutionContract.objects.valid_on(TODAY)
                    .filter(pk=contract.pk)
                    .exists(),
                    expected,
                )
                contract.delete()


class SpoofingTests(PrivateReadsTestCase):
    """The client names a station by id, and that id is only a choice among
    the caller's own valid contracts: it never reaches the private read."""

    def test_a_station_code_parameter_is_ignored(self):
        # Asking for the private station by code, as an outsider, opens
        # nothing: there is no such parameter, and without a valid contract
        # there is no default station either.
        for url in (self.readings_url, self.environment_url):
            with self.subTest(url=url):
                response = self.read(url, self.other_user, station_code=PRIVATE_CODE)
                self.assertEqual(response.status_code, 404)

    def test_a_station_code_parameter_does_not_redirect_an_authorized_read(self):
        self.contract(self.other_org, self.public)

        body = self.read(
            self.readings_url, self.other_user, station_code=PRIVATE_CODE
        ).json()

        self.assertEqual(body["station"], self.public.id)

    def test_malformed_station_values_are_a_404(self):
        for station in (PRIVATE_CODE, "9001.0", " 9001", "-1", "0x2329", ""):
            with self.subTest(station=station):
                response = self.read(
                    self.readings_url, self.other_user, station=station
                )
                self.assertEqual(response.status_code, 404)

    def test_another_institutions_private_id_is_a_404(self):
        self.contract(self.other_org, self.public)

        self.assert_404(PRIVATE_ID, user=self.other_user)

    def test_an_action_log_cannot_cite_a_station_without_a_valid_contract(self):
        url = reverse("action-logs-list")
        self.client.force_authenticate(self.other_user)
        self.contract(self.other_org, self.private, contract_status=Status.EXPIRED)

        for payload in (
            {"station": PRIVATE_ID, "note": "Ajena."},
            {"station": self.public.id, "note": "Ajena."},
            {"station": self.public.id, "station_code": PRIVATE_CODE, "note": "x"},
        ):
            with self.subTest(payload=payload):
                response = self.client.post(url, payload, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("station", response.json())
        self.assertFalse(ActionLog.objects.filter(institution=self.other_org).exists())

    def test_an_action_log_sent_with_a_station_code_keeps_the_resolved_one(self):
        url = reverse("action-logs-list")
        self.client.force_authenticate(self.user)

        response = self.client.post(
            url,
            {"station": self.public.id, "station_code": PRIVATE_CODE, "note": "x"},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        log = ActionLog.objects.get(pk=response.json()["id"])
        self.assertEqual(log.station_code, self.public.station_code)

    def test_resolution_ignores_ids_outside_the_valid_contracts(self):
        self.contract(self.other_org, self.private, contract_status=Status.CANCELLED)

        self.assertIsNone(resolve_institution_station(self.other_org, PRIVATE_ID))
        self.assertIsNone(resolve_institution_station(self.other_org, None))
        self.assertEqual(
            resolve_institution_station(self.org, PRIVATE_ID).station_code,
            PRIVATE_CODE,
        )
