"""The panel's Team API: list and invite an institution's people (#337)."""

from __future__ import annotations

import re
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework.throttling import ScopedRateThrottle

from .models import Institution, InstitutionRole, InstitutionUser

User = get_user_model()

PASSWORD = "S3ed!Pass99"

LINK_RE = re.compile(r"https?://\S+/institucion/restablecer-clave\?\S+")


class TeamTestCase(APITestCase):
    def setUp(self):
        # The invite throttle counts in the cache; one test's requests must
        # not spend the next one's budget.
        cache.clear()
        self.client = APIClient()
        self.url = reverse("institution-team")
        self.institution = Institution.objects.create(legal_name="Colegio Ejemplo")
        self.other_institution = Institution.objects.create(
            legal_name="Industria Vecina S.A."
        )

        self.admin = self._link("admin@colegio.example", role=InstitutionRole.ADMIN)
        self.member = self._link("member@colegio.example", role=InstitutionRole.MEMBER)
        self.outsider = self._link(
            "admin@vecina.example",
            role=InstitutionRole.ADMIN,
            institution=self.other_institution,
        )

    def _link(self, email, *, role, institution=None, password=PASSWORD, **extra):
        user = User.objects.create_user(email=email, password=password, **extra)
        InstitutionUser.objects.create(
            user=user, institution=institution or self.institution, role=role
        )
        return user

    def invite(self, as_user=None, **payload):
        self.client.force_authenticate(as_user or self.admin)
        return self.client.post(self.url, payload, format="json")


class TeamRouteTests(TeamTestCase):
    def test_route_is_the_documented_one(self):
        self.assertEqual(self.url, "/api/institution/team/")

    def test_route_is_in_the_openapi_schema(self):
        self.client.force_authenticate(self.admin)
        schema = self.client.get(reverse("schema"), {"format": "json"})

        self.assertEqual(schema.status_code, status.HTTP_200_OK)
        operations = schema.json()["paths"]["/api/institution/team/"]
        self.assertEqual(set(operations), {"get", "post"})
        self.assertIn("409", operations["post"]["responses"])


class TeamListTests(TeamTestCase):
    def test_admin_sees_their_institution_only(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [person["email"] for person in response.json()],
            ["admin@colegio.example", "member@colegio.example"],
        )

    def test_member_may_read_the_list(self):
        self.client.force_authenticate(self.member)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 2)

    def test_another_institution_sees_its_own_people(self):
        self.client.force_authenticate(self.outsider)
        response = self.client.get(self.url)

        self.assertEqual(
            [person["email"] for person in response.json()], ["admin@vecina.example"]
        )

    def test_anonymous_is_refused(self):
        response = self.client.get(self.url)

        self.assertIn(response.status_code, (401, 403))

    def test_user_without_institution_is_refused(self):
        self.client.force_authenticate(
            User.objects.create_user(email="staff@respira.example", password=PASSWORD)
        )

        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_person_shape(self):
        self.member.first_name = "Marta"
        self.member.last_name = "Benítez"
        self.member.save()
        self.client.force_authenticate(self.admin)

        person = self.client.get(self.url).json()[1]

        self.assertEqual(
            set(person),
            {
                "id",
                "email",
                "first_name",
                "last_name",
                "full_name",
                "role",
                "status",
                "date_joined",
            },
        )
        self.assertEqual(person["id"], str(self.member.pk))
        self.assertEqual(person["full_name"], "Marta Benítez")
        self.assertEqual(person["role"], "member")
        self.assertEqual(person["status"], "active")

    def test_full_name_is_empty_without_a_name(self):
        self.client.force_authenticate(self.admin)

        self.assertEqual(self.client.get(self.url).json()[0]["full_name"], "")

    def test_status_is_invited_until_a_password_is_chosen(self):
        self._link("nueva@colegio.example", role=InstitutionRole.MEMBER, password=None)
        self.client.force_authenticate(self.admin)

        statuses = {p["email"]: p["status"] for p in self.client.get(self.url).json()}

        self.assertEqual(statuses["nueva@colegio.example"], "invited")
        self.assertEqual(statuses["admin@colegio.example"], "active")

    def test_deactivated_accounts_are_left_out(self):
        self._link("baja@colegio.example", role=InstitutionRole.MEMBER, is_active=False)
        self.client.force_authenticate(self.admin)

        emails = [p["email"] for p in self.client.get(self.url).json()]

        self.assertNotIn("baja@colegio.example", emails)

    def test_listing_is_not_throttled(self):
        self.client.force_authenticate(self.admin)
        with mock.patch.dict(
            ScopedRateThrottle.THROTTLE_RATES, {"institution_team_invite": "1/hour"}
        ):
            responses = [self.client.get(self.url) for _ in range(3)]

        self.assertEqual([r.status_code for r in responses], [200, 200, 200])


class TeamInvitePermissionTests(TeamTestCase):
    def test_member_cannot_invite(self):
        response = self.invite(self.member, email="nuevo@colegio.example")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(User.objects.filter(email="nuevo@colegio.example").exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_anonymous_cannot_invite(self):
        response = self.client.post(
            self.url, {"email": "nuevo@colegio.example"}, format="json"
        )

        self.assertIn(response.status_code, (401, 403))
        self.assertFalse(User.objects.filter(email="nuevo@colegio.example").exists())

    def test_user_without_institution_cannot_invite(self):
        stranger = User.objects.create_user(
            email="staff@respira.example", password=PASSWORD
        )

        response = self.invite(stranger, email="nuevo@colegio.example")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_invites_into_their_own_institution_only(self):
        # There is no institution in the payload to forge: it comes from the
        # session. An admin of another institution invites into theirs.
        response = self.invite(
            self.outsider,
            email="nuevo@vecina.example",
            institution=self.institution.pk,
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        link = InstitutionUser.objects.get(user__email="nuevo@vecina.example")
        self.assertEqual(link.institution, self.other_institution)


class TeamInviteTests(TeamTestCase):
    def test_creates_a_member_without_a_password(self):
        response = self.invite(email="nuevo@colegio.example")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email="nuevo@colegio.example")
        self.assertFalse(user.has_usable_password())
        self.assertTrue(user.is_active)
        self.assertEqual(user.institution_user.institution, self.institution)
        self.assertEqual(user.institution_user.role, InstitutionRole.MEMBER)

        body = response.json()
        self.assertEqual(body["id"], str(user.pk))
        self.assertEqual(body["role"], "member")
        self.assertEqual(body["status"], "invited")
        self.assertTrue(body["invitation_sent"])

    def test_name_and_role_are_taken(self):
        response = self.invite(
            email="nueva@colegio.example",
            first_name="Ana",
            last_name="Giménez",
            role="admin",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email="nueva@colegio.example")
        self.assertEqual((user.first_name, user.last_name), ("Ana", "Giménez"))
        self.assertEqual(user.institution_user.role, InstitutionRole.ADMIN)
        self.assertEqual(response.json()["full_name"], "Ana Giménez")

    def test_sends_the_invitation_email(self):
        self.invite(email="nuevo@colegio.example")

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["nuevo@colegio.example"])
        self.assertIn("Colegio Ejemplo", message.subject)
        match = LINK_RE.search(message.body)
        assert match is not None
        query = {k: v[0] for k, v in parse_qs(urlsplit(match.group(0)).query).items()}
        self.assertEqual(query["modo"], "crear")
        user = User.objects.get(email="nuevo@colegio.example")
        self.assertTrue(default_token_generator.check_token(user, query["token"]))

    def test_invitee_appears_in_the_list(self):
        self.invite(email="nuevo@colegio.example")

        emails = [p["email"] for p in self.client.get(self.url).json()]

        self.assertIn("nuevo@colegio.example", emails)

    def test_records_who_gave_access(self):
        self.invite(email="nuevo@colegio.example")

        entry = LogEntry.objects.get(object_id=str(self.institution.pk))
        self.assertEqual(entry.user, self.admin)
        self.assertIn("nuevo@colegio.example", entry.change_message)

    def test_a_failed_email_still_creates_the_account(self):
        with mock.patch(
            "api.invitations.EmailMultiAlternatives.send",
            side_effect=OSError("SMTP down"),
        ):
            response = self.invite(email="nuevo@colegio.example")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.json()["invitation_sent"])
        self.assertTrue(User.objects.filter(email="nuevo@colegio.example").exists())

    def test_email_is_required_and_validated(self):
        for payload in ({}, {"email": ""}, {"email": "no-es-un-correo"}):
            with self.subTest(payload=payload):
                response = self.invite(**payload)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("email", response.json())
        self.assertEqual(len(mail.outbox), 0)

    def test_unknown_role_is_refused(self):
        response = self.invite(email="nuevo@colegio.example", role="owner")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("role", response.json())
        self.assertFalse(User.objects.filter(email="nuevo@colegio.example").exists())

    def test_overlong_name_is_refused(self):
        response = self.invite(email="nuevo@colegio.example", first_name="x" * 151)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("first_name", response.json())


class TeamInviteDuplicateTests(TeamTestCase):
    def test_someone_already_in_the_institution_is_a_no_op(self):
        # In another capitalisation, as the import matches it.
        response = self.invite(email="Member@Colegio.Example", role="admin")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(body["id"], str(self.member.pk))
        self.assertFalse(body["invitation_sent"])
        # The role is not changed through an invite.
        self.assertEqual(body["role"], "member")
        self.member.refresh_from_db()
        self.assertEqual(self.member.institution_user.role, InstitutionRole.MEMBER)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(
            User.objects.filter(email__iexact="member@colegio.example").count(), 1
        )

    def test_inviting_twice_creates_one_account(self):
        first = self.invite(email="nuevo@colegio.example")
        second = self.invite(email="nuevo@colegio.example")

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(User.objects.filter(email="nuevo@colegio.example").count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_email_of_another_institution_is_a_generic_conflict(self):
        response = self.invite(email="ADMIN@vecina.example")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        body = response.json()
        self.assertEqual(body["code"], "email_unavailable")
        # The import tells staff which institution holds it; the panel not.
        self.assertNotIn("Vecina", body["detail"])
        self.outsider.refresh_from_db()
        self.assertEqual(
            self.outsider.institution_user.institution, self.other_institution
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_account_without_institution_answers_the_same(self):
        User.objects.create_user(email="staff@respira.example", password=PASSWORD)

        other = self.invite(email="admin@vecina.example").json()
        unlinked = self.invite(email="staff@respira.example")

        self.assertEqual(unlinked.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(unlinked.json(), other)
        self.assertFalse(
            InstitutionUser.objects.filter(user__email="staff@respira.example").exists()
        )

    def test_deactivated_person_of_this_institution_is_not_restored(self):
        gone = self._link(
            "baja@colegio.example", role=InstitutionRole.MEMBER, is_active=False
        )

        response = self.invite(email="baja@colegio.example")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        gone.refresh_from_db()
        self.assertFalse(gone.is_active)
        self.assertEqual(len(mail.outbox), 0)

    def test_a_race_on_the_insert_answers_conflict(self):
        with mock.patch(
            "api.user_import.InstitutionUser.objects.create",
            side_effect=IntegrityError("duplicate key"),
        ):
            response = self.invite(email="nuevo@colegio.example")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(User.objects.filter(email="nuevo@colegio.example").exists())
        self.assertEqual(len(mail.outbox), 0)


class TeamInviteThrottleTests(TeamTestCase):
    def test_invites_are_rate_limited_per_user(self):
        with mock.patch.dict(
            ScopedRateThrottle.THROTTLE_RATES, {"institution_team_invite": "2/hour"}
        ):
            first = self.invite(email="uno@colegio.example")
            second = self.invite(email="dos@colegio.example")
            throttled = self.invite(email="tres@colegio.example")
            # Another admin has a budget of their own.
            other = self.invite(self.outsider, email="uno@vecina.example")

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertFalse(User.objects.filter(email="tres@colegio.example").exists())
        self.assertEqual(other.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(mail.outbox), 3)

    def test_refused_and_duplicate_attempts_count_too(self):
        # Otherwise the throttle would not bound probing addresses.
        with mock.patch.dict(
            ScopedRateThrottle.THROTTLE_RATES, {"institution_team_invite": "2/hour"}
        ):
            self.invite(email="admin@vecina.example")
            self.invite(email="member@colegio.example")
            throttled = self.invite(email="nuevo@colegio.example")

        self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
