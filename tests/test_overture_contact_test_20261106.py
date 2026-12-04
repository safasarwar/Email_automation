"""2026-11-06 compliant supply test: free Overture discovery + free homepage
evidence BEFORE any paid contact search, then contacts only at the vetted
domains (companyDomainIncludes) through the existing batch machinery and
its caps. Fakes only - no Overture/S3, no website, no Apify, no Sheets."""

from __future__ import annotations

import sqlite3

import pytest

import scripts.run_overture_contact_test_20261106 as T
from leadgen.sourcing.overture_places_company_discovery import OverturePlaceRow
from leadgen.verification.homepage_evidence import HomepageEvidence
from tests.test_replenishment_batch_20261028 import (  # noqa: F401 - shared harness
    REAL_CAMPAIGNS, M, _execute_live, _Inner, _item, _setup,
    _mid_budget_period,  # 2026-11-16: autouse - the shared harness seeds spend "now" (see that fixture)
)

BY_ID = {c.campaign_id: c for c in REAL_CAMPAIGNS}
MAPPING = {"Candles & Home Fragrance": ["candle_store"], "Vape & E-Cigarette": ["e_cigarette_store"],
           "Tobacco & Smoking": ["tobacco_shop"]}


# --- adapter ----------------------------------------------------------------------------------

def test_domain_includes_are_sent_strict_and_results_outside_them_are_counted():
    from leadgen.sourcing.apify_company_discovery import ApifyRunResult
    from scripts.run_location_sourcing_cycle import _KEYWORD_LEADS_FINDER_FIELD_MAP

    class _R:
        def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
            self.input = actor_input
            return ApifyRunResult(201, [_item("a@glowcandle.com", "Glow", "glowcandle.com"),
                                        _item("b@other.com", "Other", "other.com")])

    r = _R()
    adapter = M.build_adapter(r, BY_ID["camp-07"], "domains:camp-07:glowcandle.com", ["known.com"], "actor",
                              role_filter=M.LIVE_ROLE_FILTER, domain_chunk=["GlowCandle.com", "wickco.com"])
    adapter.fetch()
    assert r.input["companyDomainIncludes"] == ["glowcandle.com", "wickco.com"]
    assert r.input["companyDomainMatchMode"] == "strict" and r.input["companyDomainExcludes"] == ["known.com"]
    assert "companyKeywordIncludes" not in r.input and "personTitleIncludes" not in r.input
    assert "seniorityIncludes" not in r.input and r.input["functionExcludes"]
    assert adapter.outside_include_hits == 1
    assert _KEYWORD_LEADS_FINDER_FIELD_MAP  # field map unchanged


# --- free discovery ---------------------------------------------------------------------------

class _Transport:
    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    def fetch_rows(self, *, bbox, categories, limit):
        self.calls += 1
        return [r for r in self.rows if r.category in categories]


class _Fetcher:
    def __init__(self):
        self.calls = []

    def fetch(self, domain):
        self.calls.append(domain)
        return HomepageEvidence(domain, "ok", title=domain)


def _classify(ev, industry):
    from types import SimpleNamespace

    good = ev.domain.startswith("good")
    return SimpleNamespace(outcome="relevant" if good else "uncertain", reason="test")


def _row(name, site, category="candle_store", conf=0.9, status="open"):
    return OverturePlaceRow(gers_id=f"g-{name}", name=name, category=category, confidence=conf,
                            websites=[site] if site else [], operating_status=status)


def _test_db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "t.db"))
    conn.executescript(T._SCHEMA)
    return conn


def test_discovery_checks_only_new_company_websites_and_keeps_relevant(tmp_path):
    test_conn = _test_db(tmp_path)
    rows = [_row("Good Candle Co", "https://goodcandle.com"), _row("Plain Candles", "plaincandles.com"),
            _row("Known Candle", "knowncandle.com"), _row("FB Candle", "https://facebook.com/fbcandle"),
            _row("No Site Candle", None), _row("Closed Candle", "goodclosed.com", status="closed"),
            _row("Low Conf", "goodlow.com", conf=0.2)]
    fetcher = _Fetcher()
    out = T.discover(None, test_conn, BY_ID, transport=_Transport(rows), fetcher=fetcher, classify=_classify,
                     metros={"Portland": [0, 0, 1, 1]}, mapping=MAPPING, require_name_evidence=set(),
                     known={"knowncandle.com"}, sleep=lambda s: None)
    assert sorted(fetcher.calls) == ["goodcandle.com", "plaincandles.com"]  # known/platform/closed/low/none skipped
    assert out["camp-07"] == {"relevant": 1, "checked": 2}
    again = _Fetcher()
    T.discover(None, test_conn, BY_ID, transport=_Transport(rows), fetcher=again, classify=_classify,
               metros={"Portland": [0, 0, 1, 1]}, mapping=MAPPING, require_name_evidence=set(), known=set(),
               sleep=lambda s: None)
    assert again.calls == []  # resumable: metro already done, nothing re-read


def test_name_evidence_is_required_where_the_config_says_so(tmp_path):
    test_conn = _test_db(tmp_path)
    rows = [_row("Joe's Corner Store", "goodcorner.com", category="e_cigarette_store"),
            _row("Cloud Vape Shop", "goodcloudvape.com", category="e_cigarette_store")]
    fetcher = _Fetcher()
    T.discover(None, test_conn, BY_ID, transport=_Transport(rows), fetcher=fetcher, classify=_classify,
               metros={"Austin": [0, 0, 1, 1]}, mapping=MAPPING, require_name_evidence={"Vape & E-Cigarette"},
               known=set(), sleep=lambda s: None)
    assert fetcher.calls == ["goodcloudvape.com"]


def test_soap_uses_the_documented_closest_real_categories():
    assert T.campaign_categories(BY_ID["camp-08"], MAPPING) == T.SOAP_TEST_CATEGORIES
    assert T.campaign_categories(BY_ID["camp-07"], MAPPING) == ["candle_store"]


@pytest.mark.parametrize("domain,platform", [("facebook.com", True), ("shop.etsy.com", True),
                                             ("glowcandle.com", False), ("notfacebook.com", False)])
def test_platform_domains_are_never_treated_as_a_company_website(domain, platform):
    assert T.is_platform_domain(domain) is platform


# --- paid plan --------------------------------------------------------------------------------

def test_the_plan_chunks_only_relevant_unsearched_domains_with_unique_terms(tmp_path):
    test_conn = _test_db(tmp_path)
    for i in range(23):
        test_conn.execute("INSERT INTO overture_domains (campaign_id, domain, outcome, checked_at, called) "
                          "VALUES ('camp-07', ?, 'relevant', ?, 0)", (f"c{i:02d}.com", f"2026-11-06T00:{i:02d}"))
    test_conn.execute("INSERT INTO overture_domains (campaign_id, domain, outcome, checked_at) "
                      "VALUES ('camp-07', 'meh.com', 'uncertain', 'x')")
    test_conn.execute("INSERT INTO overture_domains (campaign_id, domain, outcome, checked_at, called) "
                      "VALUES ('camp-07', 'done.com', 'relevant', 'a', 1)")
    plan = T.plan_groups(test_conn)
    cid, terms, chunks = plan["OV07"]
    assert cid == "camp-07" and [len(chunks[t]) for t in terms] == [10, 10, 3]
    assert len(set(terms)) == 3 and all(t.startswith("domains:camp-07:") for t in terms)
    flat = [d for t in terms for d in chunks[t]]
    assert "meh.com" not in flat and "done.com" not in flat


def test_domain_groups_share_the_batch_cap_and_stop_on_results_outside_the_domains(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    plan = {"OV07": ("camp-07", ["domains:camp-07:glowcandle.com", "domains:camp-07:wickco.com"],
                     {"domains:camp-07:glowcandle.com": ["glowcandle.com"], "domains:camp-07:wickco.com": ["wickco.com"]})}
    monkeypatch.setattr(T, "batch", M)  # the harness's own copy of the batch module
    monkeypatch.setattr(M, "GROUPS", dict(M.GROUPS))
    monkeypatch.setattr(M, "BATCHES", dict(M.BATCHES))
    T.register_plan(plan, 1.00)
    assert M.is_live_group("OV07") is False  # never runnable through the batch script's own CLI

    inner = _Inner([[_item("x@stranger.com", "Stranger", "stranger.com")]])  # outside the requested domain
    live_chunks = plan["OV07"][2]
    original = M.build_adapter

    def with_chunks(runner, campaign, term, excluded, actor_id, role_filter=None, domain_chunk=None):
        return original(runner, campaign, term, excluded, actor_id, role_filter, domain_chunk=live_chunks.get(term))

    monkeypatch.setattr(M, "build_adapter", with_chunks)
    out = _execute_live(prod, tracking, inner, InMemorySheetWriter(), group="OV07", unsettled=lambda: {})
    assert len(inner.calls) == 1 and "include filter not honoured" in out.stopped_reason

    tracking.execute("INSERT INTO batch_calls (group_id, campaign_id, term, call_order, workflow_run_id, status, "
                     "actual_cost_usd, actor_input_json, started_at) VALUES ('OV07','camp-07','t',9,'w','completed',"
                     "0.97,'{}','x')")
    tracking.commit()
    capped = _Inner([[_item("a@wickco.com", "Wick Co", "wickco.com")]])
    out = _execute_live(prod, tracking, capped, InMemorySheetWriter(), group="OV07", unsettled=lambda: {})
    assert capped.calls == [] and "batch cap" in out.stopped_reason


def test_the_cap_can_never_be_raised_above_the_approved_dollar():
    with pytest.raises(SystemExit):
        T.main(["--execute", "--cap", "1.5"])
