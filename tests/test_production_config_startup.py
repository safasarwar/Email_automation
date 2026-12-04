"""2026-10-23 regression: the REAL, checked-in configuration must pass the
same startup checks the scheduled scripts run before processing anything.

Real incident: an edit to config/overture_industry_mapping.yaml mapped one
Overture category to two industries; every unit test still passed, but the
scheduled 08:00 sourcing run refused to start (exit 2, "Nothing was
processed") and no discovery happened that day. These tests load the real
files - no network, no provider call."""

from __future__ import annotations

from pathlib import Path

from leadgen.campaigns.loader import (
    load_apify_industry_mapping,
    load_campaigns,
    load_cost_policy,
    load_hunter_industry_mapping,
    load_la_naics_industry_mapping,
    load_osm_industry_mapping,
    load_overture_industry_mapping,
    load_pipeline_config,
)
from leadgen.campaigns.validate import run_startup_validation
from leadgen.sourcing.company_discovery import plan_industry_scoped_sourcing
from leadgen.sourcing.hunter_location_source import overture_name_evidence_terms_by_industry
from leadgen.sourcing.keyword_variations import generate_query_variations, load_keyword_discovery_config

CONFIG = Path(__file__).resolve().parents[1] / "config"


def _campaigns():
    return load_campaigns(CONFIG / "campaigns.yaml")[1]


def test_real_campaign_pipeline_and_cost_config_pass_startup_validation():
    # Credentials are environment-specific; the config itself must be valid.
    run_startup_validation(
        _campaigns(), load_pipeline_config(CONFIG / "pipeline.yaml"), [],
        cost_policy=load_cost_policy(CONFIG / "cost_policy.yaml"),
    )


def test_every_real_industry_mapping_is_unambiguous():
    """Exactly the checks scripts/run_location_sourcing_cycle.py runs before
    sourcing - an IndustryMappingError here means the scheduled run would
    refuse to start."""
    campaigns = _campaigns()
    for mapping in (
        load_hunter_industry_mapping(CONFIG / "hunter_industry_mapping.yaml").mapping,
        load_osm_industry_mapping(CONFIG / "osm_industry_mapping.yaml").mapping,
        load_la_naics_industry_mapping(CONFIG / "la_naics_industry_mapping.yaml").mapping,
        load_overture_industry_mapping(CONFIG / "overture_industry_mapping.yaml").mapping,
        load_apify_industry_mapping(CONFIG / "apify_industry_mapping.yaml").mapping,
    ):
        plan_industry_scoped_sourcing(campaigns, mapping)


def test_every_name_evidence_industry_has_a_real_vocabulary():
    """A require_name_evidence industry with no specialist vocabulary would
    silently lose its Overture source (fail closed) - catch it here."""
    terms = overture_name_evidence_terms_by_industry(
        _campaigns(), load_overture_industry_mapping(CONFIG / "overture_industry_mapping.yaml"),
    )
    assert terms and all(terms.values()), terms


def test_real_keyword_discovery_config_generates_terms_for_every_specialist():
    config = load_keyword_discovery_config(CONFIG / "keyword_discovery.yaml")
    for c in _campaigns():
        if c.leadsfinder_keywords:
            variations = generate_query_variations(c.leadsfinder_keywords.company_keyword_includes or [], config)
            assert variations, c.campaign_id
            assert len({v.term for v in variations}) == len(variations)
