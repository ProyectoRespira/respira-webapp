"""Tests for the mobile app's token login (api.mobile_auth, /api/auth/token/).

What is locked in, beyond "a token comes back":

* the login is the web login with a different credential at the end — same
  error for every way the credentials can be wrong (no account oracle), same
  institution requirement, same django-axes lockout, shared with the web;
* a token opens the institutional reads the app needs and nothing else, and a
  bad one answers 401 (the app's cue to sign out) while the web panel keeps
  the 403 and the CSRF contract it already relies on;
* a token stops working when it should: logout, expiry, deactivation,
  password change, removal from the institution.
"""

from datetime import date, timedelta
from decimal import Decimal

from axes.models import AccessAttempt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from private_data.testing import PrivateDataTestCase

from .models import (
    ActionLog,
    Institution,
    InstitutionContract,
    InstitutionRole,
    InstitutionUser,
    Regions,
    Stations,
)
from .serializers import LoginLockedOut

User = get_user_model()

EMAIL = "dashboard@hospitalbautista.org.py"
PASSWORD = "S3ed!Pass99"


class MobileTokenTestCase(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.token_url = reverse("auth-token")

        region = Regions.seed_for_tests(name="Gran Asuncion", region_code="GA")
        self.station = Stations.seed_for_tests(
            name="Respira: Villa Morra",
            region=region,
            latitude=-25.29,
            longitude=-57.57,
            is_station_on=True,
        )
        self.institution = Institution.objects.create(legal_name="Hospital Bautista")
        InstitutionContract.objects.create(
            institution=self.institution,
            station=self.station,
            contract_status=InstitutionContract.ContractStatus.ACTIVE,
            start_date=date(2026, 1, 1),
            monthly_fee=Decimal("450.00"),
        )
        self.user = User.objects.create_user(
            username=EMAIL, email=EMAIL, password=PASSWORD
        )
        self.link = InstitutionUser.objects.create(
            user=self.user, institution=self.institution
        )

    def login(self, email=EMAIL, password=PASSWORD, client=None, **extra):
        return (client or self.client).post(
            self.token_url,
            {"email": email, "password": password},
            format="json",
            **extra,
        )

    def token_for(self):
        response = self.login()
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["token"]

    def get_with_token(self, url, token, **extra):
        return APIClient().get(url, HTTP_AUTHORIZATION=f"Token {token}", **extra)


class MobileTokenLoginTests(MobileTokenTestCase):
    def test_valid_credentials_return_a_token_and_the_institution(self):
        response = self.login()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["token"], Token.objects.get(user=self.user).key)
        self.assertEqual(body["institution"]["id"], self.institution.id)
        # Read from the caller, like /me/: the app learns who it is signed in
        # as without a second request.
        self.assertEqual(body["institution"]["role"], InstitutionRole.ADMIN)
        self.assertEqual(body["institution"]["user"]["email"], EMAIL)

    def test_expires_at_is_the_configured_lifetime_after_issue(self):
        response = self.login()

        token = Token.objects.get(user=self.user)
        expected = token.created + timedelta(days=settings.MOBILE_TOKEN_TTL_DAYS)
        self.assertEqual(
            response.json()["expires_at"],
            expected.isoformat().replace("+00:00", "Z"),
        )

    def test_login_does_not_open_a_session(self):
        self.login()

        # axes may leave an anonymous session behind (it hashes one into its
        # access log), but nothing the client holds signs it in without the
        # token.
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self.client.get(reverse("institution-me")).status_code, 403)

    def test_login_records_last_login_like_the_web_login(self):
        self.login()
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.last_login)

    def test_logging_in_again_returns_the_same_token(self):
        # One token per account, shared by its devices: a second phone must not
        # sign the first one out.
        first = self.token_for()
        second = self.token_for()
        self.assertEqual(first, second)
        self.assertEqual(Token.objects.filter(user=self.user).count(), 1)

    def test_logging_in_after_expiry_issues_a_new_token(self):
        old = self.token_for()
        Token.objects.filter(key=old).update(
            created=timezone.now()
            - timedelta(days=settings.MOBILE_TOKEN_TTL_DAYS, minutes=1)
        )

        new = self.token_for()

        self.assertNotEqual(old, new)
        self.assertFalse(Token.objects.filter(key=old).exists())

    def test_an_installation_id_in_the_body_is_accepted_and_ignored(self):
        # respira-mobile#50 sends one. Nothing is linked to it (follows of the
        # institution's sensor are a separate, institutional endpoint).
        response = self.client.post(
            self.token_url,
            {
                "email": EMAIL,
                "password": PASSWORD,
                "installation_id": "8f14e45f-ceea-467e-bd97-1a2b3c4d5e6f",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_a_stale_token_header_does_not_block_logging_in(self):
        response = self.login(HTTP_AUTHORIZATION="Token not-a-real-token")
        self.assertEqual(response.status_code, 200)

    def test_login_needs_no_csrf_token_even_with_a_session_cookie(self):
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(self.user)

        response = self.login(client=client)

        self.assertEqual(response.status_code, 200)


class MobileTokenLoginRejectionTests(MobileTokenTestCase):
    """Every way the credentials can be wrong answers exactly the same."""

    def assert_rejected_like_a_wrong_password(self, response):
        reference = self.login(password="wrong-Passw0rd!")
        self.assertEqual(reference.status_code, 400)
        self.assertEqual(response.status_code, reference.status_code)
        self.assertEqual(response.json(), reference.json())
        self.assertFalse(Token.objects.exists())

    def test_wrong_password_is_rejected(self):
        response = self.login(password="wrong-Passw0rd!")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(), {"non_field_errors": ["Invalid email or password."]}
        )
        self.assertFalse(Token.objects.exists())

    def test_unknown_email_is_indistinguishable_from_a_wrong_password(self):
        self.assert_rejected_like_a_wrong_password(
            self.login(email="nobody@example.com")
        )

    def test_invitee_without_a_password_is_indistinguishable(self):
        # What the bulk import creates: a linked user who has not followed the
        # invitation link yet. No password can match an unusable one.
        self.user.set_unusable_password()
        self.user.save()
        self.assert_rejected_like_a_wrong_password(self.login())

    def test_inactive_account_is_indistinguishable(self):
        self.user.is_active = False
        self.user.save()
        self.assert_rejected_like_a_wrong_password(self.login())

    def test_account_without_an_institution_is_forbidden(self):
        User.objects.create_user(
            username="admin@example.com", email="admin@example.com", password=PASSWORD
        )

        response = self.login(email="admin@example.com")

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Token.objects.exists())

    def test_missing_fields_are_a_validation_error(self):
        response = self.client.post(self.token_url, {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()), {"email", "password"})


@override_settings(AXES_ENABLED=True)
class MobileTokenLockoutTests(MobileTokenTestCase):
    """django-axes: the same lockout as the web login, counted together."""

    def fail(self, times, url=None):
        for _ in range(times):
            self.client.post(
                url or self.token_url,
                {"email": EMAIL, "password": "wrong-Passw0rd!"},
                format="json",
            )

    def test_failures_are_recorded_by_axes(self):
        self.fail(1)
        self.assertEqual(
            AccessAttempt.objects.get(username=EMAIL).failures_since_start, 1
        )

    def test_lockout_refuses_even_the_right_password(self):
        self.fail(settings.AXES_FAILURE_LIMIT)

        response = self.login()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["detail"], LoginLockedOut.default_detail)
        self.assertFalse(Token.objects.exists())

    def test_a_locked_out_unknown_email_looks_the_same(self):
        # Axes counts failures per email whether or not it has an account, so
        # the 429 does not tell a registered address from an unknown one.
        for _ in range(settings.AXES_FAILURE_LIMIT):
            self.login(email="nobody@example.com", password="wrong-Passw0rd!")
        self.assertEqual(self.login(email="nobody@example.com").status_code, 429)

    def test_failures_on_the_web_login_lock_the_app_out_too(self):
        self.fail(settings.AXES_FAILURE_LIMIT, url=reverse("institution-login"))
        self.assertEqual(self.login().status_code, 429)

    def test_failures_in_the_app_lock_the_web_login_out_too(self):
        self.fail(settings.AXES_FAILURE_LIMIT)
        response = self.client.post(
            reverse("institution-login"),
            {"email": EMAIL, "password": PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, 429)

    def test_a_successful_login_clears_earlier_failures(self):
        # AXES_RESET_ON_SUCCESS works off `user_logged_in`, which the token
        # login sends like `auth_login` does: without it, failures from weeks
        # apart would add up to a lockout.
        self.fail(settings.AXES_FAILURE_LIMIT - 1)
        self.assertEqual(self.login().status_code, 200)
        self.fail(settings.AXES_FAILURE_LIMIT - 1)
        self.assertEqual(self.login().status_code, 200)


class MobileTokenAccessTests(MobileTokenTestCase, PrivateDataTestCase):
    """Where a token is accepted, and how a bad one is answered.

    With the private connection too: the readings, environment and stations
    endpoints read respira_private (#353, #316).
    """

    INSTITUTIONAL_READS = [
        "institution-me",
        "institution-stations",
        "institution-dashboard",
        "institution-readings",
        "institution-environment",
        "institution-alerts",
        "institution-notifications",
        "institution-list",
        "action-logs-list",
    ]

    def setUp(self):
        super().setUp()
        self.seed_private_station(self.station)

    def test_a_token_opens_the_institutional_reads(self):
        token = self.token_for()
        for name in self.INSTITUTIONAL_READS:
            with self.subTest(name):
                response = self.get_with_token(reverse(name), token)
                self.assertEqual(response.status_code, 200, response.content)

    def test_a_token_opens_the_own_institution_by_id(self):
        token = self.token_for()
        url = reverse("institution-detail", args=[self.institution.id])
        self.assertEqual(self.get_with_token(url, token).status_code, 200)

    def test_the_token_resolves_the_callers_own_institution(self):
        token = self.token_for()
        response = self.get_with_token(reverse("institution-me"), token)
        self.assertEqual(response.json()["id"], self.institution.id)

    def test_an_unknown_token_is_401_with_the_token_challenge(self):
        response = self.get_with_token(reverse("institution-me"), "f" * 40)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Token")

    def test_an_expired_token_is_401_and_deleted(self):
        token = self.token_for()
        Token.objects.filter(key=token).update(
            created=timezone.now()
            - timedelta(days=settings.MOBILE_TOKEN_TTL_DAYS, minutes=1)
        )

        response = self.get_with_token(reverse("institution-me"), token)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "Token has expired.")
        self.assertFalse(Token.objects.filter(key=token).exists())

    def test_a_token_does_not_record_actions(self):
        # The app only reads the history. A token on the write is ignored,
        # which leaves the request anonymous: 403, so the app keeps its token.
        token = self.token_for()

        response = APIClient().post(
            reverse("action-logs-list"),
            {"station": self.station.id, "note": "Desde la app"},
            format="json",
            HTTP_AUTHORIZATION=f"Token {token}",
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(ActionLog.objects.exists())
        self.assertEqual(
            self.get_with_token(reverse("institution-me"), token).status_code, 200
        )

    def test_a_token_does_not_open_the_backoffice_user_api(self):
        self.user.is_staff = True
        self.user.save()
        token = self.token_for()

        response = self.get_with_token(reverse("admin-users-list"), token)

        self.assertEqual(response.status_code, 403)

    def test_a_token_does_not_log_out_the_web_session(self):
        token = self.token_for()
        response = APIClient().post(
            reverse("institution-logout"), HTTP_AUTHORIZATION=f"Token {token}"
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Token.objects.filter(key=token).exists())

    def test_public_endpoints_need_no_token_and_ignore_one(self):
        url = reverse("stations-list")
        self.assertEqual(APIClient().get(url).status_code, 200)
        self.assertEqual(self.get_with_token(url, "f" * 40).status_code, 200)
        self.assertEqual(self.get_with_token(url, self.token_for()).status_code, 200)


class WebSessionUnchangedTests(MobileTokenTestCase):
    """The web panel's contract, with token auth now on the same views."""

    def test_anonymous_requests_still_get_403(self):
        # The panel's client reads "credentials were not provided" on a 403 as
        # signed out; adding the token class must not turn that into a 401.
        for name in ["institution-me", "action-logs-list"]:
            with self.subTest(name):
                response = APIClient().get(reverse(name))
                self.assertEqual(response.status_code, 403)
                self.assertNotIn("WWW-Authenticate", response)

    def test_session_reads_and_csrf_protected_writes_still_work(self):
        client = APIClient(enforce_csrf_checks=True)
        login = client.post(
            reverse("institution-login"),
            {"email": EMAIL, "password": PASSWORD},
            format="json",
        )
        self.assertEqual(login.status_code, 200)

        self.assertEqual(client.get(reverse("institution-me")).status_code, 200)

        payload = {"station": self.station.id, "note": "Desde el panel"}
        without_csrf = client.post(reverse("action-logs-list"), payload, format="json")
        self.assertEqual(without_csrf.status_code, 403)

        with_csrf = client.post(
            reverse("action-logs-list"),
            payload,
            format="json",
            HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
        )
        self.assertEqual(with_csrf.status_code, 201, with_csrf.content)

    def test_web_login_and_logout_issue_and_revoke_no_token(self):
        client = APIClient()
        client.post(
            reverse("institution-login"),
            {"email": EMAIL, "password": PASSWORD},
            format="json",
        )
        token = self.token_for()

        client.post(reverse("institution-logout"))

        self.assertTrue(Token.objects.filter(key=token).exists())


class MobileTokenLogoutTests(MobileTokenTestCase):
    def delete(self, token=None, client=None):
        extra = {"HTTP_AUTHORIZATION": f"Token {token}"} if token else {}
        return (client or APIClient()).delete(self.token_url, **extra)

    def test_logout_revokes_the_token(self):
        token = self.token_for()

        self.assertEqual(self.delete(token).status_code, 204)

        self.assertFalse(Token.objects.filter(key=token).exists())
        response = self.get_with_token(reverse("institution-me"), token)
        self.assertEqual(response.status_code, 401)

    def test_logout_twice_is_401(self):
        token = self.token_for()
        self.delete(token)
        self.assertEqual(self.delete(token).status_code, 401)

    def test_logout_without_a_token_is_401(self):
        response = self.delete()
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Token")

    def test_a_web_session_cannot_use_the_token_logout(self):
        token = self.token_for()
        client = APIClient()
        client.force_login(self.user)

        self.assertEqual(self.delete(client=client).status_code, 401)
        self.assertTrue(Token.objects.filter(key=token).exists())

    def test_logging_in_after_logout_issues_a_new_token(self):
        old = self.token_for()
        self.delete(old)
        self.assertNotEqual(self.token_for(), old)


class MobileTokenRevocationTests(MobileTokenTestCase):
    def assert_revoked(self, token):
        self.assertFalse(Token.objects.filter(key=token).exists())
        response = self.get_with_token(reverse("institution-me"), token)
        self.assertEqual(response.status_code, 401)

    def test_deactivating_the_account_revokes_its_token(self):
        token = self.token_for()
        self.user.is_active = False
        self.user.save()
        self.assert_revoked(token)

    def test_reactivating_the_account_does_not_bring_the_token_back(self):
        token = self.token_for()
        self.user.is_active = False
        self.user.save()
        self.user.is_active = True
        self.user.save()
        self.assert_revoked(token)

    def test_an_inactive_users_token_is_refused_even_if_it_survived(self):
        # A bulk `update()` sends no signal; DRF's own check still applies.
        token = self.token_for()
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        response = self.get_with_token(reverse("institution-me"), token)

        self.assertEqual(response.status_code, 401)

    def test_a_password_change_revokes_the_token(self):
        token = self.token_for()
        self.user.set_password("N3w!Passw0rd99")
        self.user.save()
        self.assert_revoked(token)

    def test_disabling_the_password_revokes_the_token(self):
        token = self.token_for()
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        self.assert_revoked(token)

    def test_a_password_reset_revokes_the_token(self):
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        token = self.token_for()
        self.user.refresh_from_db()
        response = APIClient().post(
            reverse("institution-password-reset-confirm"),
            {
                "uid": urlsafe_base64_encode(force_bytes(self.user.pk)),
                "token": default_token_generator.make_token(self.user),
                "new_password": "N3w!Passw0rd99",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 204, response.content)
        self.assert_revoked(token)

    def test_removing_the_user_from_the_institution_revokes_the_token(self):
        token = self.token_for()
        self.link.delete()
        self.assert_revoked(token)

    def test_deleting_the_institution_revokes_its_users_tokens(self):
        token = self.token_for()
        InstitutionContract.objects.filter(institution=self.institution).delete()
        self.institution.delete()
        self.assert_revoked(token)

    def test_saving_unrelated_fields_keeps_the_token(self):
        token = self.token_for()
        self.user.first_name = "Ana"
        self.user.save()
        self.assertTrue(Token.objects.filter(key=token).exists())

    def test_changing_the_role_keeps_the_token(self):
        token = self.token_for()
        self.link.role = InstitutionRole.MEMBER
        self.link.save()
        self.assertTrue(Token.objects.filter(key=token).exists())


class MobileTokenAdminTests(MobileTokenTestCase):
    def test_the_backoffice_never_shows_a_token_key(self):
        token = self.token_for()
        superuser = User.objects.create_superuser(
            email="backoffice@example.com", password="pw-Str0ng!42"
        )
        client = APIClient()
        client.force_login(superuser)

        response = client.get(reverse("admin:authtoken_tokenproxy_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, EMAIL)
        self.assertNotContains(response, token)
