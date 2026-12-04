"""Real, offline tests for leadgen/verification/abstract_api_verify.py — the
candidate zero-cost fallback verification provider.

History (see that module's own docstring for the full narrative):
  - 2026-09-05: implemented against Abstract's "Email Validation" product,
    guessing a flat top-level `status`/`deliverability` response shape from
    prose documentation, never a real JSON example.
  - 2026-09-07 correction #1: a real call against that product returned
    HTTP 401 — the provisioned account only has Abstract's current "Email
    Reputation" product. BASE_URL corrected.
  - 2026-09-07 correction #2: a real call against the corrected endpoint
    succeeded, but the REAL response nests the deliverability verdict under
    `email_deliverability.status`, not a top-level field. Fixed to read the
    real path. The `_REAL_RESPONSE` fixture below is the ACTUAL captured
    body for lauren.ireland@summerfridays.com (a real lead), used as this
    file's primary fixture so the tests exercise the real shape, not a
    hand-approximated one.

Every transport here is fake; no real HTTP call is ever made, and
RequestsHttpTransport (the one class that would) is never imported.
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.verification.abstract_api_verify import (
    ABSTRACT_API_VERIFICATION_STATUS_MAPPING,
    BASE_URL,
    AbstractApiVerificationProvider,
    HttpResponse,
)
from leadgen.verification.status import VerificationStatus, map_provider_status


class _FakeTransport:
    def __init__(self, response: HttpResponse):
        self.response = response
        self.calls: list[dict] = []

    def request(self, method, url, *, params=None):
        self.calls.append({"method": method, "url": url, "params": params})
        return self.response


class _RaisesOnAnyRequestTransport:
    def request(self, method, url, *, params=None):
        raise AssertionError(f"no real call is permitted in this test (attempted {method} {url})")


def _reputation_body(status: str, **overrides) -> dict:
    """Builds a response in the REAL Email Reputation shape — nested
    category objects, deliverability verdict under email_deliverability."""
    body = {
        "email_address": "a@example.com",
        "suggested_correction": None,
        "email_deliverability": {
            "status": status,
            "status_detail": "valid_email",
            "is_format_valid": True,
            "is_smtp_valid": True,
            "is_mx_valid": True,
            "mx_records": [],
        },
        "email_sender": {"first_name": None, "last_name": None, "email_provider_name": None, "organization_name": None, "organization_type": None},
        "email_domain": {"domain": "example.com", "domain_age": 100, "is_live_site": True, "is_risky_tld": False},
        "email_quality": {"score": 0.5, "is_free_email": False, "is_disposable": False, "is_catchall": None, "is_role": False},
        "email_risk": {"address_risk_status": "low", "domain_risk_status": "low"},
        "email_breaches": {"total_breaches": 0, "date_first_breached": None, "date_last_breached": None, "breached_domains": []},
    }
    body.update(overrides)
    return body


# The ACTUAL response captured 2026-09-07 for lauren.ireland@summerfridays.com
# (a real lead) — used as this file's primary real-shape fixture.
_REAL_RESPONSE = {
    "email_address": "lauren.ireland@summerfridays.com",
    "suggested_correction": None,
    "email_deliverability": {
        "status": "deliverable",
        "status_detail": "valid_email",
        "is_format_valid": True,
        "is_smtp_valid": True,
        "is_mx_valid": True,
        "mx_records": ["mxa-00a78d01.gslb.pphosted.com", "mxb-00a78d01.gslb.pphosted.com"],
    },
    "email_sender": {
        "first_name": "Lauren", "last_name": "Ireland",
        "email_provider_name": None, "organization_name": None, "organization_type": "commercial",
    },
    "email_domain": {
        "domain": "summerfridays.com", "domain_age": 7575, "is_live_site": True,
        "registrar": "MarkMonitor, Inc.", "registrar_url": "https://markmonitor.com",
        "date_registered": "2005-12-07", "date_last_renewed": "2024-10-08",
        "date_expires": "2027-12-07", "is_risky_tld": False,
    },
    "email_quality": {
        "score": 0.99, "is_free_email": False, "is_username_suspicious": False,
        "is_disposable": False, "is_catchall": None, "is_subaddress": False, "is_role": False,
        "is_dmarc_enforced": True, "is_spf_strict": True, "minimum_age": None,
    },
    "email_risk": {"address_risk_status": "low", "domain_risk_status": "low"},
    "email_breaches": {"total_breaches": 0, "date_first_breached": None, "date_last_breached": None, "breached_domains": []},
}


def test_fabricated_address_at_a_catchall_domain_reproduced_real_evidence():
    """2026-09-12 bounce investigation: a REAL call this session against a
    deliberately fabricated, nonexistent address at a real corporate domain
    (definitely-invalid-xyz999@stripe.com) returned `deliverable` with
    email_quality.is_catchall=True — proof this exact situation happens in
    this project's own account. Must NOT map to verified after the fix."""
    body = _reputation_body("deliverable", email_quality={
        "score": 0.4, "is_free_email": False, "is_disposable": False,
        "is_catchall": True, "is_role": False,
    })
    transport = _FakeTransport(HttpResponse(200, body))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("definitely-invalid-xyz999@stripe.com")

    assert result.provider_status == "available"
    assert result.raw_status == "deliverable_catchall"
    assert "is_catchall=true" in result.reason
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status != VerificationStatus.VERIFIED
    assert status == VerificationStatus.RISKY


def test_deliverable_with_high_address_risk_is_not_verified():
    body = _reputation_body("deliverable", email_risk={"address_risk_status": "high", "domain_risk_status": "low"})
    transport = _FakeTransport(HttpResponse(200, body))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.raw_status == "deliverable_high_risk"
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.RISKY


def test_deliverable_with_medium_domain_risk_is_not_verified():
    body = _reputation_body("deliverable", email_risk={"address_risk_status": "low", "domain_risk_status": "medium"})
    transport = _FakeTransport(HttpResponse(200, body))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.raw_status == "deliverable_high_risk"
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.RISKY


def test_deliverable_with_low_risk_and_no_catchall_is_still_verified():
    """Regression guard: the fix must not over-reject the normal, genuine
    case — low risk and is_catchall False/None still verifies."""
    body = _reputation_body("deliverable", email_quality={"is_catchall": False}, email_risk={"address_risk_status": "low", "domain_risk_status": "low"})
    transport = _FakeTransport(HttpResponse(200, body))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.raw_status == "deliverable"
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.VERIFIED


def test_deliverable_with_null_catchall_and_missing_risk_is_still_verified():
    """A MISSING/None signal is never treated as elevated - only an
    EXPLICIT positive/elevated value downgrades the verdict (matches the
    real captured fixture's own is_catchall: None)."""
    body = _reputation_body("deliverable", email_quality={"is_catchall": None}, email_risk={})
    transport = _FakeTransport(HttpResponse(200, body))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.raw_status == "deliverable"
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.VERIFIED


def test_undeliverable_is_never_downgrade_checked_stays_invalid():
    """Downgrade logic only ever applies to 'deliverable' - undeliverable/
    unknown pass through unchanged (they were never verified anyway)."""
    body = _reputation_body("undeliverable", email_quality={"is_catchall": True}, email_risk={"address_risk_status": "high"})
    transport = _FakeTransport(HttpResponse(200, body))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.raw_status == "undeliverable"  # not rewritten
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.INVALID


def test_real_captured_response_maps_deliverable_to_verified():
    """The ACTUAL real call's response, unmodified — proves the fix reads
    the correct nested path against genuine data, not just a hand-built
    approximation."""
    transport = _FakeTransport(HttpResponse(200, _REAL_RESPONSE))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("lauren.ireland@summerfridays.com")

    assert result.provider_status == "available"
    assert result.raw_status == "deliverable"
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.VERIFIED


def test_deliverable_maps_to_verified_via_the_explicit_mapping():
    transport = _FakeTransport(HttpResponse(200, _reputation_body("deliverable")))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == "available"
    assert result.raw_status == "deliverable"
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.VERIFIED


def test_undeliverable_does_not_map_to_verified():
    transport = _FakeTransport(HttpResponse(200, _reputation_body("undeliverable")))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("bad@example.com")

    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.INVALID
    assert status != VerificationStatus.VERIFIED


def test_unknown_does_not_map_to_verified():
    transport = _FakeTransport(HttpResponse(200, _reputation_body("unknown")))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("maybe@example.com")

    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN


def test_missing_email_deliverability_object_is_never_treated_as_verified():
    """CLAUDE.md §12A: never infer a positive result from HTTP 200 alone."""
    transport = _FakeTransport(HttpResponse(200, {"email_address": "a@example.com"}))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == "available"
    assert result.raw_status is None
    status = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN


def test_missing_status_within_email_deliverability_is_never_treated_as_verified():
    transport = _FakeTransport(HttpResponse(200, {"email_deliverability": {"status_detail": "valid_email"}}))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.raw_status is None


def test_a_flat_top_level_status_field_is_never_mistaken_for_the_real_one():
    """Regression guard for the original 2026-09-05 bug: a top-level
    `status` (the old, wrong, guessed shape) must NOT be read — only the
    real nested email_deliverability.status counts."""
    transport = _FakeTransport(HttpResponse(200, {"status": "deliverable"}))  # old, wrong shape
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.raw_status is None  # NOT "deliverable" - the flat field must be ignored


def test_401_maps_to_unauthorized_never_verified():
    transport = _FakeTransport(HttpResponse(401, {"error": "invalid api key"}))
    provider = AbstractApiVerificationProvider("bad-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAUTHORIZED.value
    assert result.raw_status is None


def test_429_maps_to_quota_exhausted_never_verified():
    transport = _FakeTransport(HttpResponse(429, None))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.QUOTA_EXHAUSTED.value


def test_5xx_maps_to_unavailable_never_verified():
    transport = _FakeTransport(HttpResponse(503, None))
    provider = AbstractApiVerificationProvider("fake-key", transport)

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAVAILABLE.value


def test_construction_makes_no_network_call():
    AbstractApiVerificationProvider("fake-key", _RaisesOnAnyRequestTransport())  # must not raise


def test_targets_the_email_reputation_endpoint_not_the_deprecated_one():
    """2026-09-07: a real call confirmed the account only has access to
    Abstract's current Email Reputation product, not the old Email
    Validation one — this must never regress back to the wrong host."""
    assert BASE_URL == "https://emailreputation.abstractapi.com/v1/"


def test_request_uses_api_key_and_email_query_params():
    transport = _FakeTransport(HttpResponse(200, _reputation_body("deliverable")))
    provider = AbstractApiVerificationProvider("real-looking-key", transport)

    provider.verify("a@example.com")

    assert transport.calls[0]["url"] == BASE_URL
    assert transport.calls[0]["params"] == {"api_key": "real-looking-key", "email": "a@example.com"}
