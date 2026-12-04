"""Real, offline tests for leadgen/verification/emailawesome_verify.py —
the fallback email verifier the client added 2026-09-10 (chain step after
Abstract: "use it for pipeline's verification fallback when hunter and
abstract are exhausted").

The request/response contract here is CONFIRMED against real calls on
2026-09-10 (scripts/run_real_emailawesome_verify_test_20260910.py). It is
an async submit-then-poll API:

  POST https://api.emailawesome.com/api/validations/email_validation
       {"email": "<addr>"}  x-api-key header
    -> 201 {"id": "<uuid>", "status": "PENDING_BILLING",
            "email_address": "<addr>", "email_address_status": "PENDING"}
  GET  .../email_validation/<id>
    -> 200 {"id": "<uuid>", "status": "COMPLETE",
            "email_address_status": "VALID" | "INVALID" | "UNKNOWN"
                                  | "CATCH_ALL" | ...}

`_REAL_*` fixtures below are ACTUAL captured responses. Every transport in
this file is fake; no real HTTP call is made, and `sleep` is a no-op so
tests never actually wait.
"""

from __future__ import annotations

import pytest

from leadgen.common.provider_status import ProviderStatus
from leadgen.verification.emailawesome_verify import (
    EMAILAWESOME_VERIFICATION_STATUS_MAPPING,
    SUBMIT_URL,
    EmailAwesomeVerificationProvider,
    HttpResponse,
)
from leadgen.verification.status import VerificationStatus, map_provider_status

# --- ACTUAL captured responses (2026-09-10) ---------------------------------
_REAL_SUBMIT_201 = HttpResponse(201, {
    "id": "3f68668b-18f5-43be-ba5e-bf699bb185e1", "status": "PENDING_BILLING",
    "email_address": "support@stripe.com", "email_address_status": "PENDING",
    "creation_date": "2026-09-10T16:55:12.446+00:00",
    "last_modification_date": "2026-09-10T16:55:12.446+00:00",
})
_REAL_POLL_VALID = HttpResponse(200, {
    "id": "3f68668b-18f5-43be-ba5e-bf699bb185e1", "status": "COMPLETE",
    "email_address": "support@stripe.com", "email_address_status": "VALID",
    "creation_date": "2026-09-10T16:55:12.446+00:00",
    "last_modification_date": "2026-09-10T16:55:18.788+00:00",
})
_REAL_POLL_INVALID = HttpResponse(200, {
    "id": "21da3477-24b7-40eb-8a35-8f46e23675af", "status": "COMPLETE",
    "email_address": "no-such@stripe.com", "email_address_status": "INVALID",
})
_REAL_POLL_UNKNOWN = HttpResponse(200, {
    "id": "7b111d20-cfc0-48f7-88d7-5db2d0467525", "status": "COMPLETE",
    "email_address": "test@mailinator.com", "email_address_status": "UNKNOWN",
})
_REAL_POLL_CATCH_ALL = HttpResponse(200, {
    "id": "aaaaaaaa-0000-0000-0000-000000000000", "status": "COMPLETE",
    "email_address": "lauren.ireland@summerfridays.com", "email_address_status": "CATCH_ALL",
})


class _ScriptedTransport:
    """Returns queued responses in order; records every call."""

    def __init__(self, responses: list[HttpResponse]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def request(self, method, url, *, json_body=None, headers=None):
        self.calls.append({"method": method, "url": url, "json_body": json_body, "headers": headers})
        if not self._responses:
            raise AssertionError(f"unexpected extra request: {method} {url}")
        return self._responses.pop(0)


class _NoRealCallTransport:
    def request(self, method, url, *, json_body=None, headers=None):
        raise AssertionError(f"no real call is permitted in this test (attempted {method} {url})")


def _provider(responses, **kw):
    slept: list[float] = []
    kw.setdefault("poll_interval_seconds", 0.0)
    kw.setdefault("max_poll_attempts", 5)
    p = EmailAwesomeVerificationProvider("fake-key", _ScriptedTransport(responses), sleep=slept.append, **kw)
    return p, slept


# --- request contract ------------------------------------------------------

def test_submit_uses_post_x_api_key_and_email_body():
    p, _ = _provider([_REAL_SUBMIT_201, _REAL_POLL_VALID])
    p.verify("support@stripe.com")
    submit = p.transport.calls[0]
    assert submit["method"] == "POST"
    assert submit["url"] == SUBMIT_URL
    assert submit["json_body"] == {"email": "support@stripe.com"}
    assert submit["headers"]["x-api-key"] == "fake-key"
    # NO results_callback (the pipeline has no webhook server)
    assert "results_callback" not in (submit["json_body"] or {})


def test_poll_hits_the_id_subpath_with_get():
    p, _ = _provider([_REAL_SUBMIT_201, _REAL_POLL_VALID])
    p.verify("support@stripe.com")
    poll = p.transport.calls[1]
    assert poll["method"] == "GET"
    assert poll["url"] == f"{SUBMIT_URL}/3f68668b-18f5-43be-ba5e-bf699bb185e1"


def test_sleep_is_injected_tests_never_actually_wait():
    p, slept = _provider([_REAL_SUBMIT_201, _REAL_POLL_VALID])
    p.verify("support@stripe.com")
    assert slept == [0.0]  # one poll interval, the injected no-op


# --- verdict mapping (CLAUDE.md §12A) -------------------------------------

def test_real_submit_then_poll_valid_maps_to_verified():
    p, _ = _provider([_REAL_SUBMIT_201, _REAL_POLL_VALID])
    result = p.verify("support@stripe.com")
    assert result.provider_status == "available"
    assert result.raw_status == "VALID"
    assert map_provider_status(result.raw_status, EMAILAWESOME_VERIFICATION_STATUS_MAPPING) == VerificationStatus.VERIFIED


@pytest.mark.parametrize("poll_response,expected", [
    (_REAL_POLL_INVALID, VerificationStatus.INVALID),
    (_REAL_POLL_UNKNOWN, VerificationStatus.UNKNOWN),
    (_REAL_POLL_CATCH_ALL, VerificationStatus.RISKY),
])
def test_non_valid_verdicts_never_map_to_verified(poll_response, expected):
    p, _ = _provider([_REAL_SUBMIT_201, poll_response])
    result = p.verify("x@example.com")
    assert result.provider_status == "available"
    mapped = map_provider_status(result.raw_status, EMAILAWESOME_VERIFICATION_STATUS_MAPPING)
    assert mapped == expected
    assert mapped != VerificationStatus.VERIFIED


def test_only_VALID_is_verified_in_the_mapping():
    verified_keys = [k for k, v in EMAILAWESOME_VERIFICATION_STATUS_MAPPING.items() if v == "verified"]
    assert verified_keys == ["VALID"]


# --- polling / job-state behaviour --------------------------------------

def test_poll_tolerates_a_transient_503_then_completes():
    p, _ = _provider([_REAL_SUBMIT_201, HttpResponse(503, None), _REAL_POLL_VALID])
    result = p.verify("support@stripe.com")
    assert result.raw_status == "VALID"


def test_a_premature_verdict_while_job_still_processing_is_never_trusted():
    """2026-09-14 bounce-investigation hardening: EmailAwesome's job is an
    async, multi-stage pipeline (its own documented design) - a verdict
    that appears while `status` is still PROCESSING/IN_PROGRESS (not yet
    COMPLETE) must be ignored and polling must continue, never accepted as
    final. Only once status reaches COMPLETE is the (here: same) verdict
    trusted."""
    interim = HttpResponse(200, {"id": "x", "status": "PROCESSING", "email_address_status": "VALID"})
    final = HttpResponse(200, {"id": "x", "status": "COMPLETE", "email_address_status": "VALID"})
    p, slept = _provider([_REAL_SUBMIT_201, interim, final])
    result = p.verify("support@stripe.com")
    assert result.raw_status == "VALID"
    assert len(slept) == 2  # polled through the interim response, not short-circuited by it


def test_a_premature_INVALID_verdict_while_job_still_in_progress_is_never_trusted_either():
    """Symmetric guard - the hardening isn't specific to VALID; ANY verdict
    surfacing before the job is COMPLETE must be ignored."""
    interim = HttpResponse(200, {"id": "x", "status": "IN_PROGRESS", "email_address_status": "INVALID"})
    final = HttpResponse(200, {"id": "x", "status": "COMPLETE", "email_address_status": "UNKNOWN"})
    p, slept = _provider([_REAL_SUBMIT_201, interim, final])
    result = p.verify("support@stripe.com")
    assert result.raw_status == "UNKNOWN"  # the FINAL verdict wins, not the interim one
    assert len(slept) == 2


def test_job_stuck_pending_times_out_and_is_never_verified():
    pending = HttpResponse(200, {"id": "x", "status": "PENDING_BILLING", "email_address_status": "PENDING"})
    p, slept = _provider([_REAL_SUBMIT_201, pending, pending, pending, pending, pending], max_poll_attempts=5)
    result = p.verify("support@stripe.com")
    assert result.provider_status == ProviderStatus.UNAVAILABLE.value
    assert result.raw_status is None
    assert "poll_timeout" in result.reason
    assert len(slept) == 5


def test_billing_blocked_job_status_is_quota_exhausted_not_verified():
    blocked = HttpResponse(200, {"id": "x", "status": "INSUFFICIENT_CREDITS", "email_address_status": "PENDING"})
    p, _ = _provider([_REAL_SUBMIT_201, blocked])
    result = p.verify("support@stripe.com")
    assert result.provider_status == ProviderStatus.QUOTA_EXHAUSTED.value
    assert result.raw_status is None


def test_unrecognised_terminal_job_status_fails_closed():
    failed = HttpResponse(200, {"id": "x", "status": "FAILED", "email_address_status": "PENDING"})
    p, _ = _provider([_REAL_SUBMIT_201, failed])
    result = p.verify("support@stripe.com")
    assert result.provider_status == ProviderStatus.UNAVAILABLE.value
    assert result.raw_status is None


def test_submit_returns_terminal_verdict_inline_no_poll_needed():
    inline = HttpResponse(201, {"id": "x", "status": "COMPLETE", "email_address_status": "VALID"})
    p, slept = _provider([inline])
    result = p.verify("support@stripe.com")
    assert result.raw_status == "VALID"
    assert slept == []  # never polled
    assert len(p.transport.calls) == 1


# --- HTTP failure handling (fail closed) --------------------------------

@pytest.mark.parametrize("code,expected_status", [
    (401, ProviderStatus.UNAUTHORIZED.value),
    (403, ProviderStatus.UNAUTHORIZED.value),
    (429, ProviderStatus.QUOTA_EXHAUSTED.value),
    (402, ProviderStatus.QUOTA_EXHAUSTED.value),
    (400, ProviderStatus.INVALID_REQUEST.value),
    (500, ProviderStatus.UNAVAILABLE.value),
])
def test_submit_http_error_short_circuits_before_polling(code, expected_status):
    p, slept = _provider([HttpResponse(code, {"errors": [{"message": "nope"}]})])
    result = p.verify("support@stripe.com")
    assert result.provider_status == expected_status
    assert result.raw_status is None
    assert slept == []
    assert len(p.transport.calls) == 1  # only the submit, never a poll


def test_poll_http_401_is_surfaced_not_treated_as_verified():
    p, _ = _provider([_REAL_SUBMIT_201, HttpResponse(401, None)])
    result = p.verify("support@stripe.com")
    assert result.provider_status == ProviderStatus.UNAUTHORIZED.value
    assert result.raw_status is None


def test_submit_ok_but_no_id_and_no_verdict_is_not_verified():
    p, _ = _provider([HttpResponse(201, {"foo": "bar"})])
    result = p.verify("support@stripe.com")
    assert result.provider_status == "available"
    assert result.raw_status is None
    assert result.reason == "submit_ok_but_no_id_and_no_verdict"


# --- 2026-10-23: bounded retry of connection-level failures -----------------


class ConnectionError(Exception):  # noqa: A001 - same class NAME as requests' (matched by name)
    pass


class ReadTimeout(ConnectionError):  # requests' ReadTimeout is NOT retried on submit
    pass


class _FlakyTransport(_ScriptedTransport):
    def __init__(self, responses, failures):
        super().__init__(responses)
        self.failures = list(failures)

    def request(self, method, url, *, json_body=None, headers=None):
        if self.failures:
            exc = self.failures.pop(0)
            self.calls.append({"method": method, "url": url, "failed": type(exc).__name__})
            raise exc
        return super().request(method, url, json_body=json_body, headers=headers)


def _flaky_provider(responses, failures, **kw):
    slept: list[float] = []
    transport = _FlakyTransport(responses, failures)
    p = EmailAwesomeVerificationProvider("fake-key", transport, sleep=slept.append, poll_interval_seconds=0.0,
                                         max_poll_attempts=5, **kw)
    return p, transport, slept


def test_a_dropped_connection_on_submit_is_retried_with_backoff_then_verified():
    p, transport, slept = _flaky_provider([_REAL_SUBMIT_201, _REAL_POLL_VALID], [ConnectionError("refused")])
    result = p.verify("support@stripe.com")
    assert result.raw_status == "VALID"
    assert [c["method"] for c in transport.calls] == ["POST", "POST", "GET"]
    assert slept[0] == 2.0  # bounded exponential backoff, first step


def test_connection_retries_are_bounded_and_then_fail_closed():
    p, transport, slept = _flaky_provider([], [ConnectionError("a"), ConnectionError("b"), ConnectionError("c")])
    with pytest.raises(ConnectionError):
        p.verify("support@stripe.com")  # the chain records this as unavailable - never verified
    assert len(transport.calls) == 3 and slept == [2.0, 4.0]


def test_a_read_timeout_on_submit_is_never_resubmitted():
    """The first POST may have reached EmailAwesome - re-submitting could
    spend a second credit."""
    p, transport, _ = _flaky_provider([_REAL_SUBMIT_201], [ReadTimeout("read timed out")])
    with pytest.raises(ReadTimeout):
        p.verify("support@stripe.com")
    assert len(transport.calls) == 1
