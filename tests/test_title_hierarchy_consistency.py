"""Proves leadgen/sourcing/contact_discovery.py's Hunter contact
ranking/selection and leadgen/scoring/icp.py's campaign-eligibility
scoring agree on title relevance - both now read from the SAME
authoritative config/campaigns.yaml hierarchy (via
title_tiers_from_campaigns()), never a second hand-maintained copy. No
real Hunter/API call anywhere in this file.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns
from leadgen.scoring.icp import score_lead
from leadgen.sourcing.contact_discovery import (
    ContactCandidate,
    TitleTierLists,
    select_candidate_for_pipeline,
    tier_rank,
    title_tiers_from_campaigns,
)
from leadgen.storage.models import Lead

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


# Pass-through verification dates must stay INSIDE the pipeline's
# email_verification_ttl_days window or verify_email() treats them as stale and
# re-verifies; a hardcoded date rots as the calendar moves (this exact thing
# broke tests/test_hunter_pipeline_e2e.py on 2026-09-25), so use "a few days ago".
_RECENT_VERIFICATION_DATE = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()


def _real_campaigns():
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    return campaigns


def _lead(job_title: str) -> Lead:
    return Lead(
        lead_id="l1", status="enriched", created_at="t", updated_at="t",
        job_title=job_title, country="United States", industry="Cosmetics & Beauty",
    )


# --- title_tiers_from_campaigns() itself ------------------------------------


def test_title_tiers_from_campaigns_matches_the_real_config():
    campaigns = _real_campaigns()
    tiers = title_tiers_from_campaigns(campaigns)

    # 7 of 8 confirmed campaigns share identical lists; camp-06 carries one
    # extra approved primary-tier title ("Director of Purchasing" - a
    # wording variant of the already-approved "Purchasing Director", added
    # 2026-10-06, scoped to camp-06 only). The union across every active
    # campaign must therefore equal the UNION of each campaign's own list,
    # not any single campaign's list alone (order isn't the point).
    expected_primary = {t for c in campaigns if c.active for t in c.icp_rules.title_keywords_primary}
    expected_secondary = {t for c in campaigns if c.active for t in c.icp_rules.title_keywords_secondary}
    expected_executive = {t for c in campaigns if c.active for t in c.icp_rules.title_keywords_executive}
    assert set(tiers.primary) == expected_primary
    assert set(tiers.secondary) == expected_secondary
    assert set(tiers.executive) == expected_executive


def test_title_tiers_from_campaigns_includes_coo_in_executive_and_not_primary():
    tiers = title_tiers_from_campaigns(_real_campaigns())
    assert "COO" in tiers.executive
    assert "COO" not in tiers.primary
    assert "COO" not in tiers.secondary


def test_title_tiers_from_campaigns_includes_approved_executives_in_primary():
    tiers = title_tiers_from_campaigns(_real_campaigns())
    for title in ("Founder", "Co-Founder", "Owner", "CEO", "President"):
        assert title in tiers.primary


def test_title_tiers_from_campaigns_skips_inactive_campaigns():
    from dataclasses import replace

    campaigns = _real_campaigns()
    all_inactive = [replace(c, active=False) for c in campaigns]
    tiers = title_tiers_from_campaigns(all_inactive)
    assert tiers.primary == []
    assert tiers.secondary == []
    assert tiers.executive == []


def test_title_tiers_from_campaigns_deduplicates_across_campaigns():
    campaigns = _real_campaigns()
    tiers = title_tiers_from_campaigns(campaigns)
    assert len(tiers.primary) == len(set(tiers.primary))
    assert len(tiers.secondary) == len(set(tiers.secondary))
    assert len(tiers.executive) == len(set(tiers.executive))


# --- consistency: icp.py scoring vs contact_discovery.py ranking, same ------
# real hierarchy, same titles


REAL_TIERS = title_tiers_from_campaigns(_real_campaigns())


@pytest.mark.parametrize("title", ["Founder", "Co-Founder", "Owner", "CEO", "President"])
def test_approved_executives_agree_primary(title):
    campaign = _real_campaigns()[0]
    icp_result = score_lead(_lead(title), campaign.icp_rules, campaign.exclusions)
    assert icp_result.title_tier_matched == "primary"
    assert tier_rank(title, REAL_TIERS) == 0  # 0 == primary, best rank


def test_coo_agrees_executive_tier_both_layers():
    campaign = _real_campaigns()[0]
    icp_result = score_lead(_lead("COO"), campaign.icp_rules, campaign.exclusions)
    assert icp_result.title_tier_matched == "executive"
    assert tier_rank("COO", REAL_TIERS) == 2  # 2 == executive - worse than primary(0)/secondary(1)


@pytest.mark.parametrize("title,expected_tier,expected_rank", [
    ("Procurement Manager", "primary", 0),
    ("Purchasing Manager", "primary", 0),
    ("Supply Chain Director", "primary", 0),
    ("Packaging Manager", "primary", 0),
    ("Packaging Procurement", "primary", 0),
    ("Operations Manager", "secondary", 1),
    ("Operations Director", "secondary", 1),
    ("Product Manager", "secondary", 1),
    ("Brand Manager", "secondary", 1),
    ("General Manager", "secondary", 1),
])
def test_relevant_functional_titles_agree_between_layers(title, expected_tier, expected_rank):
    campaign = _real_campaigns()[0]
    icp_result = score_lead(_lead(title), campaign.icp_rules, campaign.exclusions)
    assert icp_result.title_tier_matched == expected_tier
    assert tier_rank(title, REAL_TIERS) == expected_rank


@pytest.mark.parametrize("title", [
    "Senior Vice President of Public Relations",
    "VP Finance",
    "Director HR",
    "Chief Information Officer",
])
def test_irrelevant_senior_titles_agree_unmatched_between_layers(title):
    """The exact real production bug case, and its siblings: neither layer
    may treat these as relevant merely because of seniority wording."""
    campaign = _real_campaigns()[0]
    icp_result = score_lead(_lead(title), campaign.icp_rules, campaign.exclusions)
    assert icp_result.title_tier_matched is None
    assert tier_rank(title, REAL_TIERS) == 3  # 3 == titled but no confirmed tier match - worst rank


# --- contact selection: seniority alone must not win, using the real -------
# derived hierarchy end to end


def test_select_candidate_for_pipeline_prefers_relevant_title_over_senior_irrelevant_one():
    pr_exec = ContactCandidate(
        company_domain="example.com", first_name="Alex", last_name="Smith",
        job_title="Senior Vice President of Public Relations", email="alex@example.com",
    )
    procurement_manager = ContactCandidate(
        company_domain="example.com", first_name="Jordan", last_name="Lee",
        job_title="Procurement Manager", email="jordan@example.com",
    )

    selected = select_candidate_for_pipeline([pr_exec, procurement_manager], REAL_TIERS)

    assert selected.first_name == "Jordan"  # relevant function wins, despite the other's senior-sounding title


def test_select_candidate_for_pipeline_still_prefers_candidate_with_email_using_real_hierarchy():
    """Preserves existing behavior (requirement: prefer a candidate that
    already has an email when appropriate) with the real, config-derived
    hierarchy specifically, not just a synthetic one."""
    no_email = ContactCandidate(
        company_domain="example.com", first_name="A", last_name="NoEmail", job_title="Founder",
    )
    has_email = ContactCandidate(
        company_domain="example.com", first_name="B", last_name="HasEmail",
        job_title="Operations Manager", email="b@example.com",
    )

    selected = select_candidate_for_pipeline([no_email, has_email], REAL_TIERS)

    assert selected.first_name == "B"  # already-revealed email wins over a higher tier with no email yet


@pytest.mark.parametrize("abbreviation,spelled_out", [
    ("CEO", "Chief Executive Officer"),
    ("COO", "Chief Operating Officer"),
])
def test_abbreviation_and_spelled_out_form_agree_between_scoring_and_ranking(abbreviation, spelled_out):
    """2026-09-02 wording/synonym fix: config only lists the abbreviation,
    but both layers must recognize the spelled-out real-world form as the
    SAME tier — proving the synonym coverage lives in the one shared
    matcher both layers already call through, not duplicated per layer."""
    campaign = _real_campaigns()[0]
    abbrev_result = score_lead(_lead(abbreviation), campaign.icp_rules, campaign.exclusions)
    spelled_result = score_lead(_lead(spelled_out), campaign.icp_rules, campaign.exclusions)
    assert abbrev_result.title_tier_matched == spelled_result.title_tier_matched
    assert tier_rank(abbreviation, REAL_TIERS) == tier_rank(spelled_out, REAL_TIERS)


def test_select_candidate_for_pipeline_prefers_spelled_out_ceo_over_irrelevant_senior_title():
    """The real Hail & Cotton contact shape, run through the actual
    selection function: a 'Chief Executive Officer' candidate must be
    correctly ranked as primary and preferred over an irrelevant senior
    title, using only the config-derived real hierarchy."""
    spelled_out_ceo = ContactCandidate(
        company_domain="example.com", first_name="Andy", last_name="Spies",
        job_title="Chief Executive Officer", email="andy@example.com",
    )
    pr_exec = ContactCandidate(
        company_domain="example.com", first_name="Alex", last_name="Smith",
        job_title="Senior Vice President of Public Relations", email="alex@example.com",
    )

    selected = select_candidate_for_pipeline([pr_exec, spelled_out_ceo], REAL_TIERS)

    assert selected.first_name == "Andy"
    assert tier_rank("Chief Executive Officer", REAL_TIERS) == 0  # primary


def test_select_candidate_for_pipeline_coo_does_not_outrank_primary_using_real_hierarchy():
    coo = ContactCandidate(
        company_domain="example.com", first_name="A", last_name="COO", job_title="COO", email="a@example.com",
    )
    buyer = ContactCandidate(
        company_domain="example.com", first_name="B", last_name="Buyer", job_title="Buyer", email="b@example.com",
    )

    selected = select_candidate_for_pipeline([coo, buyer], REAL_TIERS)

    assert selected.first_name == "B"  # primary (Buyer) still beats executive (COO)


# --- end-to-end through the REAL Hunter adapter classes, not just the ------
# bare ranking function - proves the actual production wiring shape (a real
# HunterSourceAdapterConfig built with tiers=title_tiers_from_campaigns(...))
# ranks correctly. Fake HTTP transport only - no real network call.


def test_real_hunter_domain_search_provider_with_config_derived_tiers_prefers_relevant_title():
    from leadgen.sourcing.hunter_client import HttpResponse, HunterClient
    from leadgen.sourcing.providers import HunterDomainSearchProvider
    from leadgen.storage.db import connect, init_db

    class _FakeTransport:
        def __init__(self, response):
            self.response = response

        def request(self, method, url, *, params=None, json_body=None, headers=None):
            return self.response

    response = HttpResponse(200, {"data": {"emails": [
        {"value": "pr@example.com", "first_name": "Alex", "last_name": "Smith",
         "position": "Senior Vice President of Public Relations", "decision_maker": True, "confidence": 99,
         "verification": {"status": "valid", "date": _RECENT_VERIFICATION_DATE}},
        {"value": "proc@example.com", "first_name": "Jordan", "last_name": "Lee",
         "position": "Procurement Manager", "decision_maker": False, "confidence": 90,
         "verification": {"status": "valid", "date": _RECENT_VERIFICATION_DATE}},
    ]}}, {})
    client = HunterClient("fake-key", _FakeTransport(response))

    import tempfile
    import pathlib

    with tempfile.TemporaryDirectory() as tmp:
        conn = connect(pathlib.Path(tmp) / "t.db")
        init_db(conn)
        try:
            # The exact shape scripts/run_pipeline.py's commented example
            # documents for a real wiring: tiers built from the real,
            # loaded campaign config, not a hand-copied list.
            provider = HunterDomainSearchProvider(client, title_tiers_from_campaigns(_real_campaigns()), conn)

            result = provider.discover("Example Co", "example.com")
            selected = select_candidate_for_pipeline(result.candidates, title_tiers_from_campaigns(_real_campaigns()))

            assert selected.first_name == "Jordan"  # Procurement Manager, not the senior PR title
            assert selected.email == "proc@example.com"
        finally:
            conn.close()
