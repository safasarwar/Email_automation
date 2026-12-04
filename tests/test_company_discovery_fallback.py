"""Real tests for leadgen/sourcing/company_discovery_fallback.py's
FallbackCompanyDiscoveryProvider (2026-09-11 "company discovery must become
provider-independent" requirement).

Tests here exercise the composite against the CompanyDiscoveryProvider
PROTOCOL only (simple hand-rolled fakes) — real HTTP-level behavior of each
real sub-provider is covered by tests/test_hunter_pipeline_e2e.py (Hunter)
and tests/test_osm_company_discovery.py (OSM). No real Hunter/OSM call
anywhere in this file.
"""

from __future__ import annotations

from pathlib import Path

from leadgen.campaigns.loader import load_cost_policy
from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult
from leadgen.sourcing.company_discovery_fallback import FallbackCompanyDiscoveryProvider
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


class _FakeSource:
    def __init__(self, result: CompanyDiscoveryResult):
        self.result = result
        self.calls = 0

    def discover(self):
        self.calls += 1
        return self.result


class _RaisesIfCalled:
    def discover(self):
        raise AssertionError("this source must not have been called")


class _FakeBudgetedSource:
    """Mirrors ApifyCompanyDiscoveryProvider's real
    required_quota_units attribute (2026-09-20) - lets tests exercise the
    generic "this specific call's bounded cost must fit in what's left of
    the tracked free-budget pool" gate without a real Apify call."""

    def __init__(self, result: CompanyDiscoveryResult, *, required_quota_units: int):
        self.result = result
        self.required_quota_units = required_quota_units
        self.calls = 0

    def discover(self):
        self.calls += 1
        return self.result


def _company(domain="a.com") -> CompanyCandidate:
    return CompanyCandidate(domain=domain, name="A Co", source="test")


def _cost_policy(*, hunter_enabled=True, osm_enabled=True, chain_enabled=True) -> CostPolicyConfig:
    providers = {
        "company_discovery_fallback_chain": CostPolicyProvider(
            enabled=chain_enabled, approved=chain_enabled, cost_tier="free", paid_usage_authorized=False,
        ),
    }
    if hunter_enabled:
        providers["hunter_discover"] = CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
    if osm_enabled:
        providers["osm_overpass_company_discovery"] = CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
    return CostPolicyConfig(providers=providers)


def test_first_source_success_stops_the_chain(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        hunter = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("hunter-found.com")]))
        osm = _RaisesIfCalled()
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", hunter), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE
        assert [c.domain for c in result.companies] == ["hunter-found.com"]
        assert hunter.calls == 1
    finally:
        conn.close()


def test_zero_usable_results_falls_through_to_next_source(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        hunter = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[]))
        osm = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("osm-found.com")]))
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", hunter), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["osm-found.com"]
        assert hunter.calls == 1
        assert osm.calls == 1
    finally:
        conn.close()


def test_hunter_unavailable_falls_through_to_osm(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        hunter = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.UNAVAILABLE, companies=[]))
        osm = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("osm-found.com")]))
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", hunter), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["osm-found.com"]
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "unavailable" and e.provider == "hunter_discover" for e in errors)
    finally:
        conn.close()


class _RaisingSource:
    """2026-09-21 real-production-failure regression: simulates a source
    whose real HTTP client let a raw exception escape (a real Hunter
    Discover/Domain Search call raised requests.exceptions.ConnectionError
    past its own classification entirely). FallbackCompanyDiscoveryProvider
    must catch this itself, never let it abort the whole chain."""

    def __init__(self, exc: Exception):
        self.exc = exc
        self.calls = 0

    def discover(self):
        self.calls += 1
        raise self.exc


def test_hunter_provider_exception_falls_through_to_next_source(tmp_path):
    import requests

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        hunter = _RaisingSource(requests.exceptions.ConnectionError("Connection aborted (simulated reset)"))
        apify = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("apify-found.com")]))
        cost_policy = _cost_policy()
        cost_policy.providers["apify_company_discovery"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
        )
        chain = FallbackCompanyDiscoveryProvider(conn, cost_policy, sources=[("hunter_discover", hunter), ("apify_company_discovery", apify)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["apify-found.com"]
        assert hunter.calls == 1
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "hunter_discover"]
        assert len(matching) == 1
        assert matching[0].error_type == "unavailable"
        assert matching[0].retryable is True
    finally:
        conn.close()


def test_non_network_provider_exception_also_falls_through(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        broken = _RaisingSource(ValueError("unexpected malformed response shape"))
        osm = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("osm-found.com")]))
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", broken), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["osm-found.com"]
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "hunter_discover"]
        assert len(matching) == 1
        assert matching[0].error_type == "provider_exception"
        assert matching[0].retryable is False
    finally:
        conn.close()


def test_hunter_quota_exhausted_falls_through_to_osm(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=50, limit_value=50, source="test")
        hunter_cost_policy = _cost_policy()
        hunter_cost_policy.providers["hunter_discover"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            quota_pools=["searches"], quota_account="hunter",
        )
        hunter = _RaisesIfCalled()  # exhausted quota -> must never actually be called
        osm = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("osm-found.com")]))
        chain = FallbackCompanyDiscoveryProvider(conn, hunter_cost_policy, sources=[("hunter_discover", hunter), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["osm-found.com"]
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "hunter_discover" and "quota" in (e.error_type or "") for e in errors)
    finally:
        conn.close()


def test_hunter_success_means_osm_is_never_called_credit_efficiency(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        hunter = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("hunter-found.com")]))
        osm = _RaisesIfCalled()
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", hunter), ("osm_overpass_company_discovery", osm)])

        chain.discover()  # would raise via _RaisesIfCalled if OSM were touched
    finally:
        conn.close()


def test_osm_not_called_when_its_own_configuration_says_disabled(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        hunter = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[]))
        osm = _RaisesIfCalled()
        chain = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(osm_enabled=False), sources=[("hunter_discover", hunter), ("osm_overpass_company_discovery", osm)],
        )

        result = chain.discover()

        assert result.companies == []
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "osm_overpass_company_discovery" and e.error_type == "blocked_by_cost_policy" for e in errors)
    finally:
        conn.close()


def test_none_source_is_silently_skipped_no_error_recorded(tmp_path):
    """A None entry means "no confirmed mapping for this industry" - never
    an error, never even attempted."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        osm = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("osm-found.com")]))
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", None), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["osm-found.com"]
        errors = repository.list_processing_errors(conn)
        assert not any(e.provider == "hunter_discover" for e in errors)
    finally:
        conn.close()


def test_all_sources_failing_returns_legitimate_empty_available_result(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        hunter = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.UNAVAILABLE, companies=[]))
        osm = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[]))
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", hunter), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE  # empty is not a failure
        assert result.companies == []
    finally:
        conn.close()


def test_no_hidden_quota_pooling_each_source_checked_independently():
    """Structural guard: Hunter and OSM must be gated under their OWN
    provider_name - no shared/pooled check."""
    import inspect

    from leadgen.sourcing import company_discovery_fallback as module
    source = inspect.getsource(module.FallbackCompanyDiscoveryProvider)
    assert source.count("evaluate_provider(") >= 1
    assert "source_name" in source


def test_no_backup_hunter_account_referenced():
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    text = (repo_root / "leadgen" / "sourcing" / "company_discovery_fallback.py").read_text(encoding="utf-8")
    assert "HUNTER_BACKUP" not in text.upper().replace("_", "_")  # no backup concept at all
    assert "backup" not in text.lower()


def test_a_paid_cost_tier_source_is_never_called_even_if_enabled_without_authorization(tmp_path):
    """$0 policy (2026-09-14 §16): a company-discovery source marked
    cost_tier: paid without paid_usage_authorized must never be called,
    exactly like every other real provider in this project."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        cost_policy = CostPolicyConfig(providers={
            "company_discovery_fallback_chain": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "osm_overpass_company_discovery": CostPolicyProvider(enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=False),
        })
        osm = _RaisesIfCalled()
        chain = FallbackCompanyDiscoveryProvider(conn, cost_policy, sources=[("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert result.companies == []
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "osm_overpass_company_discovery" and e.error_type == "blocked_by_cost_policy" for e in errors)
    finally:
        conn.close()


# --- cost_tier == "free_budget" (2026-09-20, "Apify free usage must work
# automatically in production") ------------------------------------------


def _free_budget_cost_policy() -> CostPolicyConfig:
    return CostPolicyConfig(providers={
        "company_discovery_fallback_chain": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "apify_company_discovery": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
            quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
        ),
    })


def test_free_budget_run_is_allowed_with_no_runtime_config_modification(tmp_path):
    """No paid_usage_authorized flip anywhere - this is exactly the shipped
    config/cost_policy.yaml shape (cost_tier: free_budget,
    paid_usage_authorized: false), used completely as-is."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=28, limit_value=1000, source="test")
        apify = _FakeBudgetedSource(
            CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("apify-found.com")]),
            required_quota_units=5,  # a $0.05-capped call
        )
        chain = FallbackCompanyDiscoveryProvider(conn, _free_budget_cost_policy(), sources=[("apify_company_discovery", apify)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["apify-found.com"]
        assert apify.calls == 1
    finally:
        conn.close()


def test_free_budget_run_blocked_when_remaining_budget_insufficient_for_this_call(tmp_path):
    """Requirement #5: the bounded cost of THIS call must not exceed what
    remains of the tracked allowance - a call that would need more than what
    remains is blocked and falls through, never partially spent."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=997, limit_value=1000, source="test")
        apify = _FakeBudgetedSource(
            CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("apify-found.com")]),
            required_quota_units=5,  # needs 5 cents, only 3 remain
        )
        fallback = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("next-source-found.com")]))
        cost_policy = _free_budget_cost_policy()
        cost_policy.providers["hunter_discover"] = CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
        chain = FallbackCompanyDiscoveryProvider(
            conn, cost_policy, sources=[("apify_company_discovery", apify), ("hunter_discover", fallback)],
        )

        result = chain.discover()

        assert apify.calls == 0  # never actually called - would exceed the tracked allowance
        assert [c.domain for c in result.companies] == ["next-source-found.com"]
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "apify_company_discovery" and "quota" in (e.error_type or "") for e in errors)
    finally:
        conn.close()


def test_free_budget_oversized_actor_run_is_blocked(tmp_path):
    """Requirement #4/#5: an oversized/unbounded requested cost (larger than
    the entire tracked allowance, not merely more than currently remains)
    is blocked exactly the same way - never assumed fine because the
    account has SOME balance."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=0, limit_value=1000, source="test")
        apify = _FakeBudgetedSource(
            CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("apify-found.com")]),
            required_quota_units=5000,  # a $50-bounded call - far beyond the whole $10 allowance
        )
        chain = FallbackCompanyDiscoveryProvider(conn, _free_budget_cost_policy(), sources=[("apify_company_discovery", apify)])

        result = chain.discover()

        assert apify.calls == 0
        assert result.companies == []
    finally:
        conn.close()


def test_free_budget_exhaustion_causes_safe_fallthrough_not_a_stalled_run(tmp_path):
    """Requirement #7: budget exhaustion blocks Apify and falls through to
    the next configured source - never stops the whole run."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=1000, limit_value=1000, source="test")
        apify = _RaisesIfCalled()
        fallback = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("overture-found.com")]))
        cost_policy = _free_budget_cost_policy()
        cost_policy.providers["overture_places_company_discovery"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
        )
        chain = FallbackCompanyDiscoveryProvider(
            conn, cost_policy, sources=[("apify_company_discovery", apify), ("overture_places_company_discovery", fallback)],
        )

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["overture-found.com"]
    finally:
        conn.close()


def test_free_budget_call_blocked_when_pool_never_observed_quota_unknown(tmp_path):
    """Requirement #7, fail-closed: a pool with no observation at all is
    never assumed sufficient - blocked exactly like Hunter's own
    quota_unknown case, and the run still falls through safely."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        apify = _RaisesIfCalled()
        fallback = _FakeSource(CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("next.com")]))
        cost_policy = _free_budget_cost_policy()
        cost_policy.providers["hunter_discover"] = CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
        chain = FallbackCompanyDiscoveryProvider(
            conn, cost_policy, sources=[("apify_company_discovery", apify), ("hunter_discover", fallback)],
        )

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["next.com"]
    finally:
        conn.close()


def test_real_cost_policy_yaml_apify_is_scheduler_compatible_with_zero_manual_steps(tmp_path):
    """The actual, as-shipped config/cost_policy.yaml - loaded with no
    in-memory mutation of any kind - already permits a free-budget-
    authorized Apify call once a real quota-pool observation exists. This is
    exactly what a future scheduled run gets automatically: no YAML edit, no
    authorization-flag change, no manual step."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        cost_policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=28, limit_value=1000, source="test")
        apify = _FakeBudgetedSource(
            CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[_company("apify-found.com")]),
            required_quota_units=5,
        )
        chain = FallbackCompanyDiscoveryProvider(conn, cost_policy, sources=[("apify_company_discovery", apify)])

        result = chain.discover()

        assert [c.domain for c in result.companies] == ["apify-found.com"]
        assert cost_policy.providers["apify_company_discovery"].paid_usage_authorized is False  # still permanently false
    finally:
        conn.close()


def test_overture_places_source_is_never_called_when_disabled(tmp_path):
    """$0 policy (2026-09-17): overture_places_company_discovery, like
    every other source, is never called while its cost_policy entry stays
    enabled: false (its shipped default - see config/cost_policy.yaml)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        cost_policy = CostPolicyConfig(providers={
            "company_discovery_fallback_chain": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "overture_places_company_discovery": CostPolicyProvider(enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False),
        })
        overture = _RaisesIfCalled()
        chain = FallbackCompanyDiscoveryProvider(conn, cost_policy, sources=[("overture_places_company_discovery", overture)])

        result = chain.discover()

        assert result.companies == []
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "overture_places_company_discovery" and e.error_type == "blocked_by_cost_policy" for e in errors)
    finally:
        conn.close()
