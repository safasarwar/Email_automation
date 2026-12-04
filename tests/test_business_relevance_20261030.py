"""2026-10-30 "business relevance, not job titles":
  * a non-preferred title no longer rules a campaign out or fails routing -
    but then the company's own homepage must show product evidence;
  * keyword/industry-sourced leads qualify on homepage evidence, never on a
    name match alone (real case: "Soap on a Rope", a pressure-washing firm);
  * irrelevant-role exclusions, verification, suppression and review holds
    are unchanged.
Real config files; temporary databases; fake homepage fetcher (no network)."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from leadgen.campaigns.eligibility import compute_candidate_campaigns
from leadgen.campaigns.loader import load_campaigns, load_cost_policy
from leadgen.campaigns.router import business_evidence_problem, passes_current_routing_rules
from leadgen.common.ids import now_iso
from leadgen.quarantine.review_queue import quarantine_lead
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead, LeadSource
from leadgen.verification import business_evidence as be
from leadgen.verification.homepage_evidence import HomepageEvidence, classify, load_classifier_config

REPO = Path(__file__).resolve().parents[1]
CAMPAIGNS = load_campaigns(REPO / "config" / "campaigns.yaml")[1]
BY_ID = {c.campaign_id: c for c in CAMPAIGNS}
COST = load_cost_policy(REPO / "config" / "cost_policy.yaml")
CLASSIFIER = load_classifier_config(REPO / "config" / "homepage_classifier.yaml")
WEAK = [LeadSource(lead_id="l", source="apify_keyword_leads_finder", ingested_at=now_iso())]
STRONG = [LeadSource(lead_id="l", source="hunter_domain_search", ingested_at=now_iso())]


def _lead(name="Glow Candle Co", domain="glowcandle.com", industry="Candles & Home Fragrance",
          title="Owner", evidence=None, **kw):
    return Lead(lead_id="l", status="normalized", created_at=now_iso(), updated_at=now_iso(), company_name=name,
                company_domain=domain, industry=industry, country="United States", job_title=title,
                email=f"x@{domain}", verified_email=f"x@{domain}", email_verification_status="verified",
                email_verified_at=now_iso(), business_evidence=evidence, **kw)


def _ev(outcome, industry="Candles & Home Fragrance", domain="glowcandle.com", status="ok"):
    # 2026-11-19: stored as the per-campaign qualification decision
    from tests.qualification_helpers import evidence
    return evidence(outcome, domain, industry=industry, status=status)


def _passes(lead, cid, sources):
    return passes_current_routing_rules(lead, BY_ID[cid], sources)


def test_production_config_relaxes_titles_and_requires_business_evidence():
    assert all(not c.require_approved_title and c.require_business_evidence for c in CAMPAIGNS)


# --- titles ------------------------------------------------------------------------------

def test_a_non_preferred_title_no_longer_rules_the_campaign_out():
    lead = _lead(title="Product Development Manager")
    assert "camp-07" in compute_candidate_campaigns(lead, CAMPAIGNS)
    strict = [dataclasses.replace(c, require_approved_title=True) for c in CAMPAIGNS]
    assert "camp-07" not in compute_candidate_campaigns(lead, strict)  # the previous behaviour


def test_a_non_preferred_title_qualifies_on_business_evidence_only():
    titled = _lead(title="Product Development Manager")
    assert not _passes(titled, "camp-07", STRONG)  # no evidence yet -> not exported on a guess
    assert business_evidence_problem(titled, BY_ID["camp-07"], STRONG, title_matched=False) == "business_evidence_unconfirmed"
    assert _passes(dataclasses.replace(titled, business_evidence=_ev("relevant")), "camp-07", STRONG)


def test_a_preferred_title_from_a_strong_source_now_needs_homepage_evidence_too():
    """2026-11-16 client rule (qualification.require_business_evidence_for_all_leads):
    a good title from a strong source no longer skips the homepage check."""
    assert not _passes(_lead(title="Owner"), "camp-07", STRONG)
    assert _passes(_lead(title="Owner", evidence=_ev("relevant")), "camp-07", STRONG)


def test_irrelevant_role_exclusions_still_reject():
    for title in ("HR Manager", "Recruiter", "IT Director", "Accountant", "Customer Service Lead"):
        assert not _passes(_lead(title=title, evidence=_ev("relevant")), "camp-07", STRONG), title


# --- keyword-sourced leads -------------------------------------------------------------------

def test_a_name_match_alone_is_not_enough():
    lead = _lead(name="Soap On A Rope", domain="soaponaropeinc.com", industry="Soap & Bath")
    assert not _passes(lead, "camp-08", WEAK)
    assert business_evidence_problem(lead, BY_ID["camp-08"], WEAK) == "business_evidence_unconfirmed"


def test_homepage_evidence_decides_for_keyword_sourced_leads():
    relevant = _lead(name="Shea Radiance", domain="shearadiance.com", industry="Soap & Bath",
                     evidence=_ev("relevant", "Soap & Bath", "shearadiance.com"))
    assert _passes(relevant, "camp-08", WEAK)  # no vocabulary word in the name - the website carries it
    irrelevant = dataclasses.replace(relevant, business_evidence=_ev("irrelevant", "Soap & Bath", "shearadiance.com"))
    assert business_evidence_problem(irrelevant, BY_ID["camp-08"], WEAK) == "not_qualified_for_campaign"
    uncertain = dataclasses.replace(relevant, business_evidence=_ev("uncertain", "Soap & Bath", "shearadiance.com"))
    assert not _passes(uncertain, "camp-08", WEAK)
    stale = dataclasses.replace(relevant, business_evidence=_ev("relevant", "Soap & Bath", "othersite.com"))
    assert not _passes(stale, "camp-08", WEAK)  # judged for another domain
    # 2026-11-19: the decision is per campaign - QUALIFIED for soap packaging
    # says nothing about candle packaging
    from tests.qualification_helpers import evidence
    soap_only = dataclasses.replace(relevant, business_evidence=evidence("QUALIFIED", "shearadiance.com", ["camp-08"]))
    assert _passes(soap_only, "camp-08", WEAK) and not _passes(soap_only, "camp-07", WEAK)


def test_the_real_soap_on_a_rope_and_kalamazoo_homepages():
    rope = HomepageEvidence("soaponaropeinc.com", "ok", title="Home - Soap On A Rope - Window and Pressure Washing Company",
                            meta_description="Soap on a Rope is a 17+ year old business built on 100% customer satisfaction.")
    assert classify(rope, industry="Soap & Bath", campaign_vocabulary=None, config=CLASSIFIER).outcome != "relevant"
    kalamazoo = HomepageEvidence("kalamazoocandle.com", "ok",
                                 title="Natural Soy Candles Made in Michigan | Kalamazoo Candle Co.",
                                 meta_description="Kalamazoo Candle Company's candle making process is hands on")
    assert classify(kalamazoo, industry="Candles & Home Fragrance", campaign_vocabulary=None,
                    config=CLASSIFIER).outcome == "relevant"


def test_an_unverified_or_suppressed_lead_is_never_selected_whatever_the_evidence(tmp_path):
    from leadgen.campaigns.outreach_selection import select_outreach_campaign

    for i, change in enumerate(({"email_verification_status": "risky"}, {"suppressed": True})):
        lead = dataclasses.replace(_lead(evidence=_ev("relevant")), **change)
        conn = connect(tmp_path / f"s{i}.db")
        init_db(conn)
        repository.sync_campaigns(conn, CAMPAIGNS)
        repository.insert_lead(conn, lead)
        repository.insert_campaign_assignment(conn, CampaignAssignment(
            lead_id="l", campaign_id="camp-07", assignment_status="assigned", created_at=now_iso()))
        assert select_outreach_campaign(conn, repository.get_lead(conn, "l"), BY_ID) is None, change
        conn.close()


# --- gathering evidence --------------------------------------------------------------------

class _Fetcher:
    def __init__(self, results):
        self.results, self.calls = list(results), []

    def fetch(self, domain):
        self.calls.append(domain)
        return self.results.pop(0)


def _db(tmp_path, lead, sources):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.insert_lead(conn, lead)
    for s in sources:
        repository.insert_lead_source(conn, dataclasses.replace(s, lead_id=lead.lead_id))
    return conn


def test_gathering_stores_the_evidence_and_never_rerequests_a_rate_limited_site_immediately(tmp_path):
    conn = _db(tmp_path, _lead(name="Barn Candle Company", domain="barncandles.com"), WEAK)
    from leadgen.verification.homepage_evidence import extract_evidence
    ok = extract_evidence("barncandles.com", "<title>Barn Candle Company</title><meta name='description' "
                          "content='Hand-poured candles in square mason jars since 1998'>"
                          "<body><h2>Shop All Candles</h2><p>Our hand poured candles. Add to cart.</p></body>")
    limited = _Fetcher([HomepageEvidence("barncandles.com", "rate_limited", "homepage HTTP 429", attempts=1)])
    lead = be.gather_business_evidence(conn, repository.get_lead(conn, "l"), CAMPAIGNS, COST, fetcher=limited)
    assert len(limited.calls) == 1 and lead.business_evidence["outcome"] == "uncertain"  # one fetch, no retry loop
    assert lead.business_evidence["status"] == "rate_limited" and lead.business_evidence["attempts"] == 1
    fetcher = _Fetcher([ok])  # a later run (the fetcher decides whether its backoff has passed)
    lead = be.gather_business_evidence(conn, repository.get_lead(conn, "l"), CAMPAIGNS, COST, fetcher=fetcher)
    assert len(fetcher.calls) == 1 and lead.business_evidence["outcome"] == "relevant"
    # 2026-11-19: the authoritative per-campaign decisions are stored with it
    q = lead.business_evidence["qualification"]
    assert q["camp-07"]["outcome"] == "QUALIFIED" and q["camp-08"]["outcome"] == "REJECTED"
    assert q["camp-07"]["evidence_urls"] == ["https://barncandles.com/"] and q["camp-07"]["snippets"]
    assert repository.get_lead(conn, "l").business_evidence["domain"] == "barncandles.com"  # persisted
    assert be.gather_business_evidence(conn, repository.get_lead(conn, "l"), CAMPAIGNS, COST,
                                       fetcher=_Fetcher([])).business_evidence["outcome"] == "relevant"  # not re-fetched


def test_a_site_that_stays_rate_limited_is_unconfirmed_and_rechecked_later(tmp_path):
    conn = _db(tmp_path, _lead(), WEAK)
    fail = HomepageEvidence("glowcandle.com", "rate_limited", "homepage HTTP 429", attempts=1)
    lead = be.gather_business_evidence(conn, repository.get_lead(conn, "l"), CAMPAIGNS, COST,
                                       fetcher=_Fetcher([fail]))
    assert lead.business_evidence["outcome"] == "uncertain"
    assert not _passes(lead, "camp-07", WEAK)
    assert be.needs_business_evidence(lead, CAMPAIGNS, WEAK)  # a transient failure is re-checked next time


def test_a_strong_source_lead_is_now_checked_but_never_when_the_policy_is_off(tmp_path):
    """2026-11-16: every lead now gets the (free, cached) homepage check; with
    the provider switched off in cost policy no fetch happens at all."""
    conn = _db(tmp_path, _lead(title="Owner"), STRONG)
    assert be.needs_business_evidence(repository.get_lead(conn, "l"), CAMPAIGNS, repository.list_lead_sources(conn, "l"))
    fetcher = _Fetcher([])

    conn2 = _db(tmp_path / "b", _lead(), WEAK)
    providers = dict(COST.providers)
    providers[be.PROVIDER_NAME] = dataclasses.replace(providers[be.PROVIDER_NAME], enabled=False)
    off = dataclasses.replace(COST, providers=providers)
    lead = be.gather_business_evidence(conn2, repository.get_lead(conn2, "l"), CAMPAIGNS, off, fetcher=fetcher)
    assert fetcher.calls == [] and lead.business_evidence is None


# --- review holds ------------------------------------------------------------------------------

def test_a_held_lead_is_never_requalified_or_changed(tmp_path):
    from leadgen.pipeline import _reject_waiting_pairs_failing_current_rules

    conn = _db(tmp_path, _lead(name="Soap On A Rope", domain="soaponaropeinc.com", industry="Soap & Bath"), WEAK)
    repository.sync_campaigns(conn, CAMPAIGNS)
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id="l", campaign_id="camp-08", assignment_status="assigned", created_at=now_iso()))
    quarantine_lead(conn, repository.get_lead(conn, "l"), reason_category="ambiguous_assignment", details="hold")
    before = conn.execute("SELECT COUNT(*) FROM campaign_assignments").fetchone()[0]

    assert _reject_waiting_pairs_failing_current_rules(conn, "l", BY_ID, None, "r1") == 0
    assert conn.execute("SELECT COUNT(*) FROM campaign_assignments").fetchone()[0] == before
    assert repository.get_current_assignment(conn, "l", "camp-08").assignment_status == "assigned"


@pytest.mark.parametrize("cid", sorted(BY_ID))
def test_every_campaign_applies_the_same_policy(cid):
    c = BY_ID[cid]
    assert not c.require_approved_title and c.require_business_evidence and c.exclusions is not None
