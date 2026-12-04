"""2026-11-16 (client-authorized Part 4): homepage evidence for EVERY lead,
and the business-type distinction (product brand / private-label retailer /
reseller / service / nonprofit). Offline - no fetch."""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns
from leadgen.campaigns.router import business_evidence_problem
from leadgen.common.ids import now_iso
from leadgen.storage.models import Lead, LeadSource
from leadgen.verification.business_evidence import CONFIG_PATH, needs_business_evidence
from leadgen.verification.homepage_evidence import HomepageEvidence, classify, load_classifier_config

REPO = Path(__file__).resolve().parents[1]
CAMPAIGNS = {c.campaign_id: c for c in load_campaigns(REPO / "config" / "campaigns.yaml")[1]}
CFG = load_classifier_config(CONFIG_PATH)


def _classify(title, industry, schema=()):
    return classify(HomepageEvidence("x.com", "ok", title=title, schema_types=list(schema)), industry=industry,
                    campaign_vocabulary=None, config=CFG)


@pytest.mark.parametrize("title,industry,btype,outcome", [
    ("Handmade soap, small batch - shop online", "Soap & Bath", "manufacturer_brand", "relevant"),
    ("Hand-poured soy candles - shop our collection", "Candles & Home Fragrance", "manufacturer_brand", "relevant"),
    ("Vape shop with our own house blend e-liquid - shop now", "Vape & E-Cigarette", "private_label_retailer",
     "relevant"),
    ("Smoke shop - all major brands of cigars and vapes, shop now", "Tobacco & Smoking", "reseller_retailer",
     "uncertain"),
    ("Liquor store - wine and spirits, cigars, shop online", "Tobacco & Smoking", "reseller_retailer", "uncertain"),
    ("DoSomething.org - a nonprofit for young people", "Soap & Bath", "nonprofit", "irrelevant"),
    ("We donate 1% - handmade candles, shop online", "Candles & Home Fragrance", "manufacturer_brand", "relevant"),
    ("Family dentist - dental practice", "Soap & Bath", "service", "irrelevant"),
])
def test_business_type_and_outcome(title, industry, btype, outcome):
    c = _classify(title, industry)
    assert (c.business_type, c.outcome) == (btype, outcome), c.reason


def test_a_nonprofit_schema_type_is_a_nonprofit():
    assert _classify("Youth programs", "Soap & Bath", schema=["NGO"]).business_type == "nonprofit"


def test_a_failed_fetch_stays_uncertain_and_untyped():
    c = classify(HomepageEvidence("x.com", "rate_limited", "429"), industry="Soap & Bath", campaign_vocabulary=None,
                 config=CFG)
    assert (c.outcome, c.business_type) == ("uncertain", "unknown")


def _lead(**kw):
    base = dict(lead_id="l", status="normalized", created_at=now_iso(), updated_at=now_iso(), company_name="Glow",
                company_domain="glowcandle.com", industry="Candles & Home Fragrance", country="United States",
                job_title="Purchasing Manager", email="b@glowcandle.com")
    base.update(kw)
    return Lead(**base)


_STRONG = [LeadSource(lead_id="l", source="hunter_domain_search", source_record_id="r", raw_payload={}, ingested_at=now_iso())]


def test_production_config_requires_evidence_for_every_lead_in_every_campaign():
    assert all(c.require_business_evidence_for_all and c.require_business_evidence for c in CAMPAIGNS.values())


def test_a_preferred_title_from_a_strong_source_now_needs_evidence_too():
    lead = _lead()
    assert business_evidence_problem(lead, CAMPAIGNS["camp-07"], _STRONG) == "business_evidence_unconfirmed"
    assert needs_business_evidence(lead, list(CAMPAIGNS.values()), _STRONG)
    from tests.qualification_helpers import evidence
    lead.business_evidence = evidence("QUALIFIED", "glowcandle.com", industry=lead.industry)
    assert business_evidence_problem(lead, CAMPAIGNS["camp-07"], _STRONG) is None
    assert not needs_business_evidence(lead, list(CAMPAIGNS.values()), _STRONG)  # already judged: no refetch


def test_a_reseller_verdict_never_qualifies():
    lead = _lead(business_evidence={"outcome": "uncertain", "business_type": "reseller_retailer",
                                    "industry": "Candles & Home Fragrance", "domain": "glowcandle.com", "status": "ok"})
    assert business_evidence_problem(lead, CAMPAIGNS["camp-07"], _STRONG) == "business_evidence_unconfirmed"
