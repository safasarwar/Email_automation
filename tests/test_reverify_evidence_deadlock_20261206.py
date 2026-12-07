"""2026-12-06: the free re-verification step (scripts/run_reverify_stuck_leads.py
--routable-only) deadlocked - homepage evidence is only gathered after a lead
verifies, and a lead is only re-verified once it is routable, which needs
evidence. Real case: 159 temporarily-unverified leads selected 0 every day.

Fix: a lead whose ONLY blocker is a never-checked homepage
(router.blocked_only_by_missing_evidence) gets the pipeline's own free,
cost-policy-gated homepage check first, then is tested again. Real config
files; temporary databases; fake homepage fetcher (no network)."""

from __future__ import annotations

import dataclasses
import importlib.util
from pathlib import Path

from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config
from leadgen.campaigns.router import blocked_only_by_missing_evidence
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead, LeadSource
from leadgen.verification import business_evidence as be
from leadgen.verification.homepage_evidence import HomepageEvidence, extract_evidence

REPO = Path(__file__).resolve().parents[1]
CAMPAIGNS = load_campaigns(REPO / "config" / "campaigns.yaml")[1]
BY_ID = {c.campaign_id: c for c in CAMPAIGNS}
COST = load_cost_policy(REPO / "config" / "cost_policy.yaml")
PIPELINE = load_pipeline_config(REPO / "config" / "pipeline.yaml")
SINCE = "2000-01-01T00:00:00+00:00"

_spec = importlib.util.spec_from_file_location("_reverify_20261206", REPO / "scripts" / "run_reverify_stuck_leads.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

CANDLE_HTML = ("<title>Barn Candle Company</title><meta name='description' "
               "content='Hand-poured candles in square mason jars since 1998'>"
               "<body><h2>Shop All Candles</h2><p>Our hand poured candles. Add to cart.</p></body>")
PLUMBER_HTML = ("<title>Barn Plumbing</title><meta name='description' content='Emergency plumbing repair services'>"
                "<body><h2>Our Services</h2><p>Call us for a free estimate on drain cleaning.</p></body>")


class _Fetcher:
    def __init__(self, results):
        self.results, self.calls = list(results), []

    def fetch(self, domain):
        self.calls.append(domain)
        return self.results.pop(0)


def _stuck_lead(lead_id="l1", domain="barncandles.com", title="Owner", **kw) -> Lead:
    chain = [{"provider": "emailawesome_email_verification", "provider_status": "unavailable", "raw_status": None,
              "reason": "transport_error:ConnectionError", "attempted_at": now_iso()}]
    d = dict(lead_id=lead_id, status="normalized", created_at=now_iso(), updated_at=now_iso(),
             company_name="Barn Candle Company", company_domain=domain, industry="Candles & Home Fragrance",
             country="United States", job_title=title, email=f"x@{domain}", email_verification_status="unknown",
             email_verification_chain=chain)
    d.update(kw)
    return Lead(**d)


def _db(tmp_path, *leads):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, CAMPAIGNS)
    for lead in leads:
        repository.insert_lead(conn, lead)
        repository.insert_lead_source(conn, LeadSource(lead_id=lead.lead_id, source="apify_keyword_leads_finder",
                                                       ingested_at=now_iso()))
    return conn


def _select(conn, fetcher, *, cost=COST, max_leads=40, with_evidence=True):
    return script.select_lead_ids(conn, SINCE, max_leads, routable_for=(CAMPAIGNS, PIPELINE),
                                  evidence_for=(cost, fetcher) if with_evidence else None)


def _sources(lead_id):
    return [LeadSource(lead_id=lead_id, source="apify_keyword_leads_finder", ingested_at=now_iso())]


# --- the narrow router check ---------------------------------------------------------------


def test_missing_evidence_alone_is_recognised_as_the_only_blocker():
    assert blocked_only_by_missing_evidence(_stuck_lead(), BY_ID["camp-07"], _sources("l1"))


def test_any_other_blocker_is_never_reported_as_missing_evidence():
    assert not blocked_only_by_missing_evidence(_stuck_lead(title="HR Manager"), BY_ID["camp-07"], _sources("l1"))
    assert not blocked_only_by_missing_evidence(_stuck_lead(suppressed=True), BY_ID["camp-07"], _sources("l1"))
    assert not blocked_only_by_missing_evidence(_stuck_lead(country="Canada"), BY_ID["camp-07"], _sources("l1"))
    assert not blocked_only_by_missing_evidence(_stuck_lead(), dataclasses.replace(BY_ID["camp-07"], active=False),
                                                _sources("l1"))
    from tests.qualification_helpers import evidence
    rejected = _stuck_lead(business_evidence=evidence("REJECTED", "barncandles.com", ["camp-07"],
                                                      industry="Candles & Home Fragrance"))
    assert not blocked_only_by_missing_evidence(rejected, BY_ID["camp-07"], _sources("l1"))
    review = _stuck_lead(business_evidence=evidence("NEEDS_REVIEW", "barncandles.com", ["camp-07"],
                                                    industry="Candles & Home Fragrance"))
    assert not blocked_only_by_missing_evidence(review, BY_ID["camp-07"], _sources("l1"))


# --- the re-verification selection ----------------------------------------------------------


def test_the_deadlocked_lead_gets_one_free_homepage_check_and_is_then_selected(tmp_path):
    conn = _db(tmp_path, _stuck_lead())
    try:
        fetcher = _Fetcher([extract_evidence("barncandles.com", CANDLE_HTML)])
        assert _select(conn, fetcher) == ["l1"]
        assert fetcher.calls == ["barncandles.com"]
        stored = repository.get_lead(conn, "l1")
        assert stored.business_evidence["qualification"]["camp-07"]["outcome"] == "QUALIFIED"  # persisted
        assert stored.email_verification_status == "unknown"  # selection never verifies or routes anything
        assert _select(conn, _Fetcher([])) == ["l1"]  # next run reuses the stored evidence - no re-fetch
    finally:
        conn.close()


def test_without_the_evidence_step_the_old_deadlock_is_reproduced(tmp_path):
    conn = _db(tmp_path, _stuck_lead())
    try:
        assert _select(conn, None, with_evidence=False) == []
    finally:
        conn.close()


def test_a_homepage_that_does_not_qualify_never_earns_a_verification_credit(tmp_path):
    conn = _db(tmp_path, _stuck_lead())
    try:
        fetcher = _Fetcher([extract_evidence("barncandles.com", PLUMBER_HTML)])
        assert _select(conn, fetcher) == []
        assert fetcher.calls == ["barncandles.com"]
        assert _select(conn, _Fetcher([])) == []  # judged once - not re-fetched every day
    finally:
        conn.close()


def test_an_unreachable_homepage_is_not_evidence(tmp_path):
    conn = _db(tmp_path, _stuck_lead())
    try:
        down = _Fetcher([HomepageEvidence("barncandles.com", "rate_limited", "homepage HTTP 429", attempts=1)])
        assert _select(conn, down) == []
    finally:
        conn.close()


def test_a_lead_blocked_for_another_reason_gets_no_homepage_check(tmp_path):
    conn = _db(tmp_path, _stuck_lead(title="HR Manager"), _stuck_lead("l2", domain="other.com", country="Canada"))
    try:
        fetcher = _Fetcher([])
        assert _select(conn, fetcher) == [] and fetcher.calls == []
    finally:
        conn.close()


def test_a_lead_with_a_real_answer_is_never_considered(tmp_path):
    real = [{"provider": "emailawesome_email_verification", "provider_status": "available", "raw_status": "UNKNOWN",
             "reason": "r", "attempted_at": now_iso()}]
    conn = _db(tmp_path, _stuck_lead(email_verification_chain=real))
    try:
        fetcher = _Fetcher([])
        assert _select(conn, fetcher) == [] and fetcher.calls == []
    finally:
        conn.close()


def test_no_homepage_check_when_the_free_check_is_switched_off_in_cost_policy(tmp_path):
    conn = _db(tmp_path, _stuck_lead())
    providers = dict(COST.providers)
    providers[be.PROVIDER_NAME] = dataclasses.replace(providers[be.PROVIDER_NAME], enabled=False)
    try:
        fetcher = _Fetcher([])
        assert _select(conn, fetcher, cost=dataclasses.replace(COST, providers=providers)) == []
        assert fetcher.calls == []
    finally:
        conn.close()


def test_homepage_checks_per_run_are_capped_at_max_leads(tmp_path):
    leads = [_stuck_lead(f"l{i}", domain=f"barn{i}.com") for i in range(4)]
    conn = _db(tmp_path, *leads)
    try:
        fetcher = _Fetcher([extract_evidence(f"barn{i}.com", PLUMBER_HTML) for i in range(4)])
        assert _select(conn, fetcher, max_leads=2) == []
        assert len(fetcher.calls) == 2
    finally:
        conn.close()
