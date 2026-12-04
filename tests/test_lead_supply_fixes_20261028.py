"""2026-10-28 lead-supply diagnosis fixes:
  * evidence matching (router name/domain gate): plural and run-together
    forms, behind config/campaigns.yaml evidence_matching (both OFF = the
    2026-10-20 behaviour, still guarded by tests/test_export_recovery.py);
  * broad campaigns may use the stamping specialist's vocabulary (same flag
    block, OFF by default);
  * a location unit that keeps failing on a retryable outcome is deferred
    for a cooldown instead of stopping the walk on every pass;
  * companies with a known domain are processed before domain-less ones.
Real config files for the campaign tests; fakes / local SQLite only."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from leadgen.campaigns.loader import load_campaigns, with_industry_evidence_terms
from leadgen.campaigns.router import _has_insufficient_industry_evidence
from leadgen.common.ids import now_iso
from leadgen.common.text_matching import evidence_term_matches, keyword_matches
from leadgen.sourcing.base import LocationSourcingPlan
from leadgen.sourcing.company_discovery import CompanyCandidate
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead, LeadSource
from tests.test_campaign_deficit_driven_sourcing import _campaign, _pipeline_config, _run
from tests.test_discovery_yield import _ContactOutageAdapter, _unit

CONFIG = Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml"
WEAK = [LeadSource(lead_id="l", source="apify_keyword_leads_finder", ingested_at=now_iso())]


def _campaigns(tmp_path, *, plural=False, broad=False):
    data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    data["evidence_matching"] = {"plural_and_compound_terms": plural,
                                 "broad_campaigns_use_specialist_vocabulary": broad}
    path = tmp_path / "campaigns.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return {c.campaign_id: c for c in load_campaigns(path)[1]}


def _lead(name, domain, industry="Candles & Home Fragrance"):
    return Lead(lead_id="l", status="normalized", created_at=now_iso(), updated_at=now_iso(),
                company_name=name, company_domain=domain, industry=industry)


# --- matcher ------------------------------------------------------------------------

@pytest.mark.parametrize("term, text, expected", [
    ("candle", "diamond candles", True),          # plural
    ("candle", "diamondcandles.com", True),       # run-together, ends with the plural
    ("candle", "candlescience.com", True),        # run-together, starts with the PLURAL
    ("candle", "candlewood suites", False),       # starts with the singular only - a hotel chain
    ("candle", "candlelight concerts", False),
    ("apothecary", "merzapothecary.com", True),
    ("soap", "lehsoap.com", False),               # 4 letters: whole words only
    ("soap", "soapstone countertops", False),
    ("soap", "Halo Soap", True),
    ("scented candle", "Scented Candles Co", True),
    ("e-liquid", "e-liquid.com", True),
    ("bath & body", "Cosset Bath and Body", False),  # "and" is a different word - unchanged
    ("vapor", "evapor plus", False),              # 1 letter left over: "evapor(ative)", not vapor
    ("vapor", "vistavapors", True),
    ("vape", "rvavapes.com", False),              # 4 letters: whole words only
    ("cigar", "jrcigars.com", True),
    ("bath & body", "Bath & Body Works", True),
])
def test_evidence_term_matching(term, text, expected):
    assert evidence_term_matches(term, text) is expected


def test_title_and_exclusion_matching_is_untouched():
    assert keyword_matches("candle", "diamond candles") is False  # the shared whole-word matcher
    assert keyword_matches("IT", "Digital Marketing") is False


# --- campaign config ------------------------------------------------------------------

def test_production_config_has_decision_a_on_and_decision_b_off():
    # 2026-10-28 client decision: A (plural / run-together terms) enabled;
    # B (broad campaigns use specialist vocabulary) NOT enabled yet.
    by_id = {c.campaign_id: c for c in load_campaigns(CONFIG)[1]}
    assert all(c.evidence_plural_and_compound and c.industry_evidence_terms == () for c in by_id.values())
    candles = _lead("diamond candles", "diamondcandles.com")
    assert not _has_insufficient_industry_evidence(candles, by_id["camp-07"], WEAK)
    for cid in ("camp-01", "camp-02", "camp-03", "camp-04"):
        assert _has_insufficient_industry_evidence(candles, by_id[cid], WEAK)


def test_plural_option_accepts_real_candle_companies_for_the_candle_campaign(tmp_path):
    by_id = _campaigns(tmp_path, plural=True)
    for name, domain in (("diamond candles", "diamondcandles.com"), ("renegade candles", "renegadecandles.com"),
                         ("candlescience", "candlescience.com")):
        assert not _has_insufficient_industry_evidence(_lead(name, domain), by_id["camp-07"], WEAK)
    assert _has_insufficient_industry_evidence(_lead("ajs carpet cleaning inc", "ablejan.com"), by_id["camp-07"], WEAK)
    assert _has_insufficient_industry_evidence(_lead("diamond candles", "diamondcandles.com"), by_id["camp-01"], WEAK)


def test_broad_option_uses_the_stamping_specialists_vocabulary_only(tmp_path):
    by_id = _campaigns(tmp_path, broad=True)
    terms = dict(by_id["camp-01"].industry_evidence_terms)
    assert set(terms) == {"Candles & Home Fragrance", "Soap & Bath", "Vape & E-Cigarette", "Tobacco & Smoking"}
    assert dict(by_id["camp-07"].industry_evidence_terms).keys() == {"Candles & Home Fragrance"}

    candle = _lead("keystone candle company", "keystonecandle.com")
    for cid in ("camp-01", "camp-02", "camp-03", "camp-04", "camp-07"):
        assert not _has_insufficient_industry_evidence(candle, by_id[cid], WEAK)
    # the SAME evidence is still required: no vocabulary word -> still rejected
    assert _has_insufficient_industry_evidence(_lead("ajs carpet cleaning inc", "ablejan.com", "Soap & Bath"),
                                               by_id["camp-01"], WEAK)
    # an industry no specialist stamps (the disabled industry pass) stays fail-closed
    assert _has_insufficient_industry_evidence(_lead("burr industries", "burr.com", "Food & Beverage"),
                                               by_id["camp-01"], WEAK)
    # strong provenance is never gated
    strong = [LeadSource(lead_id="l", source="hunter_domain_search", ingested_at=now_iso())]
    assert not _has_insufficient_industry_evidence(_lead("acme", "acme.com"), by_id["camp-01"], strong)


def test_derived_vocabulary_is_limited_to_the_campaigns_own_industries():
    by_id = {c.campaign_id: c for c in with_industry_evidence_terms(load_campaigns(CONFIG)[1])}
    for c in by_id.values():
        assert {i for i, _ in c.industry_evidence_terms} <= set(c.icp_rules.industry_in)


# --- location walk ----------------------------------------------------------------------

def _attempts(conn, unit_id, n, *, when):
    conn.execute("UPDATE location_industry_units SET attempts = ?, last_outcome = 'contact_discovery_unavailable', "
                 "last_attempt_at = ? WHERE id = ?", (n, when, unit_id))
    conn.commit()


def test_a_unit_that_keeps_failing_is_deferred_and_the_walk_moves_on(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles", "Soap"])
        repository.sync_campaigns(conn, [campaign])
        seen = []

        class _Recording(_ContactOutageAdapter):
            def __init__(self, conn, industry):
                super().__init__(conn)
                self.industry = industry

            def fetch(self):
                seen.append(self.industry)
                return super().fetch()

        def factory(location):
            return LocationSourcingPlan(adapters=[_Recording(conn, "Candles"), _Recording(conn, "Soap")],
                                        sourced_scopes=["Candles", "Soap"], skipped_scopes=[])

        pc = dataclasses.replace(_pipeline_config(1), location_unit_retry_limit=2, location_unit_retry_cooldown_days=7)
        _run(conn, factory, campaigns=[campaign], pipeline_config=pc, max_locations=1, max_units_total=1)
        first = seen[-1]
        stuck = _unit(conn, "Los Angeles", first)
        _attempts(conn, stuck["id"], 2, when=now_iso())

        _run(conn, factory, campaigns=[campaign], pipeline_config=pc, max_locations=1, max_units_total=1)
        assert seen[-1] != first  # the deferred unit was skipped, the other one searched
        assert _unit(conn, "Los Angeles", first)["status"] == "pending"  # deferred, never closed

        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        assert repository.deferred_location_unit_industries(
            conn, stuck["location_coverage_id"], retry_limit=2,
            since_iso=(datetime.now(timezone.utc) - timedelta(days=7)).isoformat()) == {first}
        _attempts(conn, stuck["id"], 2, when=old)  # cooldown over -> eligible again
        assert repository.deferred_location_unit_industries(
            conn, stuck["location_coverage_id"], retry_limit=2,
            since_iso=(datetime.now(timezone.utc) - timedelta(days=7)).isoformat()) == set()
    finally:
        conn.close()


def test_retry_limit_zero_keeps_the_previous_behaviour(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        assert repository.deferred_location_unit_industries(conn, 1, retry_limit=0, since_iso=now_iso()) == set()
        assert _pipeline_config(1).location_unit_retry_limit == 0
    finally:
        conn.close()


def test_companies_with_a_domain_are_processed_first(tmp_path):
    from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig

    looked_up, contacted = [], []

    class _Resolver:
        def resolve(self, company):
            looked_up.append(company.name)
            return None

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        companies = [CompanyCandidate(name="No Site Bakery", domain=None, source="overture"),
                     CompanyCandidate(name="Site Bakery", domain="sitebakery.com", source="overture")]
        import leadgen.sourcing.hunter_source_adapter as hsa

        original_discover, original_contact = hsa.discover_companies, hsa.discover_contact
        hsa.discover_companies = lambda *a, **k: companies
        hsa.discover_contact = lambda conn, name, domain, *a, **k: contacted.append(name) or None
        try:
            config = HunterSourceAdapterConfig(
                company_discovery_provider_name="x", company_discovery_provider=None,
                contact_discovery_providers=[], tiers=None, email_finder_provider_name="x",
                email_finder_provider=None, cost_policy=None, domain_resolution_provider=_Resolver())
            HunterSourceAdapter(conn, config).fetch()
        finally:
            hsa.discover_companies, hsa.discover_contact = original_discover, original_contact
        assert contacted == ["Site Bakery"] and looked_up == ["No Site Bakery"]
    finally:
        conn.close()


# --- keyword source: optional known-domain exclusion ---------------------------------

def _source(**kw):
    from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource

    return KeywordLeadsFinderSource(None, actor_id="a", field_map={}, company_keyword_includes=["soap"],
                                    company_name_includes=[], canonical_industry="Soap & Bath", campaign_id="camp-08",
                                    **kw)


def test_known_domains_are_sent_as_exclusions_only_when_given(tmp_path):
    assert "companyDomainExcludes" not in _source()._actor_input()  # default: unchanged input
    got = _source(company_domain_excludes=["HaloSoap.com ", "halosoap.com", "", "lehsoap.com"])._actor_input()
    assert got["companyDomainExcludes"] == ["halosoap.com", "lehsoap.com"]

    assert _source(company_domain_excludes=["https://www.HaloSoap.com/shop", "not a domain"])._actor_input()[
        "companyDomainExcludes"] == ["halosoap.com"]


# --- 2026-10-29: global known-domain exclusion ------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("HaloSoap.com", "halosoap.com"),
    ("  https://www.halosoap.com/shop?x=1 ", "halosoap.com"),
    ("http://halosoap.com:8080/", "halosoap.com"),
    ("halosoap.com.", "halosoap.com"),
    ("halosoap.com#about", "halosoap.com"),
    ("shop.halosoap.com", "shop.halosoap.com"),   # a subdomain is NOT folded into the parent
    ("halosoap.co", "halosoap.co"),               # nor is a different suffix
    ("e-liquid.com", "e-liquid.com"),
    ("not a domain", None),
    ("localhost", None),
    ("", None),
    (None, None),
])
def test_exclusion_domain_normalization(raw, expected):
    from leadgen.sourcing.domain_exclusion import normalize_exclusion_domain

    assert normalize_exclusion_domain(raw) == expected


def test_the_exclusion_list_is_global_and_includes_batch_domains(tmp_path):
    from leadgen.sourcing.domain_exclusion import build_exclusion_list

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        for i, (domain, industry) in enumerate([("HaloSoap.com", "Soap & Bath"), ("halosoap.com", "Soap & Bath"),
                                                ("ecocandleco.com", "Soap & Bath"),       # a candle co stored as soap
                                                ("glow.com", "Candles & Home Fragrance"),
                                                ("acme.com", "Food & Beverage"), ("not a domain", "Gifts")]):
            repository.insert_lead(conn, dataclasses.replace(_lead(f"c{i}", domain, industry), lead_id=f"l{i}"))
        result = build_exclusion_list(conn, ["https://www.newsoap.com/", "glow.com", "???"])
        assert result.domains == ["acme.com", "ecocandleco.com", "glow.com", "halosoap.com", "newsoap.com"]
        assert (result.from_production, result.from_batch, result.dropped_invalid) == (4, 1, 2)
    finally:
        conn.close()
