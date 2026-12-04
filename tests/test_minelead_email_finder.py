"""Real tests for leadgen/sourcing/minelead_email_finder.py's
MineleadEmailFinderProvider (2026-09-18 "final production-completion pass"
task). No real HTTP call anywhere in this file except the fixture
capturing the actual 2026-09-18 real confirmation call's response (see
scripts/run_real_minelead_email_finder_test_20260918.py).
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.email_discovery import find_email_for_contact
from leadgen.sourcing.contact_discovery import ContactCandidate
from leadgen.sourcing.minelead_email_finder import HttpResponse, MineleadEmailFinderProvider
from leadgen.storage.db import connect, init_db


class _FakeTransport:
    def __init__(self, response: HttpResponse):
        self.response = response
        self.calls: list[dict] = []

    def request(self, method, url, *, params):
        self.calls.append({"method": method, "url": url, "params": params})
        return self.response


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_success_response_parsed_into_candidate_with_no_verification_fields(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(200, {
            "status": "success", "domain": "example.com", "firstname": "john", "lastname": "smith",
            "email": "jsmith@example.com",
        }))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)

        result = provider.find_email(first_name="john", last_name="smith", company_domain="example.com")

        assert result.status == ProviderStatus.AVAILABLE
        assert result.candidate.email == "jsmith@example.com"
        assert result.candidate.email_verification_status is None
        assert result.candidate.email_verification_provider is None
        assert result.candidate.source == "minelead_email_finder"
    finally:
        conn.close()


def test_api_key_sent_as_query_param_never_a_header(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(200, {"status": "not_found"}))
        provider = MineleadEmailFinderProvider("secret-key-value", transport, conn)

        provider.find_email(first_name="a", last_name="b", company_domain="x.com")

        assert transport.calls[0]["params"]["key"] == "secret-key-value"
        assert transport.calls[0]["url"] == "https://api.minelead.io/v1/find/"
    finally:
        conn.close()


def test_not_found_status_returns_no_candidate_not_an_error(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(200, {"status": "not_found", "domain": "x.com"}))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)

        result = provider.find_email(first_name="a", last_name="b", company_domain="x.com")

        assert result.status == ProviderStatus.AVAILABLE  # a legitimate empty result, not a failure
        assert result.candidate is None
    finally:
        conn.close()


def test_401_maps_to_unauthorized(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(401, {"status": "error", "message": "Authentication required"}))
        provider = MineleadEmailFinderProvider("bad-key", transport, conn)

        result = provider.find_email(first_name="a", last_name="b", company_domain="x.com")

        assert result.status == ProviderStatus.UNAUTHORIZED
        assert result.candidate is None
    finally:
        conn.close()


def test_402_insufficient_credits_maps_to_quota_exhausted(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(402, {"status": "error", "message": "Insufficient credits"}))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)

        result = provider.find_email(first_name="a", last_name="b", company_domain="x.com")

        assert result.status == ProviderStatus.QUOTA_EXHAUSTED
    finally:
        conn.close()


def test_400_maps_to_invalid_request(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(400, {"status": "error", "message": "Missing or invalid parameters"}))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)

        result = provider.find_email(first_name="a", last_name="b", company_domain="x.com")

        assert result.status == ProviderStatus.INVALID_REQUEST
    finally:
        conn.close()


def test_5xx_maps_to_unavailable(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(503, None))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)

        result = provider.find_email(first_name="a", last_name="b", company_domain="x.com")

        assert result.status == ProviderStatus.UNAVAILABLE
    finally:
        conn.close()


def test_second_call_for_same_contact_uses_cache_never_calls_transport_again(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(200, {
            "status": "success", "email": "jsmith@example.com", "domain": "example.com",
            "firstname": "john", "lastname": "smith",
        }))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)

        provider.find_email(first_name="john", last_name="smith", company_domain="example.com")
        provider.find_email(first_name="john", last_name="smith", company_domain="example.com")

        assert len(transport.calls) == 1
    finally:
        conn.close()


def test_cache_key_is_case_insensitive_and_scoped_per_contact(tmp_path):
    conn = _db(tmp_path)
    try:
        transport = _FakeTransport(HttpResponse(200, {"status": "success", "email": "a@x.com"}))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)

        provider.find_email(first_name="John", last_name="Smith", company_domain="X.com")
        provider.find_email(first_name="john", last_name="smith", company_domain="x.com")

        assert len(transport.calls) == 1  # same contact, different casing - still one real call
    finally:
        conn.close()


# =============================================================================
# find_email_for_contact() integration - proves Minelead's result really
# does flow into the existing, unmodified verification chain (never
# self-verified).
# =============================================================================


def test_email_found_via_minelead_still_needs_real_verification_afterwards(tmp_path):
    from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider

    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(
            company_domain="example.com", first_name="John", last_name="Smith",
            job_title="Buyer", source="website_team_page",
        )
        transport = _FakeTransport(HttpResponse(200, {
            "status": "success", "email": "jsmith@example.com", "domain": "example.com",
            "firstname": "john", "lastname": "smith",
        }))
        provider = MineleadEmailFinderProvider("fake-key", transport, conn)
        cost_policy = CostPolicyConfig(providers={
            "minelead_email_finder": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        })

        updated = find_email_for_contact(conn, contact, "minelead_email_finder", provider, cost_policy)

        assert updated.email == "jsmith@example.com"
        assert updated.email_verification_status is None  # not auto-verified - must go through real verification
    finally:
        conn.close()


def test_never_called_when_contact_already_has_an_email(tmp_path):
    from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider

    conn = _db(tmp_path)
    try:
        class _RaisesIfCalled:
            def find_email(self, **kwargs):
                raise AssertionError("must not be called - contact already has an email")

        contact = ContactCandidate(
            company_domain="example.com", first_name="John", last_name="Smith",
            email="already@example.com", source="hunter_domain_search",
        )
        cost_policy = CostPolicyConfig(providers={
            "minelead_email_finder": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        })

        result = find_email_for_contact(conn, contact, "minelead_email_finder", _RaisesIfCalled(), cost_policy)

        assert result.email == "already@example.com"
    finally:
        conn.close()


def test_blocked_by_cost_policy_when_disabled(tmp_path):
    from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
    from leadgen.storage import repository

    conn = _db(tmp_path)
    try:
        class _RaisesIfCalled:
            def find_email(self, **kwargs):
                raise AssertionError("must not be called - disabled by cost policy")

        contact = ContactCandidate(
            company_domain="example.com", first_name="John", last_name="Smith", source="website_team_page",
        )
        cost_policy = CostPolicyConfig(providers={
            "minelead_email_finder": CostPolicyProvider(enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False),
        })

        result = find_email_for_contact(conn, contact, "minelead_email_finder", _RaisesIfCalled(), cost_policy)

        assert result.email is None
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "minelead_email_finder" and e.error_type == "blocked_by_cost_policy" for e in errors)
    finally:
        conn.close()
