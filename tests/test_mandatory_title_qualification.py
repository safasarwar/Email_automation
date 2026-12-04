"""Real tests for the 2026-09-04 MANDATORY-TITLE qualification rule
(leadgen/campaigns/router.py `_has_no_approved_title_match`):

    relevant industry + relevant geography + NO approved title match
    -> NO campaign assignment, regardless of score.

This closes a real production case: a lead titled "Senior Vice President of
Public Relations" at a genuinely matching company scored 67 (industry +
geography, title contributing 0) against minimum_score 60 and was ASSIGNED.
leadgen/scoring/icp.py already correctly left the title dimension unmatched
for that title (see leadgen/common/text_matching.py's "no bare seniority
word" guard) — the missing piece was that "no title match" never blocked
assignment on its own. This file proves it now does, without touching
scoring, weights, or the title hierarchy itself.

Uses the REAL config/campaigns.yaml title hierarchy (camp-08, the soap
specialist: minimum_score 60, industry_in=["Soap & Bath"]) so these tests
exercise the actual shipped configuration, not a hand-rolled approximation.
No real Hunter/API call anywhere in this file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns, load_pipeline_config
from leadgen.campaigns.router import route_lead
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


# 2026-10-30: these tests cover the title / name-vocabulary mechanisms, which still
# govern whenever config/campaigns.yaml qualification switches them back on - so they
# run against the real campaigns with the PREVIOUS policy (titles required, no
# homepage-evidence gate). The new policy is covered by tests/test_business_relevance_20261030.py.
def _soap_campaign():
    import dataclasses

    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    camp = next(c for c in campaigns if c.campaign_id == "camp-08")
    return dataclasses.replace(camp, require_approved_title=True, require_business_evidence=False)


def _route(conn, *, job_title, industry="Soap & Bath", country="United States", lead_id="l1"):
    campaign = _soap_campaign()
    repository.sync_campaigns(conn, [campaign])
    lead = Lead(
        lead_id=lead_id, status="verified", created_at=now_iso(), updated_at=now_iso(),
        email=f"{lead_id}@soapmaker.com", verified_email=f"{lead_id}@soapmaker.com",
        email_verification_status="verified", company_domain="soapmaker.com",
        country=country, job_title=job_title, industry=industry,
        candidate_campaign_ids=["camp-08"],
    )
    repository.insert_lead(conn, lead)
    routed = route_lead(conn, lead, {"camp-08": campaign})
    breakdown = repository.list_campaign_assignments(conn, lead_id)[0].score_breakdown
    return routed, breakdown


# =========================================================================
# 1-10. mandatory title qualification, real config/campaigns.yaml hierarchy
# =========================================================================


def test_primary_approved_title_is_assigned(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="Buyer")  # title_keywords_primary
        assert routed.status == "assigned"
        assert breakdown["title_tier_matched"] == "primary"
        assert "rejected_reason" not in breakdown
    finally:
        conn.close()


def test_secondary_approved_title_is_assigned(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="Operations Manager")  # title_keywords_secondary
        assert routed.status == "assigned"
        assert breakdown["title_tier_matched"] == "secondary"
    finally:
        conn.close()


def test_coo_executive_tier_is_assigned(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="COO")  # title_keywords_executive
        assert routed.status == "assigned"
        assert breakdown["title_tier_matched"] == "executive"
    finally:
        conn.close()


def test_senior_vp_public_relations_is_not_assigned(tmp_path):
    """THE historical case this rule exists for. Confirms the fix directly:
    the lead still scores >=60 (industry + geography), but is now refused
    assignment because no title tier matched."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="Senior Vice President of Public Relations")

        assert routed.status == "unmatched"
        assert breakdown["title_tier_matched"] is None
        assert breakdown["rejected_reason"] == "no_approved_title_match"
        assert breakdown["score"] >= 60  # the score alone would have passed - the gate is what stops it
        assert "industry_in" in breakdown["matched_rules"]
        assert "geography_in" in breakdown["matched_rules"]
    finally:
        conn.close()


@pytest.mark.parametrize("title", ["VP Finance", "Director HR", "CFO", "CIO"])
def test_irrelevant_senior_functions_are_not_assigned(tmp_path, title):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title=title, lead_id=f"l-{title.replace(' ', '_')}")
        assert routed.status == "unmatched"
        assert breakdown["rejected_reason"] == "no_approved_title_match"
    finally:
        conn.close()


def test_missing_title_is_not_assigned(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title=None)
        assert routed.status == "unmatched"
        assert breakdown["rejected_reason"] == "no_approved_title_match"
    finally:
        conn.close()


def test_chief_executive_officer_synonym_is_assigned(tmp_path):
    """CEO <-> Chief Executive Officer synonym normalization (leadgen/
    common/text_matching.py, pre-existing/unchanged) still recognizes the
    approved role under the mandatory-title gate."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="Chief Executive Officer")
        assert routed.status == "assigned"
        assert breakdown["title_tier_matched"] == "primary"
    finally:
        conn.close()


def test_chief_operating_officer_synonym_is_assigned(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="Chief Operating Officer")
        assert routed.status == "assigned"
        assert breakdown["title_tier_matched"] == "executive"
    finally:
        conn.close()


def test_president_still_excludes_vice_president_under_the_new_gate(tmp_path):
    """Pre-existing guard (leadgen/common/text_matching.py): bare
    "President" is approved, "Vice President" is not, because word-boundary
    matching alone can't tell them apart. Confirms the mandatory-title gate
    didn't accidentally loosen or duplicate that guard."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        president, president_breakdown = _route(conn, job_title="President", lead_id="president")
        vp, vp_breakdown = _route(conn, job_title="Vice President of Sales", lead_id="vp")

        assert president.status == "assigned"
        assert president_breakdown["title_tier_matched"] == "primary"
        assert vp.status == "unmatched"
        assert vp_breakdown["rejected_reason"] == "no_approved_title_match"
    finally:
        conn.close()


def test_scoring_and_hierarchy_are_untouched(tmp_path):
    """§1: 'Do NOT redesign icp.py or change scoring weights.' The score
    itself, and which tier a title lands in, are exactly what they were
    before this gate existed - only the assignment DECISION changed."""
    from leadgen.scoring.icp import score_lead

    campaign = _soap_campaign()
    lead = Lead(
        lead_id="x", status="v", created_at=now_iso(), updated_at=now_iso(),
        industry="Soap & Bath", country="United States", job_title="Senior Vice President of Public Relations",
    )
    from leadgen.campaigns.loader import load_pipeline_config
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")

    result = score_lead(lead, campaign.icp_rules, campaign.exclusions, pipeline_config.title_tier_weights)
    assert result.score == 67  # unchanged: score_lead knows nothing about the router's gate
    assert result.title_tier_matched is None
    assert "title_keywords" in result.excluded_rules


# =========================================================================
# 11/12/18. industry safety re-confirmed alongside the new gate
# =========================================================================


def test_missing_industry_with_valid_title_and_geography_is_still_not_assigned(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="Buyer", industry=None)
        assert routed.status == "unmatched"
        assert breakdown["rejected_reason"] == "missing_industry_data"
    finally:
        conn.close()


def test_both_gates_failing_reports_the_industry_reason_first(tmp_path):
    """When industry is unknown AND the title is irrelevant, one clear
    reason is recorded (industry, since it's the more fundamental gap) —
    never silently picking the wrong one or crashing on two failures."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        routed, breakdown = _route(conn, job_title="Senior Vice President of Public Relations", industry=None)
        assert routed.status == "unmatched"
        assert breakdown["rejected_reason"] == "missing_industry_data"
    finally:
        conn.close()


def test_unmapped_hunter_industry_is_still_a_fully_valid_routing_industry(tmp_path):
    """§3/§12: an industry unmapped for HUNTER SOURCING is a provider
    limitation, not a business exclusion — a lead that already has that
    industry from ANY source (not just Hunter) must route completely
    normally. Candles & Home Fragrance is deliberately unmapped in
    config/hunter_industry_mapping.yaml, but remains in camp-07's ICP."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    camp_07 = next(c for c in campaigns if c.campaign_id == "camp-07")
    assert "Candles & Home Fragrance" in camp_07.icp_rules.industry_in  # still a real ICP industry

    from leadgen.campaigns.loader import load_hunter_industry_mapping
    mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")
    assert "Candles & Home Fragrance" not in mapping.mapping  # confirmed unmapped for Hunter sourcing

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, [camp_07])
        lead = Lead(
            lead_id="l1", status="verified", created_at=now_iso(), updated_at=now_iso(),
            email="l1@candleco.com", verified_email="l1@candleco.com", email_verification_status="verified",
            company_domain="candleco.com", country="United States", job_title="Buyer",
            industry="Candles & Home Fragrance", candidate_campaign_ids=["camp-07"],
            # 2026-11-16: homepage product evidence is now required for every lead
            business_evidence=__import__("tests.qualification_helpers", fromlist=["evidence"]).evidence(
                "QUALIFIED", "candleco.com", industry="Candles & Home Fragrance"),  # 2026-11-19 format
        )
        repository.insert_lead(conn, lead)

        routed = route_lead(conn, lead, {"camp-07": camp_07})

        assert routed.status == "assigned"  # unmapped-for-sourcing never means unmapped-for-routing
    finally:
        conn.close()


def test_gifts_and_stationery_remain_in_the_campaign_icp():
    """§4: confirmed business decision — do not remove, do not treat as
    excluded, no further approval needed."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    for campaign_id in ("camp-02", "camp-03", "camp-04"):
        campaign = next(c for c in campaigns if c.campaign_id == campaign_id)
        assert "Gifts" in campaign.icp_rules.industry_in
        assert "Stationery" in campaign.icp_rules.industry_in


def test_unmapped_relevant_industries_are_still_configured_in_every_campaign():
    """§3: none of the 11 Hunter-unmapped industries were removed from
    config/campaigns.yaml — the mapping file's own limitations never leak
    back into business ICP configuration."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    all_configured = {i for c in campaigns for i in c.icp_rules.industry_in}
    for still_relevant in (
        "CBD & Wellness", "Candles & Home Fragrance", "Cannabis / Pre-Roll",
        "Vape & E-Cigarette", "Pet Products", "Toys & Games", "Industrial Products",
        "Gifts", "Stationery", "Seasonal Products", "Subscription Products",
    ):
        assert still_relevant in all_configured
