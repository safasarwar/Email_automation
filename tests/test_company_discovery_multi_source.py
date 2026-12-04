"""Real tests for the 2026-09-11 "company discovery must become
provider-independent" multi-source planning layer:
  - leadgen.sourcing.company_discovery.combine_industry_sourcing_plans()
  - config/osm_industry_mapping.yaml (real config, loaded and validated)
  - leadgen.sourcing.hunter_location_source's NEW fallback-aware functions,
    proven not to change the OLD Hunter-only functions' behavior at all.

No real Hunter/OSM/HTTP call anywhere in this file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.loader import (
    load_campaigns,
    load_hunter_industry_mapping,
    load_location_coverage_config,
    load_osm_industry_mapping,
)
from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.sourcing.company_discovery import (
    IndustrySourcingPlan,
    combine_industry_sourcing_plans,
    plan_industry_scoped_sourcing,
)
from leadgen.sourcing.hunter_client import HunterClient
from leadgen.sourcing.hunter_location_source import (
    build_fallback_aware_industry_scoped_adapter,
    build_hunter_industry_scoped_adapter,
    plan_fallback_aware_sourcing_for_location,
    plan_hunter_sourcing_for_location,
)
from leadgen.sourcing.location_coverage import select_next_sourcing_location
from leadgen.sourcing.contact_discovery import title_tiers_from_campaigns
from leadgen.storage.db import connect, init_db

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


class _RaisesOnAnyRequestTransport:
    def request(self, *args, **kwargs):
        raise AssertionError("no real Hunter/OSM/HTTP call is permitted in this test file")


def _client() -> HunterClient:
    return HunterClient("fake-key-never-used", _RaisesOnAnyRequestTransport())


def _cost_policy():
    from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider

    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    return CostPolicyConfig(providers=dict([
        free("hunter_discover"), free("hunter_domain_search"), free("hunter_email_finder"),
        free("osm_overpass_company_discovery"), free("company_discovery_fallback_chain"),
    ]))


def _campaign(campaign_id: str, industries: list[str]) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=industries, geography_in=["United States"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


# =============================================================================
# combine_industry_sourcing_plans()
# =============================================================================


def test_industry_mapped_by_either_source_is_sourced_union_not_intersection():
    hunter_plan = IndustrySourcingPlan(mapped=[("Soap & Bath", ["Soap and Cleaning Product Manufacturing"])], unmapped=["Vape & E-Cigarette", "Gifts"])
    osm_plan = IndustrySourcingPlan(mapped=[("Vape & E-Cigarette", ["e-cigarette"])], unmapped=["Soap & Bath", "Gifts"])

    combined = combine_industry_sourcing_plans(hunter_plan, osm_plan)

    assert set(combined.sourced_scopes) == {"Soap & Bath", "Vape & E-Cigarette"}
    assert combined.unmapped == ["Gifts"]  # neither source mapped it


def test_industry_unmapped_by_every_source_stays_unmapped():
    hunter_plan = IndustrySourcingPlan(mapped=[], unmapped=["CBD & Wellness"])
    osm_plan = IndustrySourcingPlan(mapped=[], unmapped=["CBD & Wellness"])

    combined = combine_industry_sourcing_plans(hunter_plan, osm_plan)

    assert combined.mapped == []
    assert combined.unmapped == ["CBD & Wellness"]


def test_mapped_by_both_sources_appears_only_once_first_plan_wins_values():
    hunter_plan = IndustrySourcingPlan(mapped=[("Cosmetics & Beauty", ["Cosmetics"])], unmapped=[])
    osm_plan = IndustrySourcingPlan(mapped=[("Cosmetics & Beauty", ["cosmetics"])], unmapped=[])

    combined = combine_industry_sourcing_plans(hunter_plan, osm_plan)

    assert combined.sourced_scopes == ["Cosmetics & Beauty"]  # deduplicated, not listed twice
    assert combined.mapped == [("Cosmetics & Beauty", ["Cosmetics"])]  # first (Hunter) plan's values kept


def test_source_count_agnostic_works_with_three_plans():
    p1 = IndustrySourcingPlan(mapped=[], unmapped=["A", "B", "C"])
    p2 = IndustrySourcingPlan(mapped=[("A", ["x"])], unmapped=["B", "C"])
    p3 = IndustrySourcingPlan(mapped=[("B", ["y"])], unmapped=["A", "C"])

    combined = combine_industry_sourcing_plans(p1, p2, p3)

    assert set(combined.sourced_scopes) == {"A", "B"}
    assert combined.unmapped == ["C"]


def test_single_plan_behaves_identically_to_that_plan_alone():
    plan = IndustrySourcingPlan(mapped=[("A", ["x"])], unmapped=["B"])
    combined = combine_industry_sourcing_plans(plan)
    assert combined.mapped == plan.mapped
    assert combined.unmapped == plan.unmapped


def test_requires_at_least_one_plan():
    with pytest.raises(ValueError):
        combine_industry_sourcing_plans()


# =============================================================================
# Real config/osm_industry_mapping.yaml
# =============================================================================


def test_real_osm_mapping_loads_and_covers_the_confirmed_industries():
    config = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")

    assert config.mapping["Vape & E-Cigarette"] == ["e-cigarette"]
    assert config.mapping["Candles & Home Fragrance"] == ["candles"]
    assert config.mapping["Pet Products"] == ["pet"]
    assert config.mapping["Toys & Games"] == ["toys"]
    assert config.mapping["Gifts"] == ["gift"]
    assert config.mapping["Stationery"] == ["stationery"]
    assert config.mapping["Cannabis / Pre-Roll"] == ["cannabis"]


def test_real_osm_mapping_deliberately_excludes_non_shop_industries():
    """CBD & Wellness / Industrial Products / Seasonal Products /
    Subscription Products have no confirmed OSM shop tag - must stay
    genuinely absent from the mapping, never guessed."""
    config = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")

    for industry in ["CBD & Wellness", "Industrial Products", "Seasonal Products", "Subscription Products"]:
        assert industry not in config.mapping


def test_real_config_combined_plan_covers_7_more_industries_than_hunter_alone():
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
    osm_mapping = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")

    hunter_plan = plan_industry_scoped_sourcing(campaigns, hunter_mapping.mapping)
    osm_plan = plan_industry_scoped_sourcing(campaigns, osm_mapping.mapping)
    combined = combine_industry_sourcing_plans(hunter_plan, osm_plan)

    # Hunter alone: 13 mapped, 11 unmapped (see Docs/sourcing/hunter_industry_mapping_audit.md).
    assert len(hunter_plan.mapped) == 13
    assert len(hunter_plan.unmapped) == 11

    # Combined: 7 of the 11 previously-unmapped now sourced via OSM; 4 remain genuinely unsourceable.
    assert len(combined.mapped) == 20
    assert combined.unmapped == ["CBD & Wellness", "Industrial Products", "Seasonal Products", "Subscription Products"]


# =============================================================================
# hunter_location_source.py new functions - backward compatibility + wiring
# =============================================================================


def test_old_hunter_only_function_completely_unaffected_by_the_new_addition(tmp_path):
    """plan_hunter_sourcing_for_location() (pre-2026-09-11) must produce the
    EXACT same result as before - zero behavior change."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)

        plan = plan_hunter_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=hunter_mapping,
        )

        assert len(plan.adapters) == 13
        assert len(plan.skipped_scopes) == 11
        for adapter in plan.adapters:
            # Still a bare HunterDiscoverProvider, not wrapped in the new composite.
            assert adapter.config.company_discovery_provider_name == "hunter_discover"
    finally:
        conn.close()


def test_fallback_aware_function_covers_more_industries_than_hunter_only(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        osm_mapping = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)

        plan = plan_fallback_aware_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, hunter_industry_mapping=hunter_mapping,
            osm_industry_mapping=osm_mapping, osm_transport=_RaisesOnAnyRequestTransport(),
        )

        assert len(plan.adapters) == 20  # 13 Hunter + 7 newly OSM-covered
        assert plan.skipped_scopes == ["CBD & Wellness", "Industrial Products", "Seasonal Products", "Subscription Products"]
        for adapter in plan.adapters:
            assert adapter.config.company_discovery_provider_name == "company_discovery_fallback_chain"
    finally:
        conn.close()


def test_fallback_aware_function_without_osm_inputs_behaves_like_hunter_only(tmp_path):
    """Omitting osm_industry_mapping/osm_transport (the default) must cover
    the SAME industries as Hunter-only planning - only the wrapping differs."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)

        plan = plan_fallback_aware_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, hunter_industry_mapping=hunter_mapping,
        )

        assert len(plan.adapters) == 13
        assert len(plan.skipped_scopes) == 11
    finally:
        conn.close()


def test_building_a_fallback_aware_adapter_with_neither_source_mapped_is_refused(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        with pytest.raises(ValueError, match="relevant_but_currently_unsourceable"):
            build_fallback_aware_industry_scoped_adapter(
                location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
                canonical_industry="CBD & Wellness", hunter_industry_values=None,
                osm_shop_tags=None, osm_transport=None,
            )
    finally:
        conn.close()


def test_osm_only_industry_still_uses_the_same_contact_discovery_chain(tmp_path):
    """A canonical industry OSM covers but Hunter does not (e.g. Vape) still
    uses Hunter Domain Search for CONTACT discovery - company-discovery
    fallback sources never replace the existing contact-discovery
    architecture (this task's §8)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Vape & E-Cigarette", hunter_industry_values=None,
            osm_shop_tags=["e-cigarette"], osm_transport=_RaisesOnAnyRequestTransport(),
        )

        names = [name for name, _ in adapter.config.contact_discovery_providers]
        assert names == ["hunter_domain_search"]
    finally:
        conn.close()


# =============================================================================
# 2026-09-14 "config-driven source priority" addition
# =============================================================================


def test_real_company_discovery_sources_config_loads_hunter_first():
    from leadgen.campaigns.loader import load_company_discovery_source_priority

    priority = load_company_discovery_source_priority(CONFIG_DIR / "company_discovery_sources.yaml")

    # 2026-09-07: osm_overpass_company_discovery re-added, LAST (explicit
    # human authorization - see config/company_discovery_sources.yaml's own
    # header comment) - real usage stays scoped to ONLY "Candles & Home
    # Fragrance" at the wiring layer, not by this ordering alone.
    assert priority == [
        "hunter_discover", "apify_company_discovery", "overture_places_company_discovery",
        "la_open_data_company_discovery", "osm_overpass_company_discovery",
    ]


def test_source_priority_order_is_config_driven_not_hardcoded(tmp_path):
    """Reversing the configured priority order actually changes which
    source's company_discovery_provider ends up first in the composed
    chain - proves the order comes from the passed-in list, not a
    hard-coded Hunter-then-OSM assumption in the Python."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        # A canonical industry BOTH sources happen to map, purely for this
        # test (real config today has no overlap - see
        # test_real_config_combined_plan_covers_7_more_industries_than_hunter_alone).
        adapter_default_order = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Vape & E-Cigarette",
            hunter_industry_values=["Tobacco"], osm_shop_tags=["e-cigarette"],
            osm_transport=_RaisesOnAnyRequestTransport(),
            source_priority=["hunter_discover", "osm_overpass_company_discovery"],
        )
        adapter_reversed_order = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Vape & E-Cigarette",
            hunter_industry_values=["Tobacco"], osm_shop_tags=["e-cigarette"],
            osm_transport=_RaisesOnAnyRequestTransport(),
            source_priority=["osm_overpass_company_discovery", "hunter_discover"],
        )

        default_sources = adapter_default_order.config.company_discovery_provider.sources
        reversed_sources = adapter_reversed_order.config.company_discovery_provider.sources

        assert [name for name, _ in default_sources] == ["hunter_discover", "osm_overpass_company_discovery"]
        assert [name for name, _ in reversed_sources] == ["osm_overpass_company_discovery", "hunter_discover"]
    finally:
        conn.close()


def test_unknown_source_name_in_priority_is_silently_skipped_not_invented(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Vape & E-Cigarette", hunter_industry_values=None,
            osm_shop_tags=["e-cigarette"], osm_transport=_RaisesOnAnyRequestTransport(),
            source_priority=["some_future_source_not_yet_implemented", "osm_overpass_company_discovery"],
        )

        names = [name for name, _ in adapter.config.company_discovery_provider.sources]
        assert names == ["osm_overpass_company_discovery"]  # the unknown name never appears, never crashes
    finally:
        conn.close()


def test_omitting_source_priority_falls_back_to_the_documented_default(tmp_path):
    from leadgen.sourcing.hunter_location_source import DEFAULT_SOURCE_PRIORITY

    assert DEFAULT_SOURCE_PRIORITY == [
        "hunter_discover", "apify_company_discovery", "overture_places_company_discovery", "la_open_data_company_discovery",
    ]


# =============================================================================
# 2026-09-16 "genuinely solve the Hunter operational dependency" addition —
# the LA open-data source as a genuine THIRD company-discovery source.
# =============================================================================


def test_real_la_naics_mapping_loads_only_the_two_specific_industries():
    from leadgen.campaigns.loader import load_la_naics_industry_mapping

    config = load_la_naics_industry_mapping(CONFIG_DIR / "la_naics_industry_mapping.yaml")

    assert config.mapping["Toys & Games"] == ["339930"]
    assert config.mapping["Stationery"] == ["322230"]
    # Deliberately NOT mapped: no specific/dedicated NAICS code exists for
    # these industries without resorting to a broad catch-all code.
    for industry in [
        "Candles & Home Fragrance", "Vape & E-Cigarette", "CBD & Wellness", "Cannabis / Pre-Roll",
        "Pet Products", "Industrial Products", "Gifts", "Seasonal Products", "Subscription Products",
    ]:
        assert industry not in config.mapping


def test_la_open_data_adds_no_new_scope_coverage_but_improves_two_industries(tmp_path):
    """Toys & Games and Stationery are already OSM-mapped (confirmed
    B2B-unsuitable there) - LA open data covers the SAME two, not new
    scopes, so the combined mapped count stays 20, not 22. This is a
    genuine, honestly-reported finding, not a coverage gap."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
    osm_mapping = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")
    from leadgen.campaigns.loader import load_la_naics_industry_mapping
    la_mapping = load_la_naics_industry_mapping(CONFIG_DIR / "la_naics_industry_mapping.yaml")

    hunter_plan = plan_industry_scoped_sourcing(campaigns, hunter_mapping.mapping)
    osm_plan = plan_industry_scoped_sourcing(campaigns, osm_mapping.mapping)
    la_plan = plan_industry_scoped_sourcing(campaigns, la_mapping.mapping)
    combined = combine_industry_sourcing_plans(hunter_plan, osm_plan, la_plan)

    assert len(combined.mapped) == 20
    assert combined.unmapped == ["CBD & Wellness", "Industrial Products", "Seasonal Products", "Subscription Products"]


def test_fallback_aware_function_accepts_la_mapping_and_transport(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        osm_mapping = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")
        from leadgen.campaigns.loader import load_la_naics_industry_mapping
        la_mapping = load_la_naics_industry_mapping(CONFIG_DIR / "la_naics_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)

        plan = plan_fallback_aware_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, hunter_industry_mapping=hunter_mapping,
            osm_industry_mapping=osm_mapping, osm_transport=_RaisesOnAnyRequestTransport(),
            la_industry_mapping=la_mapping, la_transport=_RaisesOnAnyRequestTransport(),
        )

        # Still 20 - LA covers the same two industries OSM already covers,
        # not new ones (see test_la_open_data_adds_no_new_scope_coverage_...).
        assert len(plan.adapters) == 20
        assert plan.skipped_scopes == ["CBD & Wellness", "Industrial Products", "Seasonal Products", "Subscription Products"]
    finally:
        conn.close()


def test_la_provider_registered_in_composed_chain_when_priority_includes_it(tmp_path):
    """The LA provider actually appears in the composed
    FallbackCompanyDiscoveryProvider's sources (as a real, non-None
    provider object) when its priority entry is present and it has a real
    mapping/transport for this industry. Hunter still appears in the
    sources list too (unmapped sources are represented as a (name, None)
    pair, skipped internally by FallbackCompanyDiscoveryProvider itself -
    same convention proven by test_none_source_is_silently_skipped_no_error_recorded
    in tests/test_company_discovery_fallback.py), so this checks the
    NON-None providers specifically, not the raw name list."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Toys & Games", hunter_industry_values=None,
            osm_shop_tags=["toys"], osm_transport=_RaisesOnAnyRequestTransport(),
            la_naics_codes=["339930"], la_transport=_RaisesOnAnyRequestTransport(),
            source_priority=["hunter_discover", "osm_overpass_company_discovery", "la_open_data_company_discovery"],
        )

        sources = adapter.config.company_discovery_provider.sources
        names_with_real_providers = [name for name, provider in sources if provider is not None]
        assert names_with_real_providers == ["osm_overpass_company_discovery", "la_open_data_company_discovery"]
        hunter_entry = next(provider for name, provider in sources if name == "hunter_discover")
        assert hunter_entry is None  # unmapped for this industry - present but inert, never invented
    finally:
        conn.close()


def test_building_adapter_with_only_la_mapped_still_works(tmp_path):
    """Neither Hunter nor OSM map an industry, but LA open data does - the
    adapter must still build (not refuse), same "at least one source"
    discipline as the existing Hunter/OSM-only checks."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Stationery", hunter_industry_values=None,
            osm_shop_tags=None, osm_transport=None,
            la_naics_codes=["322230"], la_transport=_RaisesOnAnyRequestTransport(),
        )

        sources = adapter.config.company_discovery_provider.sources
        names_with_real_providers = [name for name, provider in sources if provider is not None]
        assert names_with_real_providers == ["la_open_data_company_discovery"]
    finally:
        conn.close()


# =============================================================================
# 2026-09-17 "make Hunter a preferred, not required, company-discovery
# source" addition — Overture Places as a genuine FOURTH company-discovery
# source, positioned Hunter -> Overture -> LA open data.
# =============================================================================

LA_BBOX = (-118.2650, 34.0350, -118.2350, 34.0600)


def test_real_overture_mapping_loads_the_five_confirmed_categories():
    """2026-09-08 'USA-wide campaign-demand-driven sourcing' task:
    'Candles & Home Fragrance' -> 'candle_store' re-added - a real,
    previously-confirmed Overture category value excluded only because
    ONE real query scoped to Los Angeles returned zero rows (a geographic
    finding, not a taxonomy-validity one) - see the config file's own
    comment for the full reasoning."""
    from leadgen.campaigns.loader import load_overture_industry_mapping

    config = load_overture_industry_mapping(CONFIG_DIR / "overture_industry_mapping.yaml")

    assert config.mapping["Toys & Games"] == ["toy_store"]
    # 2026-10-23: release 2026-10-21.0 removed e_cigarette_store; vape shops
    # are now smoke_and_vape_store (mixed with cigar shops) and tobacco_shop
    # is mixed too - both industries therefore REQUIRE the place's own
    # name/website evidence (see the config file's comment).
    assert config.mapping["Vape & E-Cigarette"] == ["e_cigarette_store", "smoke_and_vape_store"]
    assert config.mapping["Tobacco & Smoking"] == ["tobacco_shop"]
    assert set(config.require_name_evidence) == {"Vape & E-Cigarette", "Tobacco & Smoking"}
    assert config.mapping["Pet Products"] == ["pet_store"]
    assert config.mapping["Gifts"] == ["gift_shop"]
    assert config.mapping["Candles & Home Fragrance"] == ["candle_store"]
    for industry in [
        "CBD & Wellness", "Cannabis / Pre-Roll",
        "Industrial Products", "Stationery", "Seasonal Products", "Subscription Products",
    ]:
        assert industry not in config.mapping


def test_real_overture_geography_bbox_loads_los_angeles():
    from leadgen.campaigns.loader import load_overture_geography_bbox

    config = load_overture_geography_bbox(CONFIG_DIR / "overture_geography_bbox.yaml")

    assert config.bbox["Los Angeles"] == (-118.6681798, 33.6595410, -118.1552983, 34.3373060)


def test_default_source_priority_places_overture_between_hunter_and_la():
    from leadgen.sourcing.hunter_location_source import DEFAULT_SOURCE_PRIORITY

    assert DEFAULT_SOURCE_PRIORITY == [
        "hunter_discover", "apify_company_discovery", "overture_places_company_discovery", "la_open_data_company_discovery",
    ]


def test_overture_provider_registered_when_categories_and_bbox_both_given(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Toys & Games", hunter_industry_values=None,
            osm_shop_tags=None, osm_transport=None,
            overture_categories=["toy_store"], overture_bbox=LA_BBOX,
            overture_transport=_RaisesOnAnyRequestTransport(),
        )

        sources = adapter.config.company_discovery_provider.sources
        names_with_real_providers = [name for name, provider in sources if provider is not None]
        assert names_with_real_providers == ["overture_places_company_discovery"]
    finally:
        conn.close()


def test_overture_not_built_when_bbox_missing_even_with_categories(tmp_path):
    """Overture needs BOTH a category mapping AND a real bbox - categories
    alone must never be treated as sufficient (it cannot actually query
    anything without a bbox)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Vape & E-Cigarette", hunter_industry_values=["Tobacco"],
            osm_shop_tags=None, osm_transport=None,
            overture_categories=["e_cigarette_store"], overture_bbox=None,
            overture_transport=_RaisesOnAnyRequestTransport(),
        )

        overture_entry = next(
            provider for name, provider in adapter.config.company_discovery_provider.sources
            if name == "overture_places_company_discovery"
        )
        assert overture_entry is None
    finally:
        conn.close()


def test_refuses_to_build_when_overture_is_the_only_mapped_source_but_bbox_is_missing(tmp_path):
    """Overture-categories-with-no-bbox must not count toward "at least one
    buildable source" - this must raise the same explicit refusal as having
    no source mapped at all, never silently build an adapter with zero real
    sources."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        with pytest.raises(ValueError, match="relevant_but_currently_unsourceable"):
            build_fallback_aware_industry_scoped_adapter(
                location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
                canonical_industry="Gifts", hunter_industry_values=None,
                osm_shop_tags=None, osm_transport=None,
                overture_categories=["gift_shop"], overture_bbox=None,
                overture_transport=_RaisesOnAnyRequestTransport(),
            )
    finally:
        conn.close()


def test_plan_fallback_aware_sourcing_wires_overture_mapping_and_bbox_config(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.campaigns.loader import load_overture_geography_bbox, load_overture_industry_mapping

        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        overture_mapping = load_overture_industry_mapping(CONFIG_DIR / "overture_industry_mapping.yaml")
        overture_bbox_config = load_overture_geography_bbox(CONFIG_DIR / "overture_geography_bbox.yaml")
        location = select_next_sourcing_location(conn, location_config)

        plan = plan_fallback_aware_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, hunter_industry_mapping=hunter_mapping,
            overture_industry_mapping=overture_mapping, overture_geography_bbox=overture_bbox_config,
            overture_transport=_RaisesOnAnyRequestTransport(),
        )

        # Hunter's 13 + Overture's 5 (Toys & Games, Vape & E-Cigarette, Pet
        # Products, Gifts, Candles & Home Fragrance - none overlap Hunter's
        # real mapping today).
        assert len(plan.adapters) == 18
        for canonical in ["Toys & Games", "Vape & E-Cigarette", "Pet Products", "Gifts", "Candles & Home Fragrance"]:
            assert canonical not in plan.skipped_scopes
    finally:
        conn.close()


def test_plan_fallback_aware_sourcing_skips_overture_cleanly_for_an_unconfigured_location(tmp_path):
    """A location with no entry in overture_geography_bbox.yaml must never
    crash planning - Overture is simply not sourceable there, same as any
    other source with no confirmed mapping."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.campaigns.schema import OvertureGeographyBboxConfig
        from leadgen.campaigns.loader import load_overture_industry_mapping

        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        overture_mapping = load_overture_industry_mapping(CONFIG_DIR / "overture_industry_mapping.yaml")
        empty_bbox_config = OvertureGeographyBboxConfig(bbox={})
        location = select_next_sourcing_location(conn, location_config)

        plan = plan_fallback_aware_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, hunter_industry_mapping=hunter_mapping,
            overture_industry_mapping=overture_mapping, overture_geography_bbox=empty_bbox_config,
            overture_transport=_RaisesOnAnyRequestTransport(),
        )

        # Overture contributes nothing here (no bbox) - only Hunter's 13.
        assert len(plan.adapters) == 13
        for canonical in ["Toys & Games", "Vape & E-Cigarette", "Pet Products", "Gifts"]:
            assert canonical in plan.skipped_scopes
    finally:
        conn.close()


# =============================================================================
# 2026-09-18 "final production-completion pass" addition — Minelead as a
# SECONDARY email-finding fallback, composed behind Hunter Email Finder.
# =============================================================================


def test_omitting_minelead_provider_keeps_bare_hunter_email_finder(tmp_path):
    """Backward compatibility: minelead_email_finder_provider=None (the
    default) must behave EXACTLY like before this task - a bare
    HunterEmailFinderProvider, not a chain."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Automotive", hunter_industry_values=["Automotive"],
            osm_shop_tags=None, osm_transport=None,
        )

        assert adapter.config.email_finder_provider_name == "hunter_email_finder"
    finally:
        conn.close()


def test_minelead_provider_composes_a_chain_when_given(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.sourcing.chained_email_finder import ChainedEmailFinderProvider

        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        class _FakeMineleadFinder:
            def find_email(self, **kwargs):
                raise AssertionError("never actually called in this structural test")

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Automotive", hunter_industry_values=["Automotive"],
            osm_shop_tags=None, osm_transport=None,
            minelead_email_finder_provider=_FakeMineleadFinder(),
        )

        assert adapter.config.email_finder_provider_name == "email_finder_fallback_chain"
        assert isinstance(adapter.config.email_finder_provider, ChainedEmailFinderProvider)
        names = [name for name, _ in adapter.config.email_finder_provider.sources]
        assert names == ["hunter_email_finder", "minelead_email_finder"]
    finally:
        conn.close()


# =============================================================================
# 2026-09-19 "finish production integration around pipelinelabs" addition —
# Apify as a genuine FIFTH company-discovery source and a contact-discovery
# fallback.
# =============================================================================

_APIFY_COMPANY_ACTOR_CONFIG = {
    "actor_id": "pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo",
    "field_map": {"name": "companyName", "website": "companyDomain", "source_record_id": "companyLinkedinUrl"},
}
_APIFY_CONTACT_ACTOR_CONFIG = {
    "actor_id": "pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo",
    "field_map": {"first_name": "firstName", "last_name": "lastName", "job_title": "title", "email": "email"},
    "company_name_filter_key": "companyNameIncludes",
}


class _RaisesIfApifyCalled:
    def run(self, *args, **kwargs):
        raise AssertionError("Apify must not be called in this structural test")


def test_apify_company_provider_registered_when_categories_and_runner_given(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Toys & Games", hunter_industry_values=None,
            osm_shop_tags=None, osm_transport=None,
            apify_categories=["Consumer Goods"], apify_runner=_RaisesIfApifyCalled(),
            apify_company_actor_config=_APIFY_COMPANY_ACTOR_CONFIG,
        )

        sources = adapter.config.company_discovery_provider.sources
        names_with_real_providers = [name for name, provider in sources if provider is not None]
        assert names_with_real_providers == ["apify_company_discovery"]
    finally:
        conn.close()


def test_apify_not_built_without_a_company_actor_config(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Vape & E-Cigarette", hunter_industry_values=["Tobacco"],
            osm_shop_tags=None, osm_transport=None,
            apify_categories=["Consumer Goods"], apify_runner=_RaisesIfApifyCalled(),
            apify_company_actor_config=None,
        )

        apify_entry = next(
            provider for name, provider in adapter.config.company_discovery_provider.sources
            if name == "apify_company_discovery"
        )
        assert apify_entry is None
    finally:
        conn.close()


def test_apify_contact_provider_appended_after_hunter_domain_search(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Toys & Games", hunter_industry_values=None,
            osm_shop_tags=None, osm_transport=None,
            apify_categories=["Consumer Goods"], apify_runner=_RaisesIfApifyCalled(),
            apify_company_actor_config=_APIFY_COMPANY_ACTOR_CONFIG,
            apify_contact_actor_config=_APIFY_CONTACT_ACTOR_CONFIG,
        )

        names = [name for name, _ in adapter.config.contact_discovery_providers]
        assert names == ["hunter_domain_search", "apify_contact_discovery"]
    finally:
        conn.close()


def test_apify_contact_discovery_available_even_for_a_hunter_only_industry(tmp_path):
    """2026-09-07 'resolve the manual replenishment run's real blockers'
    fix, item 2: apify_categories (this canonical industry's OWN Apify
    COMPANY-discovery mapping) used to gate whether Apify CONTACT
    discovery was appended at all — an unrelated coupling, since
    ApifyContactDiscoveryProvider searches by company NAME (already known
    from Hunter's own company discovery), never by industry. A real
    2026-09-07 manual run confirmed the cost: 'Tobacco & Smoking' (Hunter-
    mapped, NO Apify company mapping) fell straight through to the disabled
    website-scraper fallback for every company Hunter found. This proves
    Apify contact discovery is now reachable for exactly that scenario:
    hunter_industry_values given, apify_categories=None/omitted, Apify
    itself configured."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Tobacco & Smoking", hunter_industry_values=["Tobacco", "Tobacco Manufacturing"],
            osm_shop_tags=None, osm_transport=None,
            apify_categories=None,  # the exact real scenario - no Apify company mapping for this industry
            apify_runner=_RaisesIfApifyCalled(),
            apify_company_actor_config=_APIFY_COMPANY_ACTOR_CONFIG,
            apify_contact_actor_config=_APIFY_CONTACT_ACTOR_CONFIG,
        )

        # Company discovery correctly has NO Apify source for this industry...
        company_source_names = [
            name for name, provider in adapter.config.company_discovery_provider.sources if provider is not None
        ]
        assert "apify_company_discovery" not in company_source_names

        # ...but contact discovery for whatever Hunter DOES find still gets
        # a real Apify fallback, instead of jumping straight to the
        # (disabled) scraper.
        names = [name for name, _ in adapter.config.contact_discovery_providers]
        assert names == ["hunter_domain_search", "apify_contact_discovery"]
    finally:
        conn.close()


def test_apify_contact_title_filter_built_from_campaign_title_tiers(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)
        tiers = title_tiers_from_campaigns(campaigns)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), tiers, conn, _cost_policy(),
            canonical_industry="Toys & Games", hunter_industry_values=None,
            osm_shop_tags=None, osm_transport=None,
            apify_categories=["Consumer Goods"], apify_runner=_RaisesIfApifyCalled(),
            apify_company_actor_config=_APIFY_COMPANY_ACTOR_CONFIG,
            apify_contact_actor_config=_APIFY_CONTACT_ACTOR_CONFIG,
        )

        apify_contact_provider = dict(adapter.config.contact_discovery_providers)["apify_contact_discovery"]
        expected_titles = list(tiers.primary) + list(tiers.secondary) + list(tiers.executive)
        assert apify_contact_provider.actor_input_template["personTitleIncludes"] == expected_titles
    finally:
        conn.close()


def test_omitting_apify_params_keeps_existing_behavior_unaffected(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        location = select_next_sourcing_location(conn, location_config)

        adapter = build_fallback_aware_industry_scoped_adapter(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            canonical_industry="Automotive", hunter_industry_values=["Automotive"],
            osm_shop_tags=None, osm_transport=None,
        )

        names = [name for name, _ in adapter.config.contact_discovery_providers]
        assert names == ["hunter_domain_search"]  # no Apify entry appended when omitted
    finally:
        conn.close()


def test_real_apify_industry_mapping_loads_the_three_confirmed_categories():
    from leadgen.campaigns.loader import load_apify_industry_mapping

    config = load_apify_industry_mapping(CONFIG_DIR / "apify_industry_mapping.yaml")

    assert config.mapping["CBD & Wellness"] == ["Health, Wellness & Fitness"]
    assert config.mapping["Industrial Products"] == ["Industrial Automation", "Machinery"]
    assert config.mapping["Toys & Games"] == ["Consumer Goods"]


def test_apify_adds_genuinely_new_scope_for_cbd_and_industrial(tmp_path):
    """Unlike Overture/LA (which only re-cover industries OSM already
    mapped), Apify's CBD & Wellness / Industrial Products mappings are
    the FIRST specific source either has ever had - a real coverage gain,
    not just a quality improvement."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.campaigns.loader import load_apify_industry_mapping

        _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        hunter_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
        apify_mapping = load_apify_industry_mapping(CONFIG_DIR / "apify_industry_mapping.yaml")
        location = select_next_sourcing_location(conn, location_config)

        plan = plan_fallback_aware_sourcing_for_location(
            location, _client(), title_tiers_from_campaigns(campaigns), conn, _cost_policy(),
            campaigns=campaigns, hunter_industry_mapping=hunter_mapping,
            apify_industry_mapping=apify_mapping, apify_runner=_RaisesIfApifyCalled(),
            apify_company_actor_config=_APIFY_COMPANY_ACTOR_CONFIG,
        )

        for canonical in ["CBD & Wellness", "Industrial Products", "Toys & Games"]:
            assert canonical not in plan.skipped_scopes
        # Was 13 (Hunter-only); +3 genuinely new scopes from Apify
        # (CBD & Wellness, Industrial Products, Toys & Games - none of
        # which Hunter itself maps).
        assert len(plan.adapters) == 16
    finally:
        conn.close()
