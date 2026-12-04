"""Real tests for the 2026-09-07 "resolve the manual replenishment run's
real blockers" task — the fixes made for camp-05/06/07/08's real,
confirmed provider/configuration gaps:

  1. Candle sourcing (no code fix possible/made — regression-locks the
     real, current "genuinely unmapped everywhere enabled" finding, and
     proves the general multi-source planning MECHANISM would correctly
     include a legitimate mapping if one is ever confirmed).
  2. Contact discovery: Apify contact discovery is no longer gated behind
     an unrelated "does this industry ALSO have an Apify company mapping"
     check (leadgen/sourcing/hunter_location_source.py).
  3. Overture domain resolution: leadgen/sourcing/apify_domain_resolution.py
     ApifyDomainResolutionProvider, wired into HunterSourceAdapter's
     existing domain_resolution_provider slot.
  4. Apify "unavailable": no code fix (a confirmed real, transient
     provider-side condition) — covered by this file's zero-cost/no-repeat
     retry assertions plus the pre-existing test_company_discovery_fallback.py
     coverage of an UNAVAILABLE status falling through the chain.

No real Hunter/Apify/HTTP call anywhere in this file.
"""

from __future__ import annotations

from pathlib import Path

from leadgen.campaigns.loader import (
    load_apify_industry_mapping,
    load_campaigns,
    load_cost_policy,
    load_hunter_industry_mapping,
    load_la_naics_industry_mapping,
    load_overture_industry_mapping,
)
from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.apify_domain_resolution import ApifyDomainResolutionProvider
from leadgen.sourcing.company_discovery import CompanyCandidate, plan_industry_scoped_sourcing
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"

FIELD_MAP = {"name": "companyName", "website": "companyDomain", "source_record_id": "companyLinkedinUrl"}


class _FakeRunner:
    def __init__(self, result=None, raises=None):
        self.result = result
        self.raises = raises
        self.calls = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append({"actor_id": actor_id, "actor_input": actor_input, "max_items": max_items})
        if self.raises is not None:
            raise self.raises
        return self.result


class _RaisesIfCalled:
    def run(self, *args, **kwargs):
        raise AssertionError("Apify must not be called - the provider should have refused before this point")


def _cost_policy(*, enabled=True, quota_ok=True) -> CostPolicyConfig:
    return CostPolicyConfig(providers={
        "apify_domain_resolution": CostPolicyProvider(
            enabled=enabled, approved=enabled, cost_tier="free_budget", paid_usage_authorized=False,
            quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
        ),
    })


def _seed_quota(conn, *, used: int = 37, limit_value: int = 1000) -> None:
    """A real quota_pool observation must exist before evaluate_quota()
    allows anything through (CLAUDE.md §12B - 'never observed, never
    assume unlimited'); real production always has one because
    refresh_apify_budget_pool() runs first. Mirrors the real numbers
    observed during the 2026-09-07 manual run."""
    repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=used, limit_value=limit_value, source="test")


def _provider(conn, runner, cost_policy=None, **overrides):
    kwargs = dict(
        actor_id="pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo",
        field_map=FIELD_MAP, company_name_filter_key="companyNameIncludes", max_total_charge_usd=1.0,
    )
    kwargs.update(overrides)
    return ApifyDomainResolutionProvider(conn, cost_policy or _cost_policy(), runner, **kwargs)


# =============================================================================
# 3. ApifyDomainResolutionProvider — real domain resolved only from real evidence
# =============================================================================


def test_real_domain_is_used_when_the_actor_confirms_one(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_quota(conn)
        runner = _FakeRunner(ApifyRunResult(201, [{"companyName": "Vape Guys", "companyDomain": "https://www.vapeguys.example/"}]))
        provider = _provider(conn, runner)

        resolved = provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery"))

        assert resolved == "vapeguys.example"  # normalized: scheme/www/path stripped, never fabricated
        assert runner.calls[0]["actor_input"] == {"companyNameIncludes": ["Vape Guys"]}
        assert runner.calls[0]["max_items"] == 1  # smallest possible real call
    finally:
        conn.close()


def test_no_domain_field_in_response_returns_none_never_guessed(tmp_path):
    """The actor found a real matching record but it carries no domain at
    all - must return None, never derive one from the company name (no
    'Vape Guys' -> 'vapeguys.com' invention)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_quota(conn)
        runner = _FakeRunner(ApifyRunResult(201, [{"companyName": "Vape Guys"}]))
        provider = _provider(conn, runner)

        resolved = provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery"))

        assert resolved is None
    finally:
        conn.close()


def test_zero_items_returns_none(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_quota(conn)
        runner = _FakeRunner(ApifyRunResult(201, []))
        provider = _provider(conn, runner)

        assert provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery")) is None
    finally:
        conn.close()


def test_no_company_name_never_calls_the_provider_at_all(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_quota(conn)
        provider = _provider(conn, _RaisesIfCalled())
        assert provider.resolve(CompanyCandidate(name=None, source="overture_places_company_discovery")) is None
    finally:
        conn.close()


def test_error_item_in_response_is_skipped_not_used(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_quota(conn)
        runner = _FakeRunner(ApifyRunResult(201, [{"error": "plan limit"}]))
        provider = _provider(conn, runner)
        assert provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery")) is None
    finally:
        conn.close()


# =============================================================================
# Zero-cost enforcement
# =============================================================================


def test_blocked_by_cost_policy_never_calls_apify(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        provider = _provider(conn, _RaisesIfCalled(), cost_policy=_cost_policy(enabled=False))

        resolved = provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery"))

        assert resolved is None
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "blocked_by_cost_policy" and e.provider == "apify_domain_resolution" for e in errors)
    finally:
        conn.close()


def test_quota_exhausted_never_calls_apify(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=1000, limit_value=1000, source="test")
        provider = _provider(conn, _RaisesIfCalled())

        resolved = provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery"))

        assert resolved is None
    finally:
        conn.close()


def test_unavailable_status_returns_none_and_records_retryable_error(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_quota(conn)
        runner = _FakeRunner(ApifyRunResult(408, None))
        provider = _provider(conn, runner)

        assert provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery")) is None
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "apify_domain_resolution"]
        assert matching and matching[0].retryable is True
    finally:
        conn.close()


def test_transient_exception_is_caught_and_recorded_never_crashes(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_quota(conn)
        provider = _provider(conn, _FakeRunner(raises=ConnectionError("reset")))
        assert provider.resolve(CompanyCandidate(name="Vape Guys", source="overture_places_company_discovery")) is None
    finally:
        conn.close()


def test_required_quota_units_derived_from_max_total_charge_usd(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        provider = _provider(conn, _RaisesIfCalled(), max_total_charge_usd=0.05)
        assert provider.required_quota_units == 5
    finally:
        conn.close()


# =============================================================================
# HunterSourceAdapter integration — domain resolution feeding real contact
# discovery, without weakening any downstream gate
# =============================================================================


def test_hunter_source_adapter_uses_a_resolved_domain_to_reach_contact_discovery():
    from leadgen.sourcing.contact_discovery import ContactCandidate, ContactDiscoveryResult, TitleTierLists
    from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
    from leadgen.storage.db import connect as _connect

    conn = _connect(":memory:")
    init_db(conn)

    class _NoDomainCompanyDiscovery:
        def discover(self):
            from leadgen.sourcing.company_discovery import CompanyDiscoveryResult

            return CompanyDiscoveryResult(
                status=ProviderStatus.AVAILABLE,
                companies=[CompanyCandidate(name="Vape Guys", domain=None, source="overture_places_company_discovery")],
            )

    class _ResolvesToRealDomain:
        def resolve(self, candidate):
            assert candidate.name == "Vape Guys"
            return "vapeguys.example"

    class _ContactFound:
        def discover(self, company_name, company_domain):
            assert company_domain == "vapeguys.example"  # the RESOLVED domain, never None/guessed
            return ContactDiscoveryResult(
                status=ProviderStatus.AVAILABLE,
                candidates=[ContactCandidate(company_domain=company_domain, company_name=company_name, first_name="Sam", last_name="Buyer", job_title="Procurement Manager")],
            )

    class _NoEmailFinder:
        def find_email(self, *, first_name, last_name, company_domain):
            from leadgen.sourcing.email_discovery import EmailFinderResult

            return EmailFinderResult(status=ProviderStatus.AVAILABLE, email=None)

    cost_policy = CostPolicyConfig(providers={
        "fake_company_discovery": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "fake_contact": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "fake_email": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })

    adapter = HunterSourceAdapter(
        conn,
        HunterSourceAdapterConfig(
            company_discovery_provider_name="fake_company_discovery",
            company_discovery_provider=_NoDomainCompanyDiscovery(),
            contact_discovery_providers=[("fake_contact", _ContactFound())],
            email_finder_provider_name="fake_email",
            email_finder_provider=_NoEmailFinder(),
            tiers=TitleTierLists(),
            cost_policy=cost_policy,
            domain_resolution_provider=_ResolvesToRealDomain(),
        ),
    )

    result = adapter.fetch()

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.leads) == 1
    assert result.leads[0].company_domain == "vapeguys.example"


def test_hunter_source_adapter_skips_company_when_resolver_finds_nothing():
    from leadgen.sourcing.contact_discovery import TitleTierLists
    from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
    from leadgen.storage.db import connect as _connect

    conn = _connect(":memory:")
    init_db(conn)

    class _NoDomainCompanyDiscovery:
        def discover(self):
            from leadgen.sourcing.company_discovery import CompanyDiscoveryResult

            return CompanyDiscoveryResult(
                status=ProviderStatus.AVAILABLE,
                companies=[CompanyCandidate(name="Vape Guys", domain=None, source="overture_places_company_discovery")],
            )

    class _NeverResolves:
        def resolve(self, candidate):
            return None  # a real, legitimate "could not resolve" outcome

    class _RaisesIfContactDiscoveryReached:
        def discover(self, company_name, company_domain):
            raise AssertionError("contact discovery must never run for a company with no resolvable domain")

    cost_policy = CostPolicyConfig(providers={
        "fake_company_discovery": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "fake_contact": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })

    adapter = HunterSourceAdapter(
        conn,
        HunterSourceAdapterConfig(
            company_discovery_provider_name="fake_company_discovery",
            company_discovery_provider=_NoDomainCompanyDiscovery(),
            contact_discovery_providers=[("fake_contact", _RaisesIfContactDiscoveryReached())],
            email_finder_provider_name="fake_email",
            email_finder_provider=None,
            tiers=TitleTierLists(),
            cost_policy=cost_policy,
            domain_resolution_provider=_NeverResolves(),
        ),
    )

    result = adapter.fetch()

    assert result.status == ProviderStatus.AVAILABLE
    assert result.leads == []
    errors = repository.list_processing_errors(conn)
    assert any(e.error_type == "no_domain_available" for e in errors)


# =============================================================================
# 1. Candle sourcing — mechanism proven generically; today's real state
#    (genuinely unmapped everywhere enabled) regression-locked
# =============================================================================


def test_planning_mechanism_would_include_candles_if_a_legitimate_mapping_existed():
    """Not a claim that a real mapping exists today (it does not — see the
    next test) — proves leadgen.sourcing.company_discovery's own planning
    layer has no candle-specific special case; it treats every canonical
    industry identically, so the moment a real, evidence-backed provider
    value is confirmed, adding it to the relevant *_industry_mapping.yaml
    is a config-only change (no code change needed)."""
    campaigns = [
        c for c in load_campaigns(CONFIG_DIR / "campaigns.yaml")[1] if c.campaign_id == "camp-07"
    ]
    hypothetical_mapping = {"Candles & Home Fragrance": ["Some Confirmed Real Taxonomy Value"]}

    plan = plan_industry_scoped_sourcing(campaigns, hypothetical_mapping)

    assert plan.mapped == [("Candles & Home Fragrance", ["Some Confirmed Real Taxonomy Value"])]
    assert plan.unmapped == []


def test_candles_are_genuinely_unmapped_today_across_hunter_apify_la():
    """Regression-lock of the real, investigated 2026-09-07 finding for
    Hunter/Apify/LA open data: none of these three have a confirmed, non-
    catch-all mapping for 'Candles & Home Fragrance' - camp-07's only
    industry. If this ever starts failing, someone added a real mapping -
    update this test, don't just delete it.

    2026-09-08 UPDATE: Overture is NO LONGER in this list — 'candle_store'
    was re-added to config/overture_industry_mapping.yaml (a real,
    previously-confirmed category value, excluded before only because ONE
    real query scoped to Los Angeles returned zero rows — a geographic
    finding, not a taxonomy one; see tests/test_company_discovery_multi_
    source.py's test_real_overture_mapping_loads_the_five_confirmed_
    categories for that real assertion)."""
    hunter = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
    apify = load_apify_industry_mapping(CONFIG_DIR / "apify_industry_mapping.yaml")
    la = load_la_naics_industry_mapping(CONFIG_DIR / "la_naics_industry_mapping.yaml")

    assert "Candles & Home Fragrance" not in hunter.mapping
    assert "Candles & Home Fragrance" not in apify.mapping
    assert "Candles & Home Fragrance" not in la.mapping


def test_osm_activation_for_candles_was_a_real_explicit_human_decision():
    """UPDATED 2026-09-07 (later same day): OSM's own mapping DOES have a
    real 'candles' shop tag - at the time this test was first written,
    camp-07 stayed blocked because OSM was globally disabled in
    cost_policy.yaml (a prior, real, evidence-based B2B-suitability
    finding). The user has since explicitly authorized activating OSM for
    this one industry (see tests/test_camp05_06_07_08_activation.py for
    the full activation + scoping coverage) - this test now locks in THAT
    decision instead, and confirms it was never silently made by pipeline
    code on its own (paid_usage_authorized stays false regardless)."""
    cost_policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")
    osm = cost_policy.providers.get("osm_overpass_company_discovery")
    assert osm is not None
    assert osm.enabled is True  # explicit human authorization, not this fix's own decision
    assert osm.paid_usage_authorized is False  # zero-cost rule stays absolute regardless
