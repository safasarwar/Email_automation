"""Validates config/hunter_industry_mapping.yaml against Hunter's REAL,
vendored industry taxonomy (config/hunter_industries_reference.json — a
verbatim copy of https://hunter.io/files/industries.json, the file Hunter's
own Discover documentation points at as the list of valid industries).

These tests are the reason nothing in the mapping can be invented: every
shipped value must appear in that reference file character-for-character, so
a plausible-looking value typed from memory (e.g. "Candle Manufacturing",
which does NOT exist in Hunter's taxonomy) fails the suite.

Entirely offline — the reference file is read from disk, never fetched.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns, load_hunter_industry_mapping
from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.sourcing.company_discovery import (
    IndustryMappingError,
    approved_industries_from_campaigns,
    plan_industry_scoped_sourcing,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _hunter_taxonomy() -> list[str]:
    return json.loads((CONFIG_DIR / "hunter_industries_reference.json").read_text(encoding="utf-8"))


def _real_mapping() -> dict[str, list[str]]:
    return load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml").mapping


def _real_campaigns() -> list[Campaign]:
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    return campaigns


def _campaign(campaign_id: str, industries: list[str], *, active: bool = True) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=10, active=active,
        config_version=1, mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=industries, geography_in=["United States"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


# --- 1. every shipped mapping uses a real Hunter taxonomy value ----------


def test_the_vendored_reference_is_hunters_real_taxonomy():
    taxonomy = _hunter_taxonomy()
    assert isinstance(taxonomy, list)
    assert len(taxonomy) == 487  # as retrieved from hunter.io/files/industries.json on 2026-09-03
    # Spot-check values that must exist for the shipped mapping to be valid.
    for value in ("Cosmetics", "Tobacco", "Soap and Cleaning Product Manufacturing", "Automotive"):
        assert value in taxonomy


def test_every_shipped_hunter_value_exists_verbatim_in_the_real_taxonomy():
    taxonomy = set(_hunter_taxonomy())
    invented = {
        canonical: [v for v in values if v not in taxonomy]
        for canonical, values in _real_mapping().items()
    }
    invented = {k: v for k, v in invented.items() if v}
    assert invented == {}, f"mapping contains values that are not in Hunter's taxonomy: {invented}"


def test_plausible_but_nonexistent_values_really_are_absent_from_the_taxonomy():
    """The mapping's own guard rail: these read like valid Hunter
    categories and are exactly the kind of value a from-memory mapping
    would invent, but Hunter has none of them — which is why the
    corresponding canonical industries are unmapped rather than guessed."""
    taxonomy = set(_hunter_taxonomy())
    for invented in (
        "Candle Manufacturing", "Home Fragrance Manufacturing", "Cannabis",
        "Vape and E-Cigarette", "Pet Products", "Toys and Games", "CBD",
    ):
        assert invented not in taxonomy


def test_every_mapped_canonical_industry_is_actually_used_by_a_campaign():
    """No mapping entry for an industry no campaign targets — the mapping
    describes real campaign config, it does not invent scope."""
    approved = set(approved_industries_from_campaigns(_real_campaigns()))
    assert set(_real_mapping()) <= approved


# --- 2. canonical industries deduplicated across campaigns --------------


def test_shared_industries_produce_one_scope_not_one_per_campaign():
    campaigns = [
        _campaign("c1", ["Cosmetics & Beauty", "Soap & Bath"]),
        _campaign("c2", ["Cosmetics & Beauty"]),
        _campaign("c3", ["Cosmetics & Beauty"]),
        _campaign("c4", ["Cosmetics & Beauty", "Soap & Bath"]),
    ]
    mapping = {
        "Cosmetics & Beauty": ["Cosmetics"],
        "Soap & Bath": ["Soap and Cleaning Product Manufacturing"],
    }

    plan = plan_industry_scoped_sourcing(campaigns, mapping)

    assert plan.sourced_scopes == ["Cosmetics & Beauty", "Soap & Bath"]  # 2 scopes, not 4 campaigns / 6 pairs
    assert plan.unmapped == []


def test_real_config_scope_count_is_unique_industries_not_campaign_count():
    campaigns = _real_campaigns()
    plan = plan_industry_scoped_sourcing(campaigns, _real_mapping())

    total_campaign_industry_pairs = sum(len(c.icp_rules.industry_in) for c in campaigns)
    assert len(plan.mapped) == 13
    assert len(plan.unmapped) == 11
    assert len(plan.mapped) + len(plan.unmapped) == len(approved_industries_from_campaigns(campaigns)) == 24
    # The whole point: far fewer operations than the naive per-campaign loop.
    assert len(plan.mapped) < total_campaign_industry_pairs


# --- 3. multi-value mappings ---------------------------------------------


def test_multi_value_mapping_is_preserved_in_order():
    campaigns = [_campaign("c1", ["Tobacco & Smoking"])]
    mapping = {"Tobacco & Smoking": ["Tobacco", "Tobacco Manufacturing"]}

    plan = plan_industry_scoped_sourcing(campaigns, mapping)

    assert plan.mapped == [("Tobacco & Smoking", ["Tobacco", "Tobacco Manufacturing"])]


def test_real_config_multi_value_mappings_are_the_documented_ones():
    mapping = _real_mapping()
    assert mapping["Bakery & Confectionery"] == [
        "Baked Goods Manufacturing", "Sugar and Confectionery Product Manufacturing",
    ]
    assert mapping["Tobacco & Smoking"] == ["Tobacco", "Tobacco Manufacturing"]
    assert len(mapping["Jewellery & Accessories"]) == 4


def test_one_hunter_value_may_not_be_claimed_by_two_canonical_industries():
    """Two canonical industries sharing a Hunter value would issue two
    overlapping searches whose companies could not be attributed to either
    — a config error that fails fast rather than corrupting attribution."""
    campaigns = [_campaign("c1", ["Cosmetics & Beauty", "Soap & Bath"])]
    bad_mapping = {
        "Cosmetics & Beauty": ["Personal Care Product Manufacturing"],
        "Soap & Bath": ["Personal Care Product Manufacturing"],  # same value, second claimant
    }

    with pytest.raises(IndustryMappingError, match="Personal Care Product Manufacturing"):
        plan_industry_scoped_sourcing(campaigns, bad_mapping)


def test_real_shipped_mapping_has_no_value_claimed_twice():
    values = [v for values in _real_mapping().values() for v in values]
    assert len(values) == len(set(values))
    plan_industry_scoped_sourcing(_real_campaigns(), _real_mapping())  # must not raise


# --- 4. unmapped industries are explicit, never guessed -----------------


def test_unmapped_industries_are_reported_explicitly():
    campaigns = [_campaign("c1", ["Soap & Bath", "Candles & Home Fragrance", "Vape & E-Cigarette"])]
    mapping = {"Soap & Bath": ["Soap and Cleaning Product Manufacturing"]}

    plan = plan_industry_scoped_sourcing(campaigns, mapping)

    assert plan.sourced_scopes == ["Soap & Bath"]
    assert plan.unmapped == ["Candles & Home Fragrance", "Vape & E-Cigarette"]


def test_the_industries_hunter_cannot_express_stay_unmapped_in_the_real_config():
    """These are the genuine taxonomy gaps documented in
    Docs/sourcing/hunter_industry_mapping_audit.md. If a future edit maps
    any of them to an adjacent Hunter category (Vape -> Tobacco, Candles ->
    Personal Care, Pet Products -> Pet Services), this fails — that would
    mis-attribute a company's industry and silently corrupt routing."""
    plan = plan_industry_scoped_sourcing(_real_campaigns(), _real_mapping())
    assert plan.unmapped == [
        "CBD & Wellness",
        "Candles & Home Fragrance",
        "Cannabis / Pre-Roll",
        "Gifts",
        "Industrial Products",
        "Pet Products",
        "Seasonal Products",
        "Stationery",
        "Subscription Products",
        "Toys & Games",
        "Vape & E-Cigarette",
    ]


def test_an_empty_value_list_counts_as_unmapped_not_as_an_unfiltered_search():
    campaigns = [_campaign("c1", ["Soap & Bath"])]

    plan = plan_industry_scoped_sourcing(campaigns, {"Soap & Bath": []})

    assert plan.mapped == []
    assert plan.unmapped == ["Soap & Bath"]


def test_inactive_campaigns_do_not_contribute_scopes():
    campaigns = [
        _campaign("active", ["Soap & Bath"]),
        _campaign("retired", ["Automotive"], active=False),
    ]

    plan = plan_industry_scoped_sourcing(campaigns, {
        "Soap & Bath": ["Soap and Cleaning Product Manufacturing"],
        "Automotive": ["Automotive"],
    })

    assert plan.sourced_scopes == ["Soap & Bath"]
    assert plan.unmapped == []


def test_campaigns_whose_every_industry_is_unmapped_get_no_sourcing_at_all():
    """Honest consequence of refusing to guess: the e-liquid and candle
    campaigns cannot be sourced from Hunter today. Documented in the audit;
    asserted here so it can never become a silent surprise."""
    campaigns = _real_campaigns()
    plan = plan_industry_scoped_sourcing(campaigns, _real_mapping())
    sourceable = set(plan.sourced_scopes)

    unsourceable = [
        c.campaign_id for c in campaigns
        if not (set(c.icp_rules.industry_in) & sourceable)
    ]
    assert unsourceable == ["camp-05", "camp-07"]
