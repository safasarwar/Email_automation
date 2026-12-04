# CLAUDE.md §8. Shared bounded exponential-backoff-with-jitter helper for
# every external adapter. Retries only transient failures (timeouts,
# connection errors, 429, 5xx); permanent errors (invalid credentials,
# malformed response) are not retried indefinitely. Respects provider rate
# limits.
#
# 2026-09-21 real-production-failure fix: a real Hunter Domain Search call
# raised `requests.exceptions.ConnectionError` (a genuine TCP/TLS-level
# connection reset) during the first live bounded geographic-sourcing run.
# Every call site in this project that classifies "is this exception worth
# retrying" previously wrote `isinstance(exc, (ConnectionError, TimeoutError))`
# — Python's BUILTIN exception classes. `requests.exceptions.ConnectionError`
# and `requests.exceptions.Timeout` do NOT inherit from those builtins; they
# inherit from `requests.exceptions.RequestException`, which inherits from
# `IOError` — the same class as the builtin `OSError` in Python 3. So the
# check silently never matched the real exception `requests` actually
# raises, the retry never fired, and the raw exception escaped all the way
# up through the orchestration layer (leadgen/sourcing/contact_discovery.py
# discover_contact(), leadgen/sourcing/company_discovery_fallback.py,
# leadgen/sourcing/chained_email_finder.py) uncaught, aborting the entire
# run instead of falling through to the next configured provider.
#
# is_transient_network_error() below is the ONE shared, correct check:
# `OSError` is a strict superset of the builtin `ConnectionError`/
# `TimeoutError` AND of every real `requests` transport-level exception
# this project's HTTP layer can raise (ConnectionError, Timeout,
# ChunkedEncodingError, etc. — all real subclasses of `requests.exceptions
# .RequestException`, itself an `IOError`/`OSError` subclass). This module
# deliberately does NOT import `requests` itself (kept transport-library-
# agnostic, matching every other *Client's own "only the real transport
# class imports requests" convention) — `OSError` alone is sufficient and
# already covers the real exception hierarchy correctly. This project's own
# HTTP transports never call `response.raise_for_status()` (status codes
# are always read directly off the response and classified separately —
# see e.g. leadgen/sourcing/hunter_client.py's classify_http_status()), so
# `requests.exceptions.HTTPError` (also an OSError subclass) never actually
# occurs here; treating any OSError as a transient transport failure is
# therefore correct for every real call site in this project.

from __future__ import annotations

import random
import time
from typing import Callable, TypeVar

from leadgen.campaigns.schema import RetryConfig

T = TypeVar("T")


def is_transient_network_error(exc: Exception) -> bool:
    """The one correct "is this a transport-level failure safe to retry"
    check — see this module's header comment for exactly why plain
    `isinstance(exc, (ConnectionError, TimeoutError))` (the builtin
    classes) was a real, production-observed bug. Use this everywhere a
    caller previously wrote that check, and in every NEW retry/exception-
    classification call site — never hand-roll the tuple again."""
    return isinstance(exc, OSError)


class RetryExhausted(Exception):
    """Raised when every attempt failed and the last one was still
    retryable but max_attempts was reached — distinguishes "gave up after
    trying" from a permanent error that was never retried at all."""

    def __init__(self, attempts: int, last_exception: Exception):
        self.attempts = attempts
        self.last_exception = last_exception
        super().__init__(f"gave up after {attempts} attempt(s): {last_exception}")


def call_with_retry(
    operation: Callable[[], T],
    *,
    retry_config: RetryConfig,
    is_retryable: Callable[[Exception], bool] = lambda exc: True,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = random.random,
) -> T:
    """Calls operation(), retrying with bounded exponential backoff + jitter
    only while is_retryable(exc) is True and attempts remain. A permanent
    error (is_retryable returns False) is raised immediately on first
    occurrence — never retried "indefinitely" or at all."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return operation()
        except Exception as exc:
            if attempt >= retry_config.max_attempts or not is_retryable(exc):
                if attempt >= retry_config.max_attempts and is_retryable(exc):
                    raise RetryExhausted(attempt, exc) from exc
                raise
            delay = min(
                retry_config.max_delay_seconds,
                retry_config.base_delay_seconds * (2 ** (attempt - 1)),
            )
            delay = delay * (0.5 + jitter() / 2)
            sleep(delay)
