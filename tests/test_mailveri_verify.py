"""Real, offline tests for leadgen/verification/mailveri_verify.py — the
FOURTH-step candidate fallback email verifier (this task's §8/§10).

History:
  - 2026-09-09 (production-readiness task): implemented against public
    documentation only (no real call permitted that task) — request/
    response shape guessed from docs, exactly the situation Abstract API was
    in before its own 2026-09-07 real-call correction.
  - 2026-09-09 (real confirmation #1): ONE real, controlled call was made
    for lauren.ireland@summerfridays.com (see
    scripts/run_real_mailveri_verify_test_20260909.py) against the
    documented endpoint, using the API key present in `.env` at the time.
    The REAL result was HTTP 404, empty body — the endpoint does not exist
    as documented.
  - 2026-09-10 (real confirmation #2, retest with a NEWLY ISSUED API key):
    the user added a new MailVeri API key to `.env`. ONE more real,
    controlled call was made — SAME email, SAME documented endpoint
    (deliberately not changed, per instruction not to guess a different
    one), only the key differs (see
    scripts/run_real_mailveri_verify_test_20260910.py). The REAL result was
    AGAIN HTTP 404, empty body. A 404 (not 401/403) on two independent keys
    is strong evidence this is a genuinely wrong/nonexistent endpoint path,
    not an authentication/account problem.
  - 2026-09-11 (real confirmation #3, retest with the CORRECTED `.env`
    variable name): the user corrected the `.env` variable's name to
    exactly `MAILVERI_API_KEY` (the key's VALUE was unchanged from
    2026-09-10). ONE more real, controlled call was made (see
    scripts/run_real_mailveri_verify_test_20260911.py) — SAME email, SAME
    endpoint. The REAL result was AGAIN HTTP 404, empty body — expected,
    since Windows' case-insensitive `os.environ` had already matched the
    same key value under either name in the prior test. This confirms the
    variable-name spelling was never the cause.
  - 2026-09-11 (real confirmation #4, via direct curl at the user's
    explicit request to confirm the exact literal format — endpoint as a
    bare URL string, key ONLY in an `Authorization: Bearer` header, never
    in the URL/query string, exactly what this module already does). SAME
    key value as #3. The REAL result was AGAIN HTTP 404 — this time with a
    non-empty plain-text body, `"API 404: Not Found"` (a generic API-
    gateway "no route registered" message, not an authentication-specific
    401/403 rejection). The prior three attempts' json_body was recorded
    as None only because RequestsHttpTransport's `resp.json()` raised
    ValueError on this same plain-text body — the underlying HTTP response
    was presumably identical all four times.
  `_REAL_404_RESPONSE` below is the ACTUAL captured result (identical all
  four times at the HTTP-status level), used as a regression fixture
  proving the code fails SAFELY (never verified, never crashes) against
  this genuine real-world outcome. The remaining "documented shape" tests
  below still exercise the code against the (now known to be non-
  functional) documented shape, for completeness/regression coverage only —
  they are NOT evidence the real API behaves this way; only
  `_REAL_404_RESPONSE` is real evidence.

Every transport here is fake; no real HTTP call is ever made in this file
itself, and RequestsHttpTransport (the one class that would) is never
imported here.
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.verification.mailveri_verify import (
    BASE_URL,
    MAILVERI_VERIFICATION_STATUS_MAPPING,
    HttpResponse,
    MailVeriVerificationProvider,
)
from leadgen.verification.status import VerificationStatus, map_provider_status


class _FakeTransport:
    def __init__(self, response: HttpResponse):
        self.response = response
        self.calls: list[dict] = []

    def request(self, method, url, *, params=None, headers=None):
        self.calls.append({"method": method, "url": url, "params": params, "headers": headers})
        return self.response


class _RaisesOnAnyRequestTransport:
    def request(self, method, url, *, params=None, headers=None):
        raise AssertionError(f"no real call is permitted in this test (attempted {method} {url})")


def _body(status: str, **overrides) -> dict:
    body = {
        "email": "a@example.com", "status": status,
        "is_disposable": False, "is_role_account": False, "is_catch_all": False,
        "domain": "example.com", "mx_records": ["mx1.example.com"],
    }
    body.update(overrides)
    return body


# The ACTUAL response captured 2026-09-09 for lauren.ireland@summerfridays.com
# (a real lead) via scripts/run_real_mailveri_verify_test_20260909.py —
# HTTP 404, no body — captured IDENTICALLY on 2026-09-09 (original key),
# 2026-09-10 (a newly issued key), and 2026-09-11 (the corrected `.env`
# variable name), same documented endpoint, deliberately never changed.
# This is the genuine real evidence in this file; everything else below
# tests against the documented-but-unconfirmed shape.
_REAL_404_RESPONSE = HttpResponse(404, None)


def test_real_confirmation_call_result_is_handled_safely_never_verified():
    """The REAL confirmation call result, reproduced identically across
    FOUR independent real calls (2026-09-09 original key, 2026-09-10 a
    newly issued key, 2026-09-11 the corrected `.env` variable name,
    2026-09-11 a direct-curl format re-check) — a 404 (not 401/403) across
    two key values, one env-var-name correction, and one literal-format
    re-check indicates a genuinely wrong/nonexistent endpoint path, not an
    authentication/account/naming/format problem. Proves the documented
    endpoint's actual failure (HTTP 404) is classified conservatively
    (UNAVAILABLE, not a crash, not a guessed positive) and can never reach
    VERIFIED - the hard export gate held even against a fully broken
    real-world integration."""
    transport = _FakeTransport(_REAL_404_RESPONSE)
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("lauren.ireland@summerfridays.com")

    assert result.provider_status == ProviderStatus.UNAVAILABLE.value
    assert result.raw_status is None
    assert result.reason == "http_404"
    # No raw_status at all means map_provider_status is never even
    # meaningfully reachable for this outcome - verify_email() itself
    # short-circuits on provider_status != "available" before ever mapping.


def test_valid_maps_to_verified():
    transport = _FakeTransport(HttpResponse(200, _body("VALID")))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == "available"
    assert result.raw_status == "VALID"
    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.VERIFIED


def test_invalid_does_not_map_to_verified():
    transport = _FakeTransport(HttpResponse(200, _body("INVALID")))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("bad@example.com")

    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.INVALID
    assert status != VerificationStatus.VERIFIED


def test_disposable_does_not_map_to_verified():
    transport = _FakeTransport(HttpResponse(200, _body("DISPOSABLE")))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("a@10minutemail.com")

    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.DISPOSABLE


def test_role_account_does_not_map_to_verified():
    transport = _FakeTransport(HttpResponse(200, _body("ROLE_ACCOUNT")))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("info@example.com")

    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.ROLE_BASED


def test_catch_all_does_not_map_to_verified():
    """CATCH_ALL cannot confirm a SPECIFIC mailbox is deliverable - same
    reasoning as Hunter's own accept_all -> risky mapping."""
    transport = _FakeTransport(HttpResponse(200, _body("CATCH_ALL")))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.RISKY
    assert status != VerificationStatus.VERIFIED


def test_full_inbox_does_not_map_to_verified():
    transport = _FakeTransport(HttpResponse(200, _body("FULL_INBOX")))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.RISKY


def test_unknown_does_not_map_to_verified():
    transport = _FakeTransport(HttpResponse(200, _body("UNKNOWN")))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("maybe@example.com")

    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN


def test_missing_status_field_is_never_treated_as_verified():
    """CLAUDE.md §12A: never infer a positive result from HTTP 200 alone."""
    transport = _FakeTransport(HttpResponse(200, {"email": "a@example.com"}))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == "available"
    assert result.raw_status is None
    status = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN


def test_401_maps_to_unauthorized_never_verified():
    transport = _FakeTransport(HttpResponse(401, {"error": "invalid api key"}))
    provider = MailVeriVerificationProvider("bad-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAUTHORIZED.value
    assert result.raw_status is None


def test_429_maps_to_quota_exhausted_never_verified():
    transport = _FakeTransport(HttpResponse(429, None))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.QUOTA_EXHAUSTED.value


def test_5xx_maps_to_unavailable_never_verified():
    transport = _FakeTransport(HttpResponse(503, None))
    provider = MailVeriVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAVAILABLE.value


def test_construction_makes_no_network_call():
    MailVeriVerificationProvider("fake-key", _RaisesOnAnyRequestTransport())  # must not raise


def test_request_uses_bearer_auth_header_and_email_query_param():
    transport = _FakeTransport(HttpResponse(200, _body("VALID")))
    provider = MailVeriVerificationProvider("real-looking-key", transport)

    provider.verify("a@example.com")

    assert transport.calls[0]["url"] == BASE_URL
    assert transport.calls[0]["params"] == {"email": "a@example.com"}
    assert transport.calls[0]["headers"] == {"Authorization": "Bearer real-looking-key"}


def test_api_key_never_appears_in_query_params():
    """Unlike Abstract/Hunter (which pass their key as a query param), this
    documented MailVeri product uses a Bearer header - proves the key is
    never accidentally also leaked into params (e.g. logged URLs)."""
    transport = _FakeTransport(HttpResponse(200, _body("VALID")))
    provider = MailVeriVerificationProvider("super-secret-key", transport)

    provider.verify("a@example.com")

    assert "super-secret-key" not in str(transport.calls[0]["params"])
