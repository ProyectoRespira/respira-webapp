"""Work an anonymous endpoint must not be seen waiting for.

"¿Olvidaste tu contraseña?" and "¿Sos nuevo en la plataforma?" answer 204
whatever the address, so the response cannot tell a registered account from an
unknown one. Sending the email synchronously undoes that: only a known (or
pending) address waits for the SMTP round trip, and the response time gives
the answer away. Those endpoints therefore validate the address, hand the
account lookup *and* the delivery to this module, and answer at once — the
same work, in the same time, for every address.

A small in-process thread pool rather than a task queue: the project has no
broker or worker, and a lost email here costs one more click on the same
button. Threads survive the response (the pool is joined at interpreter exit,
so a gunicorn worker that is being recycled finishes what it holds first).

``ACCOUNT_EMAILS_IN_BACKGROUND`` off runs the work inline, which is what the
tests use: a worker thread has its own database connection and would not see
a test case's uncommitted rows, nor fill ``mail.outbox`` before the assertion.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from django.conf import settings
from django.db import close_old_connections, connection

logger = logging.getLogger(__name__)

# Two workers: these are a handful of emails an hour per IP, and a bound keeps
# a burst from opening more SMTP and database connections than it should.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="account-email")


def _run(fn: Callable[..., Any], args: tuple, kwargs: dict) -> None:
    close_old_connections()
    try:
        fn(*args, **kwargs)
    except Exception:
        # Nobody is waiting for the result, so the log is the only trace.
        logger.exception("Background task %s failed", getattr(fn, "__name__", fn))
    finally:
        # The pool's threads outlive the task; a connection left open here
        # would sit idle until the database dropped it.
        connection.close()


def run_after_response(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
    """Runs ``fn(*args, **kwargs)`` without making the caller wait for it.

    Exceptions are logged, never raised: the caller has already decided what
    to answer.
    """
    if not settings.ACCOUNT_EMAILS_IN_BACKGROUND:
        _run_inline(fn, args, kwargs)
        return
    _executor.submit(_run, fn, args, kwargs)


def _run_inline(fn: Callable[..., Any], args: tuple, kwargs: dict) -> None:
    # Same contract as the background path (log, never raise), but on the
    # caller's connection: closing it would break the request using it.
    try:
        fn(*args, **kwargs)
    except Exception:
        logger.exception("Background task %s failed", getattr(fn, "__name__", fn))
