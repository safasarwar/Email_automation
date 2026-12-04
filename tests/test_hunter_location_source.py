"""Real tests for leadgen/sourcing/hunter_location_source.py — the bridge
from a selected LocationCoverage to real, INDUSTRY-SCOPED
HunterSourceAdapters (2026-09-03: the earlier location-only builder was
removed; see that module's header comment).

Constructing these objects makes NO network call — only .fetch() does, and
nothing in this file calls that. A FakeTransport that raises on any request
is used throughout as a hard structural guarantee.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns, load_hunter_industry_mapping, load_location_coverage_config
from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider, HunterIndustryMappingConfig
from leadgen.sourcing.contact_discovery import title_tiers_from_campaigns
from leadgen.sourcing.hunter_client import HunterClient
from leadgen.sourcing.hunter_location_source import (
    build_hunter_industry_scoped_adapter,
    plan_hunter_sourcing_for_location,
)
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter
from leadgen.sourcing.location_coverage import select_next_sourcing_location
from leadgen.storage.db import connect, init_db

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


class _RaisesOnAnyRequestTransport:
    """A hard guarantee, not just an absence of a real transport: if
    anything in this file ever DID attempt a real Hunter call, this
    fails loudly rather than silently succeeding against nothing."""

    def request(self, method, url, *, params=None, json_body=None, headers=None):
        raise AssertionError(f"no real Hunter/API call is permitted in this test file (attempted {method} {url})")


def _cost_policy() -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    return CostPolicyConfig(providers=dict([
        free("hunter_discover"), free("hunter_domain_search"), free("hunter_email_finder"),
    ]))


def _client() -> HunterClient:
    return HunterClient("fake-key-never-used", _RaisesOnAnyRequestTransport())


def test_real_config_plans_one_adapter_per_mapped_industry_at_los_angeles(tmp_path):
    """Uses the REAL shipped config/location_coverage.yaml (California ->
    Los Angeles), config/campaigns.yaml and
    config/hunter_industry_mapping.yaml — proves the full production chain
    wires correctly, entirely offline."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        industry_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)
        assert location.state == "CA"
        assert location.city_or_area == "Los Angeles"

        plan = plan_hunter_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=industry_mapping,
        )

        # One adapter per unique mapped canonical industry - never one per
        # campaign, and never more than the number of unique industries.
        assert len(plan.adapters) == len(plan.sourced_scopes)
        assert len(plan.adapters) < len(campaigns) * 2
        assert plan.skipped_scopes  # the genuinely unmappable ones, reported not hidden
        assert set(plan.sourced_scopes).isdisjoint(plan.skipped_scopes)

        for adapter in plan.adapters:
            assert isinstance(adapter, HunterSourceAdapter)
            provider = adapter.config.company_discovery_provider
            assert provider.filters["headquarters_location"] == {
                "include": [{"country": "US", "state": "CA", "city": "Los Angeles"}]
            }
            # EVERY adapter is industry-scoped: no location-only search exists.
            assert provider.filters["industry"]["include"]
            assert provider.known_industry in plan.sourced_scopes
            assert provider.known_country == "United States"
    finally:
        conn.close()


def test_planning_makes_no_network_call(tmp_path):
    """Building the plan is pure object wiring — it must not, by itself,
    attempt any HTTP request. (adapter.fetch() would; nothing here calls
    it, and the transport would raise if it did.)"""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        industry_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)

        plan_hunter_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=industry_mapping,
        )
    finally:
        conn.close()


def test_adapter_filter_uses_the_configured_location_not_a_hardcoded_one(tmp_path):
    """Swap in a DIFFERENT synthetic location config (not California/Los
    Angeles) and confirm the resulting Hunter filter follows it exactly —
    proves nothing about the real state/city is hard-coded in the bridge
    module itself."""
    from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        different_config = LocationCoverageConfig(
            country="United States", starting_state="NY",
            states=[StateCoverageConfig(state="NY", cities=["Buffalo"])],
        )
        location = select_next_sourcing_location(conn, different_config)
        mapping = HunterIndustryMappingConfig(mapping={
            "Soap & Bath": ["Soap and Cleaning Product Manufacturing"],
        })

        plan = plan_hunter_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=mapping,
        )

        assert len(plan.adapters) == 1
        assert plan.adapters[0].config.company_discovery_provider.filters == {
            "headquarters_location": {"include": [{"country": "US", "state": "NY", "city": "Buffalo"}]},
            "industry": {"include": ["Soap and Cleaning Product Manufacturing"]},
        }
    finally:
        conn.close()


def test_building_an_industry_scoped_adapter_without_values_is_refused(tmp_path):
    """The one way a location-only search could sneak back in is an adapter
    built with an empty industry value list — refused loudly rather than
    silently issuing a location-only Discover call."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        with pytest.raises(ValueError, match="skipped scope"):
            build_hunter_industry_scoped_adapter(
                location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
                canonical_industry="Pet Products", hunter_industry_values=[],
            )
    finally:
        conn.close()


def test_the_removed_location_only_builder_is_really_gone():
    """Regression guard for the 2026-09-03 safety fix: the old
    location-only builders must not come back, in any form, since a caller
    finding one would reintroduce ambiguous-industry campaign sourcing."""
    import leadgen.sourcing.hunter_location_source as module

    assert not hasattr(module, "build_hunter_source_adapter_for_location")
    assert not hasattr(module, "build_hunter_source_adapters_for_location")


# =========================================================================
# 2026-09-09 production-readiness: sourcing fallback chain (Hunter Domain
# Search PRIMARY -> free/local scraper fallback, this task's §1/§2/§6)
# =========================================================================


class _FakeContactDiscoveryProvider:
    def discover(self, company_name, company_domain):
        raise AssertionError("not called in this test - only wiring is checked")


def test_no_fallback_wired_by_default_backward_compatible(tmp_path):
    """Without an explicit contact_discovery_fallback, behavior is
    UNCHANGED from before this task - Hunter Domain Search is the only
    contact-discovery step, exactly as every existing real config still
    produces today."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_hunter_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Pet Products", hunter_industry_values=["Pet Product Manufacturing"],
        )

        names = [name for name, _ in adapter.config.contact_discovery_providers]
        assert names == ["hunter_domain_search"]
    finally:
        conn.close()


def test_scraping_fallback_is_appended_after_hunter_domain_search_when_provided(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)
        fallback = _FakeContactDiscoveryProvider()

        adapter = build_hunter_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Pet Products", hunter_industry_values=["Pet Product Manufacturing"],
            contact_discovery_fallback=fallback,
        )

        providers = adapter.config.contact_discovery_providers
        assert [name for name, _ in providers] == ["hunter_domain_search", "website_team_page_scraper"]
        assert providers[1][1] is fallback  # never a copy/re-wrap - the exact injected instance
    finally:
        conn.close()


def test_plan_hunter_sourcing_for_location_propagates_the_fallback_to_every_adapter(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        industry_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)
        fallback = _FakeContactDiscoveryProvider()

        plan = plan_hunter_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=industry_mapping,
            contact_discovery_fallback=fallback,
        )

        assert plan.adapters  # at least one mapped industry in the real config
        for adapter in plan.adapters:
            names = [name for name, _ in adapter.config.contact_discovery_providers]
            assert names == ["hunter_domain_search", "website_team_page_scraper"]
    finally:
        conn.close()


def test_abstract_api_has_no_company_or_contact_discovery_capability_anywhere():
    """This task's §1 explicit instruction: Abstract must never be used for
    sourcing unless it has a REAL, implemented discovery capability. It
    does not - structural proof that no such capability exists."""
    import inspect

    from leadgen.verification import abstract_api_verify as module

    source = inspect.getsource(module)
    assert "CompanyDiscoveryProvider" not in source
    assert "ContactDiscoveryProvider" not in source
    assert "def discover" not in source
