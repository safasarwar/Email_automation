"""2026-10-28 replenishment batch script (scripts/run_replenishment_batch_20261028.py).

Offline only: fake Actor behind the REAL budget guard, temporary production
and batch databases, real config files, canned verifier. No network, no
Google Sheets, no paid call."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
from leadgen.sourcing.keyword_variations import load_keyword_discovery_config
from leadgen.storage import repository
from tests.test_daily_lead_supply import _full_lead
from tests.test_phrase_mode_comparison import (
    BUDGET, CAMPAIGNS, CONFIG, COST, DATA, PIPELINE, REAL_CAMPAIGNS, _Inner, _item, _prod, _Verified,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_NIGHT = datetime(2026, 10, 28, 22, 0)
BY_ID = {c.campaign_id: c for c in CAMPAIGNS}


def _load():
    path = REPO_ROOT / "scripts" / "run_replenishment_batch_20261028.py"
    spec = importlib.util.spec_from_file_location("_replenish_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


M = _load()


@pytest.fixture(autouse=True)
def _mid_budget_period(monkeypatch):
    """2026-11-16: these tests seed account spend at the CURRENT time, so on
    the first days of a new 31-day budget period (ideal spend so far ~$0)
    the pace-adjusted cap fell to $0 and every case failed for a date
    reason alone. Pin "today" to mid-period so the tests exercise the batch
    logic they were written for, whatever the real date. Production config
    and code are untouched."""
    from datetime import timedelta

    import leadgen.common.apify_paid_budget as apb

    monkeypatch.setattr(apb, "_current_period_start", lambda config, today: today - timedelta(days=15))


def _known(prod, domain, industry, n):
    lead = _full_lead(f"known{n}")
    lead.company_domain, lead.industry, lead.email = domain, industry, f"buyer@{domain}"
    repository.insert_lead(prod, lead)


def _setup(tmp_path, monkeypatch, *, used_cents=157):
    monkeypatch.setattr(M, "LOCK_PATHS", (tmp_path / "l1.lock", tmp_path / "l2.lock"))
    prod = _prod(tmp_path, used_cents=used_cents)
    _known(prod, "halosoap.com", "Soap & Bath", 1)
    _known(prod, "glowcandle.com", "Candles & Home Fragrance", 2)
    prod.commit()
    return prod, M.ensure_batch_db(prod, tmp_path / "batch.db")


def _execute(prod, batch, inner, *, group="08", settle=True):
    wf = f"wf-{group}"

    def runner_for(cid):
        return BudgetGuardedApifyRunner(inner, prod, BUDGET, COST, run_id=wf, workflow_name=M.WORKFLOW_NAME,
                                        campaign_id=cid, task=M.LEDGER_TASK)

    def reconcile():
        if settle:
            for row in repository.list_apify_paid_budget_calls_for_run(prod, wf):
                if row.status == "completed" and row.actual_cost_usd is None:
                    repository.record_apify_call_actual_cost(prod, row.id, actual_cost_usd=0.03,
                                                             apify_run_id=f"R{row.id}", source="apify_run_record")

    return M.execute_group(group, prod_conn=prod, batch_conn=batch, campaigns=CAMPAIGNS, pipeline_config=PIPELINE,
                           cost_policy=COST, data_policy=DATA, runner_for=runner_for, reconcile_costs=reconcile,
                           verification=("verification_fallback_chain", _Verified(), {"OK": "verified"}),
                           workflow_run_id=wf, actor_id="actor")


def _snapshot(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in ("leads", "campaign_assignments", "export_records", "quarantine_entries",
                      "leadsfinder_query_terms", "search_yield_log")}


def test_the_preview_is_exactly_eight_config_derived_calls_without_phrase_mode(tmp_path, monkeypatch):
    prod, _ = _setup(tmp_path, monkeypatch)
    rows = [r for r in M.preview(prod, BY_ID, load_keyword_discovery_config(CONFIG / "keyword_discovery.yaml"), "actor")
            if not r["live"]]
    assert [(r["campaign"], r["term"]) for r in rows] == [
        ("camp-08", "soap company"), ("camp-08", "handmade soap"), ("camp-08", "bath bomb"),
        ("camp-08", "goat milk soap"), ("camp-07", "candle company"), ("camp-07", "soy candle"),
        ("camp-07", "wax melt"), ("camp-07", "candle"),
        ("camp-07", "candle"), ("camp-07", "candle company"), ("camp-08", "soap company")]  # 2026-10-29 proposed 07b/08b
    for r in rows:
        inp = r["actor_input"]
        assert r["term_from_config"] and inp["totalResults"] == 15 and inp["companyKeywordIncludes"] == [r["term"]]
        assert "companyKeywordMode" not in inp and "resetProgress" not in inp and "companyNameIncludes" not in inp
        assert inp["companyDomainExcludes"].startswith("2 known domains, all campaigns")  # global, not per industry
        assert inp["emailStatusIncludes"] == ["verified"] and inp["personLocationCountryIncludes"] == ["United States"]


def test_known_and_earlier_batch_domains_are_excluded_and_production_is_untouched(tmp_path, monkeypatch):
    prod, batch = _setup(tmp_path, monkeypatch)
    before = _snapshot(prod)
    inner = _Inner([[_item("ann@sudsco.com", "Suds Soap Co", "sudsco.com")], [], [], []])

    out = _execute(prod, batch, inner)

    assert out.stopped_reason is None and len(inner.calls) == 4
    # global: the candle domain is excluded from the soap searches too
    assert inner.calls[0]["input"]["companyDomainExcludes"] == ["glowcandle.com", "halosoap.com"]
    assert inner.calls[1]["input"]["companyDomainExcludes"] == ["glowcandle.com", "halosoap.com", "sudsco.com"]
    assert all(c["charge"] == 0.05 and c["max_items"] == 15 for c in inner.calls)
    assert _snapshot(prod) == before  # no production lead/assignment/export/review/keyword-stat change
    assert repository.find_lead_by_email(prod, "ann@sudsco.com") is None
    assert repository.find_lead_by_email(batch, "ann@sudsco.com") is not None
    assert {r["task"] for r in prod.execute("SELECT task FROM apify_paid_budget_calls")} == {M.LEDGER_TASK}
    report = M.build_report(batch, CAMPAIGNS)
    assert report["totals"]["paid_calls"] == 4 and report["calls"][0]["new"] == 1


def test_a_filter_that_is_not_honoured_stops_the_group_after_one_call(tmp_path, monkeypatch):
    prod, batch = _setup(tmp_path, monkeypatch)
    inner = _Inner([[_item("buyer@halosoap.com", "Halo Soap", "halosoap.com")]])
    out = _execute(prod, batch, inner)
    assert len(inner.calls) == 1 and "domain filter not honoured" in out.stopped_reason


def test_mostly_known_results_stop_the_group_after_one_call(tmp_path, monkeypatch):
    prod, batch = _setup(tmp_path, monkeypatch)
    old = _full_lead("old1")
    old.email = "jo@oldsoap.com"
    repository.insert_lead(prod, old)
    prod.commit()
    batch = M.ensure_batch_db(prod, tmp_path / "batch2.db")
    inner = _Inner([[_item("jo@oldsoap.com", "Old Soap", "oldsoap.com"),
                     _item("kim@newsoap.com", "New Soap", "newsoap.com"),
                     _item("jo@oldsoap.com", "Old Soap", "oldsoap.com")]])
    out = _execute(prod, batch, inner)
    assert len(inner.calls) == 1 and "already in the database" in out.stopped_reason


def test_an_unsettled_cost_stops_the_group(tmp_path, monkeypatch):
    prod, batch = _setup(tmp_path, monkeypatch)
    inner = _Inner([[], [], [], []])
    out = _execute(prod, batch, inner, settle=False)
    assert len(inner.calls) == 1 and "could not be recorded" in out.stopped_reason


def test_a_failed_budget_projection_makes_no_call(tmp_path, monkeypatch):
    prod, batch = _setup(tmp_path, monkeypatch, used_cents=1490)
    inner = _Inner([])
    out = _execute(prod, batch, inner)
    assert inner.calls == [] and "budget check failed" in out.stopped_reason


def test_preflight(tmp_path, monkeypatch):
    prod, batch = _setup(tmp_path, monkeypatch)

    def pre(**kw):
        args = dict(group="08", batch_conn=batch, now_local=_NIGHT, keyword_config_path=CONFIG / "keyword_discovery.yaml",
                    account_selector=lambda c, p: SimpleNamespace(quota_account="apify_3", api_token="t", cost_policy=p),
                    campaigns_by_id=BY_ID, unsettled_costs=lambda: {})
        args.update(kw)
        return M.preflight_problems(prod, COST, **args)

    assert pre() == []
    assert any("not 'apify_3'" in p for p in pre(account_selector=lambda c, p: SimpleNamespace(
        quota_account="apify", api_token="t", cost_policy=p)))
    assert any("window" in p for p in pre(now_local=datetime(2026, 10, 29, 7, 30)))
    assert any("unsettled cost" in p for p in pre(unsettled_costs=lambda: {7: "finished 3s ago"}))
    assert any("reconciliation unavailable" in p for p in pre(unsettled_costs=lambda: None))
    kd = tmp_path / "kd.yaml"
    kd.write_text("phrase_mode:\n  enabled: true\n  company_keyword_mode: phrase\n", encoding="utf-8")
    assert any("phrase_mode is ENABLED" in p for p in pre(keyword_config_path=kd))
    _execute(prod, batch, _Inner([[], [], [], []]))
    assert any("already ran" in p for p in pre())


# --- the 2026-10-28 evidence re-route script ----------------------------------------

def _reroute():
    path = REPO_ROOT / "scripts" / "run_evidence_reroute_20261028.py"
    spec = importlib.util.spec_from_file_location("_reroute_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_reroute_creates_only_evidence_backed_pairs_and_changes_no_lead(tmp_path):
    from leadgen.common.ids import now_iso
    from leadgen.quarantine.review_queue import quarantine_lead
    from leadgen.storage.db import connect, init_db
    from leadgen.storage.models import CampaignAssignment, LeadSource

    R = _reroute()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, CAMPAIGNS)

    def add(lead_id, name, domain, *, review=False):
        lead = _full_lead(lead_id)
        lead.company_name, lead.company_domain, lead.industry = name, domain, "Candles & Home Fragrance"
        lead.email, lead.verified_email, lead.status = f"owner@{domain}", f"owner@{domain}", "unmatched"
        repository.insert_lead(conn, lead)
        repository.insert_lead_source(conn, LeadSource(lead_id=lead_id, source="apify_keyword_leads_finder",
                                                       ingested_at=now_iso(), source_record_id=lead_id,
                                                       raw_payload={"keyword_leads_finder_campaign": "camp-07"}))
        repository.insert_campaign_assignment(conn, CampaignAssignment(
            lead_id=lead_id, campaign_id="camp-07", assignment_status="rejected", created_at=now_iso(),
            score_breakdown={"rejected_reason": "insufficient_evidence"}))
        if review:
            quarantine_lead(conn, repository.get_lead(conn, lead_id), reason_category="suspicious_data", details="x")
        return lead_id

    good = add("g1", "diamond candles", "diamondcandles.com")
    held = add("r1", "renegade candles", "renegadecandles.com", review=True)
    weak = add("w1", "ajs carpet cleaning inc", "ablejan.com")
    statuses = {r[0]: r[1] for r in conn.execute("SELECT lead_id, status FROM leads")}

    pairs = R.plan(conn, CAMPAIGNS, PIPELINE)
    creates = [(p.lead_id, p.destination) for p in pairs if p.decision == "create"]
    assert creates == [(good, "camp-07")]
    assert all(p.lead_id not in (held, weak) for p in pairs)
    assert {p.destination for p in pairs if p.decision == "needs_decision_b"} <= {"camp-01", "camp-02", "camp-03", "camp-04"}

    assert R.apply(conn, pairs, BY_ID, PIPELINE.title_tier_weights) == 1
    assert repository.get_current_assignment(conn, good, "camp-07").assignment_status == "assigned"
    assert {r[0]: r[1] for r in conn.execute("SELECT lead_id, status FROM leads")} == statuses  # no status change
    assert repository.has_open_quarantine_entry(conn, held)  # review entry untouched
    assert R.apply(conn, R.plan(conn, CAMPAIGNS, PIPELINE), BY_ID, PIPELINE.title_tier_weights) == 0  # idempotent
    conn.close()



# --- 2026-10-30 live groups -------------------------------------------------------------

def test_live_groups_use_config_terms_and_no_title_or_seniority_filter(tmp_path, monkeypatch):
    prod, _ = _setup(tmp_path, monkeypatch)
    live = [r for r in M.preview(prod, BY_ID, load_keyword_discovery_config(CONFIG / "keyword_discovery.yaml"), "actor")
            if r["live"]]
    assert {r["group"] for r in live} == {"05L", "06L", "07L", "08L", "07L2", "06L2", "07L3", "06L3"}
    for r in live:
        inp = r["actor_input"]
        assert r["term_from_config"], r["term"]
        assert "personTitleIncludes" not in inp and inp["roleMatchMode"] == "all"
        # 2026-10-30: title-independent - no seniority restriction at all
        assert "seniorityIncludes" not in inp and "seniorityExcludes" not in inp
        assert set(inp["functionExcludes"]) == {"human_resources", "information_technology", "support", "education"}
        assert "companyKeywordMode" not in inp


class _Writer:
    def __init__(self):
        self.rows = []

    def ensure_headers(self, *a, **k):
        return None

    def __getattr__(self, name):
        from leadgen.export.google_sheets import InMemorySheetWriter

        return getattr(self.__dict__.setdefault("_inner", InMemorySheetWriter()), name)


def _execute_live(prod, tracking, inner, writer, *, group="08L", extra=(), unsettled=None):
    wf = f"wf-{group}"

    def runner_for(cid):
        return BudgetGuardedApifyRunner(inner, prod, BUDGET, COST, run_id=wf, workflow_name=M.WORKFLOW_NAME,
                                        campaign_id=cid, task=M.LEDGER_TASK)

    def reconcile():
        for row in repository.list_apify_paid_budget_calls_for_run(prod, wf):
            if row.status == "completed" and row.actual_cost_usd is None:
                repository.record_apify_call_actual_cost(prod, row.id, actual_cost_usd=0.03,
                                                         apify_run_id=f"R{row.id}", source="apify_run_record")

    live = {"pipeline_conn": prod, "sheet_writer": writer, "role_filter": M.LIVE_ROLE_FILTER,
            "extra_batch_paths": list(extra)}
    if unsettled is not None:
        live["unsettled"] = unsettled
    return M.execute_group(group, prod_conn=prod, batch_conn=tracking, campaigns=REAL_CAMPAIGNS, pipeline_config=PIPELINE,
                           cost_policy=COST, data_policy=DATA, runner_for=runner_for, reconcile_costs=reconcile,
                           verification=("verification_fallback_chain", _Verified(), {"OK": "verified"}),
                           workflow_run_id=wf, actor_id="actor", live=live)


def test_live_mode_writes_to_production_and_excludes_earlier_batch_domains(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, isolated = _setup(tmp_path, monkeypatch)
    isolated.execute("INSERT INTO batch_calls (group_id, campaign_id, term, call_order, workflow_run_id, status, "
                     "actor_input_json, started_at) VALUES ('08','camp-08','t',1,'w','completed','{}','x')")
    isolated.execute("INSERT INTO batch_items (call_id, company_domain, classification, domain_was_excluded) "
                     "VALUES (1, 'paidbefore.com', 'new', 0)")
    isolated.commit()
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    inner = _Inner([[_item("ann@sudsco.com", "Suds Soap Co", "sudsco.com")], [], []])
    writer = InMemorySheetWriter()

    out = _execute_live(prod, tracking, inner, writer, extra=[tmp_path / "batch.db"])

    sent = inner.calls[0]["input"]
    assert "paidbefore.com" in sent["companyDomainExcludes"] and "halosoap.com" in sent["companyDomainExcludes"]
    assert "personTitleIncludes" not in sent and sent["roleMatchMode"] == "all"
    lead = repository.find_lead_by_email(prod, "ann@sudsco.com")
    assert lead is not None  # LIVE: the lead is in production, not in an isolated copy
    # the keyword-sourced lead has no homepage evidence in this offline test, so it is
    # rejected as unconfirmed - never exported on its name
    assert not writer.rows
    assert repository.get_current_assignment(prod, lead.lead_id, "camp-08").score_breakdown["rejected_reason"] \
        in ("business_evidence_unconfirmed", "qualification_needs_review")  # 2026-11-19
    assert "in a row produced no new lead" in out.stopped_reason and len(inner.calls) == 3


def test_live_mode_exports_a_lead_whose_homepage_shows_the_product(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter
    from leadgen.verification import business_evidence as be
    from leadgen.verification.homepage_evidence import HomepageEvidence

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")

    class _Fetcher:
        def __init__(self, conn=None, *a, **k):
            self.conn = conn

        def fetch(self, domain):
            # 2026-11-19: a v2 read of the site, cached like the real fetcher
            # does (the export gate re-derives qualification from the cache)
            from tests.qualification_helpers import seed_site
            seed_site(self.conn, domain, "soap", name="Suds Soap Co")
            from leadgen.verification.homepage_evidence import extract_evidence
            return extract_evidence(domain, "<title>Handmade Bar Soap | Suds Soap Co</title><body><p>We make every "
                                    "bar soap and bath bomb by hand. Shop now. Add to cart.</p></body>")

    import leadgen.verification.homepage_evidence as he
    monkeypatch.setattr(he, "HomepageFetcher", _Fetcher)
    inner = _Inner([[_item("ann@sudsco.com", "Suds Soap Co", "sudsco.com", title="Marketing Coordinator")], [], []])
    writer = InMemorySheetWriter()

    _execute_live(prod, tracking, inner, writer)

    lead = repository.find_lead_by_email(prod, "ann@sudsco.com")
    assert lead.business_evidence["outcome"] == "relevant"
    assert repository.get_current_assignment(prod, lead.lead_id, "camp-08").assignment_status == "exported"
    assert sum(len(v) for v in writer.rows.values()) == 1  # exported once, despite a non-preferred title
    assert be.PROVIDER_NAME


# --- 2026-10-30 resuming an interrupted live call -------------------------------------------

def test_an_interrupted_call_is_finished_from_stored_results_without_a_new_paid_call(tmp_path, monkeypatch):
    import json as _json

    from leadgen.export.google_sheets import InMemorySheetWriter
    from leadgen.sourcing.apify_client import HttpResponse
    from leadgen.storage.models import ApifyPaidBudgetCall

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    tracking.execute("INSERT INTO batch_calls (group_id, campaign_id, term, call_order, workflow_run_id, status, "
                     "actor_input_json, started_at) VALUES ('07L','camp-07','candle',1,'wf-x','started',?, 'x')",
                     (_json.dumps({"companyDomainExcludes": ["halosoap.com"]}),))
    tracking.commit()
    lid = repository.insert_apify_paid_budget_call(prod, ApifyPaidBudgetCall(
        account_label="apify_3", run_id="wf-x", workflow_name="w", campaign_id="camp-07", actor_id="a",
        task=M.LEDGER_TASK, status="completed", estimated_cost_usd=0.05, created_at="2026-10-30T10:00:00+00:00"))
    repository.record_apify_call_actual_cost(prod, lid, actual_cost_usd=0.03001, apify_run_id="RUN1",
                                             source="apify_run_record")
    items = [_item("ann@glowwick.com", "Glow Wick Candles", "glowwick.com")]

    class _Transport:
        def __init__(self):
            self.urls = []

        def request(self, method, url, **kw):
            self.urls.append((method, url))
            assert method == "GET"  # reads only - never starts an Actor
            if url.endswith("/actor-runs/RUN1"):
                return HttpResponse(200, {"data": {"defaultDatasetId": "DS1"}})
            return HttpResponse(200, items)

    transport = _Transport()
    writer = InMemorySheetWriter()
    live = {"pipeline_conn": prod, "sheet_writer": writer, "role_filter": M.LIVE_ROLE_FILTER, "extra_batch_paths": []}
    out = M.resume_call(1, prod_conn=prod, batch_conn=tracking, transport=transport, token="t",
                        campaigns=REAL_CAMPAIGNS, pipeline_config=PIPELINE, cost_policy=COST, data_policy=DATA,
                        verification=("verification_fallback_chain", _Verified(), {"OK": "verified"}), live=live)

    assert out["items"] == 1 and out["cost_usd"] == 0.03001
    assert [m for m, _ in transport.urls] == ["GET", "GET"]
    assert repository.find_lead_by_email(prod, "ann@glowwick.com") is not None
    call = tracking.execute("SELECT status, actual_cost_usd FROM batch_calls WHERE id = 1").fetchone()
    assert tuple(call) == ("completed", 0.03001)
    with pytest.raises(SystemExit):  # nothing left to resume - never processed twice
        M.resume_call(1, prod_conn=prod, batch_conn=tracking, transport=transport, token="t",
                      campaigns=REAL_CAMPAIGNS, pipeline_config=PIPELINE, cost_policy=COST, data_policy=DATA,
                      verification=("verification_fallback_chain", _Verified(), {"OK": "verified"}), live=live)


def test_a_resumed_group_skips_completed_terms_and_refuses_while_a_call_is_unfinished(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    tracking.execute("INSERT INTO batch_calls (group_id, campaign_id, term, call_order, workflow_run_id, status, "
                     "actor_input_json, started_at) VALUES ('08L','camp-08','soap company',1,'w','started','{}','x')")
    tracking.commit()

    def pre(**kw):
        return M.preflight_problems(prod, COST, group="08L", batch_conn=tracking, now_local=_NIGHT,
                                    keyword_config_path=CONFIG / "keyword_discovery.yaml",
                                    account_selector=lambda c, p: SimpleNamespace(quota_account="apify_3", api_token="t",
                                                                                  cost_policy=p),
                                    campaigns_by_id=BY_ID, unsettled_costs=lambda: {}, **kw)

    assert any("unfinished call" in p for p in pre(resume=True))
    tracking.execute("UPDATE batch_calls SET status = 'completed'")
    tracking.commit()
    assert pre(resume=True) == [] and any("already ran" in p for p in pre())

    inner = _Inner([[], [], []])
    _execute_live(prod, tracking, inner, InMemorySheetWriter(), group="08L")
    assert [c["input"]["companyKeywordIncludes"] for c in inner.calls] == [["soap"], ["bath and body"]]  # then 2 empty -> stop


# --- 2026-11-02 batch: hard $0.30 cap, per-call settlement + domain-filter checks ---------------

def _prior_call(tracking, group, status, actual):
    tracking.execute("INSERT INTO batch_calls (group_id, campaign_id, term, call_order, workflow_run_id, status, "
                     "actual_cost_usd, actor_input_json, started_at) VALUES (?, 'camp-06', 'cigar', 1, 'w', ?, ?, "
                     "'{}', 'x')", (group, status, actual))
    tracking.commit()


def test_the_batch_cap_stops_before_a_call_that_could_exceed_it(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    _prior_call(tracking, "06L2", "completed", 0.27)  # 0.27 + up to 0.05 > 0.30
    inner = _Inner([[_item("a@newcandle.com", "New Candle Co", "newcandle.com")]])
    out = _execute_live(prod, tracking, inner, InMemorySheetWriter(), group="07L2", unsettled=lambda: {})
    assert inner.calls == [] and "batch cap" in out.stopped_reason


def test_a_call_without_a_settled_cost_counts_at_the_full_per_call_cap(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    for _ in range(5):
        _prior_call(tracking, "06L2", "failed", None)  # 5 x 0.05 = 0.25 counted
    inner = _Inner([[_item("a@newcandle.com", "New Candle Co", "newcandle.com")],
                    [_item("b@othercandle.com", "Other Candle Co", "othercandle.com")]])
    out = _execute_live(prod, tracking, inner, InMemorySheetWriter(), group="07L2", unsettled=lambda: {})
    assert len(inner.calls) == 1  # 0.25 + 0.05 fits; then 0.25 + 0.03 + 0.05 does not
    assert "batch cap" in out.stopped_reason
    assert M.batch_spent_usd(tracking, M.BATCHES["20261102"]["groups"]) <= M.BATCHES["20261102"]["cap_usd"]


@pytest.mark.parametrize("pending", [{7: "run not settled"}, None])
def test_an_unsettled_or_unknown_earlier_cost_stops_before_the_call(tmp_path, monkeypatch, pending):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    inner = _Inner([[_item("a@newcandle.com", "New Candle Co", "newcandle.com")]])
    out = _execute_live(prod, tracking, inner, InMemorySheetWriter(), group="06L2", unsettled=lambda: pending)
    assert inner.calls == [] and "unsettled" in out.stopped_reason


def test_settlement_is_rechecked_before_every_call(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, _ = _setup(tmp_path, monkeypatch)
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    answers = iter([{}, {9: "pending"}])
    inner = _Inner([[_item("a@newcandle.com", "New Candle Co", "newcandle.com")],
                    [_item("b@othercandle.com", "Other Candle Co", "othercandle.com")]])
    out = _execute_live(prod, tracking, inner, InMemorySheetWriter(), group="07L2", unsettled=lambda: next(answers))
    assert len(inner.calls) == 1 and "unsettled" in out.stopped_reason


def test_a_result_at_an_excluded_domain_on_a_later_call_stops_the_batch(tmp_path, monkeypatch):
    from leadgen.export.google_sheets import InMemorySheetWriter

    prod, _ = _setup(tmp_path, monkeypatch)  # halosoap.com is a known production domain
    tracking = M.ensure_tracking_db(prod, tmp_path / "live.db")
    inner = _Inner([[_item("a@newcandle.com", "New Candle Co", "newcandle.com")],
                    [_item("x@halosoap.com", "Halo Soap", "halosoap.com")]])
    out = _execute_live(prod, tracking, inner, InMemorySheetWriter(), group="07L2", unsettled=lambda: {})
    assert len(inner.calls) == 2 and "domain filter not honoured" in out.stopped_reason


def test_only_the_approved_terms_are_in_the_capped_batch():
    batch = M.BATCHES["20261102"]
    assert batch["cap_usd"] == 0.30
    assert {(M.GROUPS[g][0], tuple(M.GROUPS[g][1])) for g in batch["groups"]} == {
        ("camp-07", ("candle", "candle company")), ("camp-06", ("cigar",))}
    assert all(M.is_live_group(g) for g in batch["groups"])
