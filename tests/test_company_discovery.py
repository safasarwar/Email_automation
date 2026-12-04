"""Real tests for leadgen/sourcing/company_discovery.py's
discover_companies() orchestrator. Fake CompanyDiscoveryProvider - no real
network call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult, discover_companies
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


class _FakeProvider:
    def __init__(self, status=ProviderStatus.AVAILABLE, companies=None):
        self.status = status
        self.companies = companies or []
        self.calls = 0

    def discover(self):
        self.calls += 1
        return CompanyDiscoveryResult(status=self.status, companies=self.companies)


def _cost_policy(**overrides) -> CostPolicyConfig:
    defaults = CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
    return CostPolicyConfig(providers={"discover": overrides.get("discover", defaults)})


def test_discover_companies_returns_provider_results(tmp_path):
    conn = _db(tmp_path)
    try:
        provider = _FakeProvider(companies=[CompanyCandidate(domain="x.com", name="X Co", source="discover")])
        result = discover_companies(conn, "discover", provider, _cost_policy())
        assert [c.domain for c in result] == ["x.com"]
    finally:
        conn.close()


def test_discover_companies_provider_exception_returns_empty_not_raised(tmp_path):
    """2026-09-21 real-production-failure regression: the single-provider
    entry point (e.g. a bare HunterDiscoverProvider not wrapped in
    FallbackCompanyDiscoveryProvider) must never let a raw exception
    propagate and crash the run."""
    import requests

    class _RaisingProvider:
        def discover(self):
            raise requests.exceptions.ConnectionError("Connection aborted (simulated reset)")

    conn = _db(tmp_path)
    try:
        result = discover_companies(conn, "discover", _RaisingProvider(), _cost_policy())

        assert result == []
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "discover"]
        assert len(matching) == 1
        assert matching[0].error_type == "unavailable"
        assert matching[0].retryable is True
    finally:
        conn.close()


# =============================================================================
# 2026-09-16 "genuinely solve the Hunter operational dependency" addition:
# domain is now OPTIONAL on CompanyCandidate (a discovery-candidate concept,
# separate from contact-readiness — see the dataclass's own docstring).
# =============================================================================


def test_domain_defaults_to_none_for_a_company_identity_only_source():
    candidate = CompanyCandidate(name="Some Registered Business", source="la_open_data_company_discovery")
    assert candidate.domain is None


def test_source_record_id_preserves_provenance_even_with_no_domain():
    candidate = CompanyCandidate(
        name="Some Registered Business", source="la_open_data_company_discovery", source_record_id="123-456",
    )
    assert candidate.source_record_id == "123-456"
    assert candidate.domain is None


def test_existing_domain_bearing_sources_are_completely_unaffected():
    """Hunter/OSM-shaped candidates - domain given explicitly - behave
    exactly as before; making the field optional never weakens a source
    that already supplies one."""
    candidate = CompanyCandidate(domain="realcompany.com", name="Real Company", source="hunter_discover")
    assert candidate.domain == "realcompany.com"


def test_discover_companies_blocked_by_cost_policy(tmp_path):
    conn = _db(tmp_path)
    try:
        provider = _FakeProvider(companies=[CompanyCandidate(domain="x.com", source="discover")])
        cost_policy = _cost_policy(
            discover=CostPolicyProvider(enabled=False, approved=True, cost_tier="free", paid_usage_authorized=False)
        )
        result = discover_companies(conn, "discover", provider, cost_policy)
        assert result == []
        assert provider.calls == 0
    finally:
        conn.close()


def test_discover_companies_quota_unknown_blocks(tmp_path):
    conn = _db(tmp_path)
    try:
        provider = _FakeProvider(companies=[CompanyCandidate(domain="x.com", source="discover")])
        cost_policy = _cost_policy(
            discover=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches"], quota_account="hunter",
            )
        )
        result = discover_companies(conn, "discover", provider, cost_policy)
        assert result == []
        assert provider.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "quota_unknown" and e.stage == "company_discovery" for e in errors)
    finally:
        conn.close()


def test_discover_companies_sufficient_quota_allows_call(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
        provider = _FakeProvider(companies=[CompanyCandidate(domain="x.com", source="discover")])
        cost_policy = _cost_policy(
            discover=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches"], quota_account="hunter",
            )
        )
        result = discover_companies(conn, "discover", provider, cost_policy)
        assert [c.domain for c in result] == ["x.com"]
        assert provider.calls == 1
    finally:
        conn.close()


def test_discover_companies_no_declared_quota_pools_unaffected(tmp_path):
    """Hunter Discover itself: confirmed free/unlimited, declares no
    quota_pools - the quota gate never blocks it even with zero
    observations recorded."""
    conn = _db(tmp_path)
    try:
        provider = _FakeProvider(companies=[CompanyCandidate(domain="x.com", source="discover")])
        result = discover_companies(conn, "discover", provider, _cost_policy())  # default quota_pools=[]
        assert [c.domain for c in result] == ["x.com"]
        assert provider.calls == 1
    finally:
        conn.close()
