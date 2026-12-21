import logging
from types import SimpleNamespace
from unittest.mock import patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase
from rest_framework.exceptions import APIException, ValidationError

from .middleware import GlitchTipUserContextMiddleware
from .telemetry import (
    before_send,
    initialize_glitchtip,
    install_log_redaction,
    redact_text,
)

TOKEN_URL = (
    "https://api.airgradient.com/public/api/v1/locations/1/measures/past"
    "?from=20260101T000000Z&token=ag-secret-123"
)


class GlitchTipTelemetryTests(SimpleTestCase):
    def test_blank_dsn_does_not_initialize_sdk(self):
        with patch("backend.telemetry.sentry_sdk.init") as init:
            initialize_glitchtip(dsn="", environment="production", release="v1.0.0")

        init.assert_not_called()

    def test_configured_dsn_uses_privacy_minimized_options(self):
        with patch("backend.telemetry.sentry_sdk.init") as init:
            initialize_glitchtip(
                dsn="https://key@example.invalid/1",
                environment="production",
                release="v1.0.0",
            )

        init.assert_called_once_with(
            dsn="https://key@example.invalid/1",
            environment="production",
            release="v1.0.0",
            send_default_pii=False,
            auto_session_tracking=False,
            traces_sample_rate=0.0,
            include_local_variables=False,
            before_send=before_send,
        )

    def test_before_send_scrubs_sensitive_request_and_event_data(self):
        event = {
            "request": {
                "data": {"password": "secret"},
                "cookies": {"sessionid": "cookie"},
                "query_string": "token=secret",
                "headers": {
                    "Authorization": "Bearer secret",
                    "X-Forwarded-For": "203.0.113.1",
                    "X-Real-IP": "203.0.113.1",
                    "X-Request-Id": "request-id",
                },
                "url": "https://example.invalid/api/?token=secret",
            },
            "extra": {
                "token": "secret",
                "safe": "value",
                "url": "https://example.invalid/callback?code=secret",
            },
            "breadcrumbs": {
                "values": [
                    {
                        "data": {
                            "password": "secret",
                            "safe": "value",
                            "url": "https://example.invalid/api?token=secret",
                        }
                    }
                ]
            },
            "user": {"id": "user-id", "email": "person@example.invalid"},
        }

        scrubbed = before_send(event, {})

        self.assertIsNotNone(scrubbed)
        assert scrubbed is not None
        self.assertNotIn("data", scrubbed["request"])
        self.assertNotIn("cookies", scrubbed["request"])
        self.assertNotIn("query_string", scrubbed["request"])
        self.assertEqual(scrubbed["request"]["url"], "https://example.invalid/api/")
        self.assertEqual(scrubbed["request"]["headers"]["Authorization"], "[Filtered]")
        self.assertEqual(
            scrubbed["request"]["headers"]["X-Forwarded-For"], "[Filtered]"
        )
        self.assertEqual(scrubbed["request"]["headers"]["X-Real-IP"], "[Filtered]")
        self.assertEqual(scrubbed["request"]["headers"]["X-Request-Id"], "request-id")
        self.assertEqual(scrubbed["extra"]["token"], "[Filtered]")
        self.assertEqual(scrubbed["extra"]["url"], "https://example.invalid/callback")
        self.assertEqual(
            scrubbed["breadcrumbs"]["values"][0]["data"]["password"],
            "[Filtered]",
        )
        self.assertEqual(
            scrubbed["breadcrumbs"]["values"][0]["data"]["url"],
            "https://example.invalid/api",
        )
        self.assertEqual(scrubbed["user"], {"id": "user-id"})

    def test_before_send_discards_expected_api_exception(self):
        self.assertIsNone(
            before_send({}, {"exc_info": (None, ValidationError(), None)})
        )

    def test_before_send_keeps_server_api_exception(self):
        exception = APIException()
        exception.status_code = 500

        self.assertIsNotNone(before_send({}, {"exc_info": (None, exception, None)}))

    def test_middleware_sets_only_stable_user_id_and_role(self):
        request = RequestFactory().get("/api/health/")
        request.user = SimpleNamespace(
            is_authenticated=True,
            pk="user-id",
            role_id=1,
            role=SimpleNamespace(slug="admin"),
        )
        middleware = GlitchTipUserContextMiddleware(lambda _: HttpResponse())

        with patch("backend.middleware.sentry_sdk.set_user") as set_user:
            response = middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set_user.call_args_list[0].args,
            ({"id": "user-id", "role": "admin"},),
        )
        self.assertEqual(set_user.call_args_list[-1].args, (None,))


class RedactionTests(SimpleTestCase):
    """Free-text redaction for log records and GlitchTip events (#355)."""

    def test_redacts_emails_credentials_in_urls_and_authorization_values(self):
        text = (
            f"401 Client Error for url: {TOKEN_URL}; "
            "recipient contacto@bautista.test refused; "
            "header Bearer abcdefghijklmnopqrstuvwxyz012345"
        )

        redacted = redact_text(text)

        self.assertNotIn("ag-secret-123", redacted)
        self.assertNotIn("contacto@bautista.test", redacted)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz012345", redacted)
        # What is needed to debug stays.
        self.assertIn("from=20260101T000000Z", redacted)
        self.assertIn("token=[Filtered]", redacted)
        self.assertIn("Bearer [Filtered]", redacted)

    def test_leaves_ordinary_prose_alone(self):
        text = "Token expired for rule 4 (station 12); retrying in 5 minutes"
        self.assertEqual(redact_text(text), text)

    def test_before_send_redacts_exceptions_messages_and_frame_locals(self):
        event = {
            "message": "mail to contacto@bautista.test failed",
            "logentry": {
                "message": "Could not reach %s",
                "params": [TOKEN_URL, 12],
                "formatted": f"Could not reach {TOKEN_URL}",
            },
            "exception": {
                "values": [
                    {
                        "type": "HTTPError",
                        "value": f"401 Client Error for url: {TOKEN_URL}",
                        "stacktrace": {
                            "frames": [
                                {
                                    "function": "environment",
                                    "vars": {"payload": {"co2": 987.65}},
                                }
                            ]
                        },
                    }
                ]
            },
            "breadcrumbs": {"values": [{"message": "invited contacto@bautista.test"}]},
        }

        scrubbed = before_send(event, {})

        assert scrubbed is not None
        flattened = repr(scrubbed)
        for secret in ("ag-secret-123", "contacto@bautista.test", "987.65"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, flattened)
        frame = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
        self.assertEqual(frame, {"function": "environment"})
        self.assertEqual(scrubbed["logentry"]["params"][1], 12)

    def test_log_records_are_redacted_before_any_handler_sees_them(self):
        install_log_redaction()
        logger = logging.getLogger("api.airgradient")

        with self.assertLogs(logger, level="ERROR") as captured:
            try:
                raise ValueError(f"401 Client Error for url: {TOKEN_URL}")
            except ValueError:
                logger.exception("Window failed for contacto@bautista.test")

        output = "\n".join(captured.output)
        self.assertNotIn("ag-secret-123", output)
        self.assertNotIn("contacto@bautista.test", output)
        # The traceback itself is still there, minus the secret.
        self.assertIn("ValueError: 401 Client Error", output)

    def test_records_with_nothing_to_redact_keep_their_template(self):
        install_log_redaction()
        logger = logging.getLogger("api.push")

        with self.assertLogs(logger, level="WARNING") as captured:
            logger.warning("Broadcast %s batch failed", 7)

        record = captured.records[0]
        self.assertEqual(record.msg, "Broadcast %s batch failed")
        self.assertEqual(record.args, (7,))

    def test_installing_twice_wraps_the_factory_once(self):
        install_log_redaction()
        factory = logging.getLogRecordFactory()

        install_log_redaction()

        self.assertIs(logging.getLogRecordFactory(), factory)
