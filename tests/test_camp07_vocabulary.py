"""2026-10-24 client-approved camp-07 vocabulary tightening: "chandler",
"wick" and standalone "wax" removed from config/campaigns.yaml; candle-
specific phrases added. Tested against the REAL checked-in config, through
every path the vocabulary feeds: the router's keyword-evidence gate
(qualification), the paid Actor's companyNameIncludes filter (discovery),
and generated query variations. No network, no provider call."""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns, load_pipeline_config
from leadgen.campaigns.router import passes_current_routing_rules
from leadgen.common.ids import now_iso
from leadgen.sourcing.keyword_variations import generate_query_variations, load_keyword_discovery_config, normalize_term
from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource
from leadgen.storage.models import Lead, LeadSource

CONFIG = Path(__file__).resolve().parents[1] / "config"
_REMOVED = {"chandler", "wick", "wax"}


def _camp07():
    return {c.campaign_id: c for c in load_campaigns(CONFIG / "campaigns.yaml")[1]}["camp-07"]


def _all_campaigns():
    return load_campaigns(CONFIG / "campaigns.yaml")[1]


def _terms(campaign):
    kw = campaign.leadsfinder_keywords
    return list(kw.company_keyword_includes or []) + list(kw.company_name_includes or [])


def _keyword_lead(name, domain, evidence=None):
    """A keyword-sourced (weak-provenance) lead that passes every OTHER
    camp-07 rule - so only the evidence check decides. 2026-10-30: such a
    lead qualifies on its company's homepage evidence (Lead.business_
    evidence), never on its name alone (tests/test_business_relevance_20261030.py)."""
    return Lead(
        lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(),
        company_name=name, company_domain=domain, industry="Candles & Home Fragrance",
        country="United States", job_title="Owner", email=f"o@{domain}", verified_email=f"o@{domain}",
        email_verification_status="verified", email_verified_at=now_iso(), business_evidence=evidence,
    )


_WEAK = [LeadSource(lead_id="l1", source="apify_keyword_leads_finder", ingested_at=now_iso())]


def _qualifies(name, domain, evidence=None):
    weights = load_pipeline_config(CONFIG / "pipeline.yaml").title_tier_weights
    return passes_current_routing_rules(_keyword_lead(name, domain, evidence), _camp07(), _WEAK, weights)


def _relevant(domain):
    # 2026-11-19: the per-campaign qualification decision (QUALIFIED for camp-07)
    from tests.qualification_helpers import evidence
    return evidence("QUALIFIED", domain, industry="Candles & Home Fragrance")


def test_removed_terms_are_gone_and_the_new_terms_are_present():
    kw = _camp07().leadsfinder_keywords
    names = [normalize_term(t) for t in kw.company_name_includes]
    assert not _REMOVED & set(names)
    assert {"scented candles", "candle brand", "candle maker"} <= set(names)
    assert {"candle", "jar candle", "tealight", "votive candle", "aromatherapy candle", "fragrance"} <= set(names)
    assert "wax melt" in [normalize_term(t) for t in kw.company_keyword_includes]  # candle-specific, kept
    assert len(names) == len(set(names))  # no duplicate within the name list (the keyword list may share "candle")


@pytest.mark.parametrize("name,domain", [
    # real camp-07 exports that matched ONLY by a removed word (2026-10-24 audit)
    ("chandler law", "chandlerlaw.com"),
    ("chandler chamber of commerce", "chandlerchamber.com"),
    ("chandler roofing & construction", "chandlerroofing.com"),
    ("wick communications", "wickcommunications.com"),
    ("wick & trautwein, llc", "wicklaw.com"),
    ("Sugar Sugar Wax", "sugarsugarwax.com"),
    ("body wax brazil", "bodywaxbrazil.com"),
])
def test_businesses_matched_only_by_a_removed_word_no_longer_qualify(name, domain):
    assert not _qualifies(name, domain)


@pytest.mark.parametrize("name,domain", [
    ("amarillo candle company", "amarillocandlecompany.com"),
    ("Brooklyn Scented Candles", "brooklynscented.com"),
    ("Hearth Candle Maker", "hearthco.com"),
    ("Juniper Candle Brand", "juniper.com"),
    ("allure home fragrance", "allurehomefragrance.com"),
    ("Lumen Tealight Co", "lumen.com"),
])
def test_candle_businesses_still_qualify(name, domain):
    assert _qualifies(name, domain, _relevant(domain))  # on their own homepage's product evidence
    assert not _qualifies(name, domain)  # 2026-10-30: the name alone is no longer enough


def test_the_paid_actor_never_receives_a_removed_term():
    kw = _camp07().leadsfinder_keywords
    source = KeywordLeadsFinderSource(
        runner=None, actor_id="a", field_map={}, company_keyword_includes=kw.company_keyword_includes,
        company_name_includes=kw.company_name_includes, canonical_industry=kw.stamp_industry,
        campaign_id="camp-07", state="Ohio", title_includes=["Owner"], reset_progress=False,
        max_items=5, max_total_charge_usd=0.05,
    )
    actor_input = source._actor_input()
    sent = [normalize_term(t) for t in actor_input["companyNameIncludes"] + actor_input["companyKeywordIncludes"]]
    assert not _REMOVED & set(sent)


def test_no_generated_query_variation_reintroduces_a_removed_word():
    config = load_keyword_discovery_config(CONFIG / "keyword_discovery.yaml")
    for v in generate_query_variations(_camp07().leadsfinder_keywords.company_keyword_includes, config):
        words = set(v.term.split())
        assert not {"chandler", "wick"} & words, v
        assert "wax" not in words or "melt" in words, v  # only the candle-specific "wax melt" family


def test_other_campaigns_vocabulary_is_unchanged():
    """The approval covered camp-07 only."""
    by_id = {c.campaign_id: c for c in _all_campaigns()}
    assert "vapor" in by_id["camp-05"].leadsfinder_keywords.company_name_includes
    assert "cigar" in by_id["camp-06"].leadsfinder_keywords.company_name_includes
    assert "apothecary" in by_id["camp-08"].leadsfinder_keywords.company_name_includes


# --- waiting matches are re-qualified before export --------------------------------


def test_production_config_requalifies_waiting_pairs_at_outreach():
    assert load_pipeline_config(CONFIG / "pipeline.yaml").requalify_waiting_pairs_at_outreach is True


def test_a_waiting_camp07_match_that_fails_todays_rules_is_rejected_not_exported(tmp_path):
    """A 'chandler law' match retained under the OLD vocabulary must not be
    exported by the next outreach cycle once the rule has been tightened;
    a genuine candle lead waiting alongside it still is."""
    import dataclasses

    from leadgen.export.google_sheets import InMemorySheetWriter
    from leadgen.pipeline import run_outreach_cycle
    from leadgen.storage import repository
    from leadgen.storage.db import connect, init_db
    from leadgen.storage.models import CampaignAssignment

    camp07 = dataclasses.replace(_camp07(), google_sheet_id="SHEET_camp-07", mailboxes=["a@x.example.com"])
    pc = dataclasses.replace(
        load_pipeline_config(CONFIG / "pipeline.yaml"), expected_campaign_count=1, expected_total_mailboxes=1,
        expected_mailbox_distribution=[type(load_pipeline_config(CONFIG / "pipeline.yaml").expected_mailbox_distribution[0])(
            domains=1, mailboxes_per_domain=1)],
    )
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, [camp07])
        for lead_id, name, domain in (("bad", "chandler law", "chandlerlaw.com"),
                                      ("good", "amarillo candle company", "amarillocandlecompany.com")):
            # 2026-10-30: both carry homepage evidence for their industry, so the
            # re-check decides on the business itself ("chandler law" is a law firm)
            from tests.qualification_helpers import evidence as _q
            evidence = _relevant(domain) if lead_id == "good" else _q("REJECTED", domain,
                                                                       industry="Candles & Home Fragrance")
            lead = dataclasses.replace(_keyword_lead(name, domain, evidence), lead_id=lead_id, status="assigned",
                                       email=f"o@{domain}", verified_email=f"o@{domain}")
            repository.insert_lead(conn, lead)
            if lead_id == "good":  # 2026-11-19: the export gate re-reads the cached website
                from tests.qualification_helpers import seed_site
                seed_site(conn, domain, "candle")
            repository.insert_lead_source(conn, LeadSource(lead_id=lead_id, source="apify_keyword_leads_finder",
                                                           ingested_at=now_iso()))
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=lead_id, campaign_id="camp-07", assignment_status="retained_for_future",
                score_breakdown={"score": 90}, created_at=now_iso()))

        class _Store:
            def get_template(self, template_id):
                return None

            def get_sequence(self, sequence_id):
                return None

        writer = InMemorySheetWriter()
        result = run_outreach_cycle(conn, {"camp-07": camp07}, _Store(), writer, pc.retry, pipeline_version=1,
                                    dry_run=False, pipeline_config=pc)
        assert result.exported == 1
        assert repository.get_current_assignment(conn, "bad", "camp-07").assignment_status == "rejected"
        assert repository.get_current_assignment(conn, "good", "camp-07").assignment_status == "exported"
        assert len(writer.rows[("SHEET_camp-07", camp07.sheet_tab)]) == 1
    finally:
        conn.close()
