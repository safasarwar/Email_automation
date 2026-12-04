"""Real tests for leadgen/sourcing/hunter_client.py's new email_verifier()
method and leadgen/verification/hunter_email_verifier.py's
HunterEmailVerifierProvider (2026-09-06 real confirmation follow-up). All
HTTP is a fake transport — no real network call anywhere in this file.

The `accept_all` fixture below reproduces the ACTUAL shape returned by the
one real GET /email-verifier call made in this task (for
lauren.ireland@summerfridays.com — a real lead from the 2026-09-04 LA
smoke test), trimmed of its `sources` array for brevity; every other field
is real. No further real call was made to obtain other status fixtures
(`valid`, `webmail`, etc.) — those reuse the SAME documented status
vocabulary already covered by leadgen/sourcing/providers.py's
HUNTER_VERIFICATION_STATUS_MAPPING tests, applied here to prove THIS
provider class maps them identically.
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.hunter_client import HttpResponse, HunterClient
from leadgen.sourcing.providers import HUNTER_VERIFICATION_STATUS_MAPPING
from leadgen.verification.hunter_email_verifier import HunterEmailVerifierProvider
from leadgen.verification.status import VerificationStatus, map_provider_status


class _FakeTransport:
    def __init__(self, response: HttpResponse):
        self.response = response
        self.calls: list[dict] = []

    def request(self, method, url, *, params=None, json_body=None, headers=None):
        self.calls.append({"method": method, "url": url, "params": params})
        return self.response


class _RaisesOnAnyRequestTransport:
    def request(self, method, url, *, params=None, json_body=None, headers=None):
        raise AssertionError(f"no real Hunter/API call is permitted in this test (attempted {method} {url})")


# Real shape observed 2026-09-06 for lauren.ireland@summerfridays.com,
# `sources` trimmed for brevity - every other field is the genuine response.
_REAL_ACCEPT_ALL_RESPONSE = {
    "status": "accept_all",
    "score": 82,
    "email": "lauren.ireland@summerfridays.com",
    "regexp": True,
    "gibberish": False,
    "disposable": False,
    "webmail": False,
    "mx_records": True,
    "smtp_server": True,
    "smtp_check": True,
    "accept_all": True,
    "block": False,
    "sources": [],
    "result": "risky",
    "_deprecation_notice": "Using result is deprecated, use status instead",
}


def test_real_accept_all_shape_maps_to_risky_never_verified():
    """Reproduces the ONE real call made in this task."""
    transport = _FakeTransport(HttpResponse(200, {"data": _REAL_ACCEPT_ALL_RESPONSE, "meta": {}}, {}))
    client = HunterClient("fake-key-never-used", transport)
    provider = HunterEmailVerifierProvider(client)

    result = provider.verify("lauren.ireland@summerfridays.com")

    assert result.provider_status == "available"
    assert result.raw_status == "accept_all"
    assert result.reason == "hunter_status=accept_all"
    status = map_provider_status(result.raw_status, HUNTER_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.RISKY
    assert status != VerificationStatus.VERIFIED
    assert len(transport.calls) == 1
    assert transport.calls[0]["params"] == {"email": "lauren.ireland@summerfridays.com"}


def test_valid_maps_to_verified():
    transport = _FakeTransport(HttpResponse(200, {"data": {"status": "valid", "email": "a@example.com"}}, {}))
    client = HunterClient("fake-key-never-used", transport)
    provider = HunterEmailVerifierProvider(client)

    result = provider.verify("a@example.com")

    status = map_provider_status(result.raw_status, HUNTER_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.VERIFIED


def test_unknown_and_invalid_never_map_to_verified():
    for raw, expected in (("unknown", VerificationStatus.UNKNOWN), ("invalid", VerificationStatus.INVALID)):
        transport = _FakeTransport(HttpResponse(200, {"data": {"status": raw}}, {}))
        client = HunterClient("fake-key-never-used", transport)
        provider = HunterEmailVerifierProvider(client)

        result = provider.verify("a@example.com")
        status = map_provider_status(result.raw_status, HUNTER_VERIFICATION_STATUS_MAPPING)
        assert status == expected
        assert status != VerificationStatus.VERIFIED


def test_documented_but_unmapped_statuses_fail_closed_to_unknown():
    """webmail/disposable are documented Hunter values (confirmed via
    Hunter's own docs, not observed in this task's one real call) not
    currently in HUNTER_VERIFICATION_STATUS_MAPPING - map_provider_status's
    own fail-closed default must still keep them non-verified."""
    for raw in ("webmail", "disposable"):
        transport = _FakeTransport(HttpResponse(200, {"data": {"status": raw}}, {}))
        client = HunterClient("fake-key-never-used", transport)
        provider = HunterEmailVerifierProvider(client)

        result = provider.verify("a@example.com")
        status = map_provider_status(result.raw_status, HUNTER_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.UNKNOWN
        assert status != VerificationStatus.VERIFIED


def test_missing_status_field_is_never_treated_as_verified():
    transport = _FakeTransport(HttpResponse(200, {"data": {"email": "a@example.com"}}, {}))
    client = HunterClient("fake-key-never-used", transport)
    provider = HunterEmailVerifierProvider(client)

    result = provider.verify("a@example.com")

    assert result.provider_status == "available"
    assert result.raw_status is None
    status = map_provider_status(result.raw_status, HUNTER_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN


def test_401_maps_to_unauthorized_never_verified():
    transport = _FakeTransport(HttpResponse(401, {"errors": [{"id": "unauthorized", "details": "bad key"}]}, {}))
    client = HunterClient("bad-key", transport)
    provider = HunterEmailVerifierProvider(client)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAUTHORIZED.value
    assert result.raw_status is None


def test_429_maps_to_quota_exhausted_never_verified():
    transport = _FakeTransport(HttpResponse(429, {"errors": [{"id": "too_many_requests"}]}, {}))
    client = HunterClient("fake-key-never-used", transport)
    provider = HunterEmailVerifierProvider(client)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.QUOTA_EXHAUSTED.value


def test_construction_makes_no_network_call():
    client = HunterClient("fake-key-never-used", _RaisesOnAnyRequestTransport())
    HunterEmailVerifierProvider(client)  # must not raise


def test_email_verifier_client_method_uses_get_and_email_param_only():
    """Confirms the request shape matches the other GET endpoints
    (domain_search/email_finder) — api_key via header only, not duplicated
    into params like discover()'s POST body requires."""
    transport = _FakeTransport(HttpResponse(200, {"data": {"status": "valid"}}, {}))
    client = HunterClient("fake-key-never-used", transport)

    client.email_verifier("a@example.com")

    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["url"].endswith("/email-verifier")
    assert transport.calls[0]["params"] == {"email": "a@example.com"}
