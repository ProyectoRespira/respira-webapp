import logging
import re
from collections.abc import Callable
from typing import Any, cast

import sentry_sdk
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from rest_framework.exceptions import APIException
from sentry_sdk.types import Event


SENSITIVE_KEYS = {
    "authorization",
    "client_ip",
    "cookie",
    "csrfmiddlewaretoken",
    "forwarded",
    "ip_address",
    "password",
    "remote_addr",
    "secret",
    "token",
    "x-real-ip",
}
URL_KEYS = {
    "blocked-uri",
    "document-uri",
    "from",
    "referer",
    "referrer",
    "source-file",
    "to",
    "url",
}


# Free text — log messages, exception values, breadcrumbs — can carry what the
# key-based scrubbing above never sees: an upstream error that quotes the URL
# it called (AirGradient's token travels as a query parameter), an SMTP error
# naming its recipient, a database error quoting a row. These patterns redact
# the parts that are never needed to debug anything (#355).
_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_SECRET_PARAMETER_PATTERN = re.compile(
    r"(?i)\b((?:\w*token|\w*key|password|passwd|secret|signature|sessionid"
    r"|csrftoken)=)[^&\s'\"<>;]+"
)
# `Authorization` values quoted in text. Case-sensitive and with a minimum
# length so prose such as "token expired" is left alone.
_AUTHORIZATION_PATTERN = re.compile(r"\b(Bearer|Token|Basic) [A-Za-z0-9._~+/=-]{20,}")
FILTERED = "[Filtered]"


def redact_text(value: str) -> str:
    """``value`` with email addresses and credentials replaced."""
    value = _EMAIL_PATTERN.sub(FILTERED, value)
    value = _SECRET_PARAMETER_PATTERN.sub(rf"\1{FILTERED}", value)
    return _AUTHORIZATION_PATTERN.sub(rf"\1 {FILTERED}", value)


def _is_sensitive_key(key: object) -> bool:
    return isinstance(key, str) and any(
        sensitive_key in key.lower() for sensitive_key in SENSITIVE_KEYS
    )


def _remove_query(value: str) -> str:
    return value.split("?", maxsplit=1)[0]


def _scrub_mapping(value: object, key: object | None = None) -> object:
    if isinstance(value, list):
        return [_scrub_mapping(item, key) for item in value]
    if isinstance(value, str):
        return redact_text(_remove_query(value) if key in URL_KEYS else value)
    if not isinstance(value, dict):
        return value
    return {
        item_key: (
            FILTERED if _is_sensitive_key(item_key) else _scrub_mapping(item, item_key)
        )
        for item_key, item in value.items()
    }


def _scrub_stacktrace(stacktrace: object) -> None:
    """Drop frame locals, in case anything turns them back on.

    ``include_local_variables`` is off (see ``initialize_glitchtip``), so an
    event should not carry them; a view's locals are exactly where a payload of
    private readings or a user's email would sit when it raised.
    """
    if not isinstance(stacktrace, dict):
        return
    for frame in stacktrace.get("frames") or []:
        if isinstance(frame, dict):
            frame.pop("vars", None)


def _scrub_exceptions(payload: dict[str, Any]) -> None:
    for container_key in ("exception", "threads"):
        container = payload.get(container_key)
        values = container.get("values") if isinstance(container, dict) else None
        for value in values or []:
            if not isinstance(value, dict):
                continue
            if isinstance(value.get("value"), str):
                value["value"] = redact_text(value["value"])
            _scrub_stacktrace(value.get("stacktrace"))
    _scrub_stacktrace(payload.get("stacktrace"))


def _scrub_messages(payload: dict[str, Any]) -> None:
    if isinstance(payload.get("message"), str):
        payload["message"] = redact_text(payload["message"])
    logentry = payload.get("logentry")
    if isinstance(logentry, dict):
        for key in ("message", "formatted"):
            if isinstance(logentry.get(key), str):
                logentry[key] = redact_text(logentry[key])
        if "params" in logentry:
            logentry["params"] = _scrub_mapping(logentry["params"])


def before_send(event: Event, hint: dict[str, Any]) -> Event | None:
    payload = cast(dict[str, Any], event)
    exc_info = hint.get("exc_info")
    original_exception = (
        exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
    )
    if (
        isinstance(original_exception, APIException)
        and 400 <= (original_exception.status_code) < 500
    ):
        return None
    if isinstance(original_exception, (Http404, PermissionDenied, ValidationError)):
        return None

    request = payload.get("request")
    if isinstance(request, dict):
        request.pop("data", None)
        request.pop("cookies", None)
        request.pop("query_string", None)
        request["headers"] = _scrub_mapping(request.get("headers", {}))
        request["url"] = _remove_query(request.get("url", ""))

    payload["extra"] = _scrub_mapping(payload.get("extra", {}))
    payload["contexts"] = _scrub_mapping(payload.get("contexts", {}))
    payload["breadcrumbs"] = _scrub_mapping(payload.get("breadcrumbs", {}))
    _scrub_exceptions(payload)
    _scrub_messages(payload)
    user = payload.get("user")
    if isinstance(user, dict):
        payload["user"] = {key: user[key] for key in ("id", "role") if key in user}
    return event


def initialize_glitchtip(*, dsn: str, environment: str, release: str) -> None:
    if not dsn:
        return

    sentry_sdk.init(
        dsn=dsn,
        environment=environment or None,
        release=release or None,
        send_default_pii=False,
        auto_session_tracking=False,
        traces_sample_rate=0.0,
        # Frame locals are where private data sits when a view raises: the
        # readings it was serializing, the station it resolved, the email it
        # was sending to. The stack trace without them is enough to debug.
        include_local_variables=False,
        before_send=before_send,
    )


# --- Log records ------------------------------------------------------------

_TRACEBACK_FORMATTER = logging.Formatter()
_REDACTING_FACTORY_FLAG = "_respira_redacting"


def _redacting_record_factory(
    base: Callable[..., logging.LogRecord],
) -> Callable[..., logging.LogRecord]:
    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = base(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            # A broken format string: leave it for logging to report as such.
            return record
        redacted = redact_text(message)
        if redacted != message:
            # Only rewritten when something was redacted, so every other record
            # keeps its template and arguments (and GlitchTip its grouping).
            record.msg = redacted
            record.args = ()
        if record.exc_info and record.exc_info[0] is not None:
            # Formatted now rather than by the handler: a formatter reuses
            # `exc_text` when it is set, so the traceback every handler prints
            # is the redacted one.
            traceback_text = _TRACEBACK_FORMATTER.formatException(record.exc_info)
            redacted_traceback = redact_text(traceback_text)
            if redacted_traceback != traceback_text:
                record.exc_text = redacted_traceback
        return record

    setattr(factory, _REDACTING_FACTORY_FLAG, True)
    return factory


def install_log_redaction() -> None:
    """Redact every log record, whichever logger or handler it goes through.

    A record factory rather than a handler filter: it runs once per record,
    before any handler — the console, Django's own, GlitchTip's logging
    integration, ``assertLogs`` — sees it, and covers third-party loggers
    (``django.request``, ``requests``) as well as ours. Idempotent.
    """
    current = logging.getLogRecordFactory()
    if getattr(current, _REDACTING_FACTORY_FLAG, False):
        return
    logging.setLogRecordFactory(_redacting_record_factory(current))
