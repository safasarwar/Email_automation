"""2026-10-27 phrase-mode comparison script (scripts/run_phrase_mode_comparison_20261027.py).

Offline only: a fake Actor runner behind the REAL budget guard, temporary
production/experiment databases, the real config files (so production's
phrase_mode default is checked as it actually is), a canned verifier. No
network, no Google Sheets, no paid call."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config
from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
from leadgen.quarantine.review_queue import quarantine_lead
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.keyword_variations import generate_query_variations, load_keyword_discovery_config
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult
from tests.test_daily_lead_supply import _full_lead

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG = REPO_ROOT / "config"
_NIGHT = datetime(2026, 10, 27, 22, 0)  # Tuesday, outside the 06:00-12:00 window


def _load_script():
    path = REPO_ROOT / "scripts" / "run_phrase_mode_comparison_20261027.py"
    spec = importlib.util.spec_from_file_location("_phrase_exp_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


M = _load_script()
# 2026-10-30: these tests cover the title / name-vocabulary mechanisms, which still
# govern whenever config/campaigns.yaml qualification switches them back on - so they
# run against the real campaigns with the PREVIOUS policy (titles required, no
# homepage-evidence gate). The new policy is covered by tests/test_business_relevance_20261030.py.
CAMPAIGNS = [__import__("dataclasses").replace(c, require_approved_title=True, require_business_evidence=False)
             for c in load_campaigns(CONFIG / "campaigns.yaml")[1]]
REAL_CAMPAIGNS = load_campaigns(CONFIG / "campaigns.yaml")[1]
PIPELINE = load_pipeline_config(CONFIG / "pipeline.yaml")
COST = load_cost_policy(CONFIG / "cost_policy.yaml")
DATA = load_data_policy(CONFIG / "data_policy.yaml")
BUDGET = COST.apify_paid_budgets["token_3"]


def _item(email, company, domain, title="Purchasing Manager", record=None):
    return {"firstName": email.split("@")[0].title(), "lastName": "Test", "title": title, "email": email,
            "emailStatus": "verified", "companyName": company, "companyDomain": domain,
            "linkedinUrl": record or f"https://linkedin.com/in/{email.split('@')[0]}"}


class _Inner:
    """Fake Actor: one queued batch per call; raise_on_call raises instead."""

    def __init__(self, batches, raise_on_call=None):
        self.batches, self.raise_on_call, self.calls = list(batches), raise_on_call, []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append({"input": dict(actor_input), "max_items": max_items, "charge": max_total_charge_usd})
        if self.raise_on_call is not None and len(self.calls) == self.raise_on_call:
            raise OSError("connection reset mid-run")
        return ApifyRunResult(201, self.batches.pop(0) if self.batches else [])


class _Verified:
    def verify(self, email):
        return VerificationCallResult(provider_status="available", raw_status="OK")


@pytest.fixture(autouse=True)
def _mid_budget_period(monkeypatch):
    """2026-11-16: _prod() seeds account spend at the CURRENT time, so in the
    first days of a new 31-day budget period (ideal spend so far ~$0) the
    pace-adjusted cap fell to $0 and these tests failed for a date reason
    alone. Pin "today" to mid-period; production config and code untouched."""
    from datetime import timedelta

    import leadgen.common.apify_paid_budget as apb

    monkeypatch.setattr(apb, "_current_period_start", lambda config, today: today - timedelta(days=15))


def _prod(tmp_path, *, used_cents=157):
    conn = connect(tmp_path / "prod.db")
    init_db(conn)
    repository.sync_campaigns(conn, CAMPAIGNS)
    kd = load_keyword_discovery_config(CONFIG / "keyword_discovery.yaml")
    for c in CAMPAIGNS:
        if c.campaign_id in ("camp-07", "camp-08"):
            repository.sync_query_terms(conn, c.campaign_id,
                                        generate_query_variations(c.leadsfinder_keywords.company_keyword_includes, kd))
    repository.set_quota_pool(conn, "apify_3", "monthly_usage_usd_x100", used=used_cents, limit_value=1900, source="test")
    return conn


def _selector(account="apify_3"):
    return lambda conn, cost_policy: SimpleNamespace(quota_account=account, api_token="tok", cost_policy=cost_policy)


def _pre(prod, *, group=1, exp=None, now=_NIGHT, account="apify_3", kd_path=CONFIG / "keyword_discovery.yaml"):
    return M.preflight_problems(prod, COST, group=group, exp_conn=exp, now_local=now, keyword_config_path=kd_path,
                                account_selector=_selector(account))


def _run(prod, exp, inner, *, reconcile="record", group=1):
    wf = f"wf-test-g{group}"

    def runner_for(cid):
        return BudgetGuardedApifyRunner(inner, prod, BUDGET, COST, run_id=wf, workflow_name=M.WORKFLOW_NAME,
                                        campaign_id=cid, task=M.LEDGER_TASK)

    def record_costs():
        if reconcile != "record":
            return
        for row in repository.list_apify_paid_budget_calls_for_run(prod, wf):
            if row.status == "completed" and row.actual_cost_usd is None:
                repository.record_apify_call_actual_cost(prod, row.id, actual_cost_usd=0.03,
                                                         apify_run_id=f"R{row.id}", source="apify_run_record")

    return M.execute_group(group, prod_conn=prod, exp_conn=exp, campaigns=CAMPAIGNS, pipeline_config=PIPELINE,
                           cost_policy=COST, data_policy=DATA, runner_for=runner_for, reconcile_costs=record_costs,
                           verification=("verification_fallback_chain", _Verified(), {"OK": "verified"}),
                           workflow_run_id=wf)


def _snapshot(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in ("leads", "campaign_assignments", "export_records", "quarantine_entries",
                      "leadsfinder_query_terms", "search_yield_log", "leadsfinder_keyword_slices")}


@pytest.fixture(autouse=True)
def _no_real_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "LOCK_PATHS", (tmp_path / "locks" / "daily.lock", tmp_path / "locks" / "sourcing.lock"))


# --- production default ------------------------------------------------------------

def test_production_phrase_mode_stays_disabled_and_the_experiment_never_edits_config():
    before = (CONFIG / "keyword_discovery.yaml").read_bytes()
    assert load_keyword_discovery_config(CONFIG / "keyword_discovery.yaml").company_keyword_mode is None
    source = Path(M.__file__).read_text(encoding="utf-8")
    assert source.count("write_text(") == 1 and "REPORT_PATH.write_text(" in source  # the report is its only file write
    assert (CONFIG / "keyword_discovery.yaml").read_bytes() == before


def test_preflight_refuses_if_production_phrase_mode_were_enabled(tmp_path):
    prod = _prod(tmp_path)
    kd = tmp_path / "kd.yaml"
    kd.write_text("phrase_mode:\n  enabled: true\n  company_keyword_mode: phrase\n", encoding="utf-8")
    assert any("phrase_mode is ENABLED" in p for p in _pre(prod, kd_path=kd))
    assert _pre(prod) == []  # the real config passes


# --- preflight stop conditions -----------------------------------------------------

def test_preflight_stops_on_wrong_account_window_lock_budget_and_prior_searches(tmp_path):
    prod = _prod(tmp_path)
    assert any("not 'apify_3'" in p for p in _pre(prod, account="apify"))
    assert any("scheduled job's window" in p for p in _pre(prod, now=datetime(2026, 10, 28, 7, 30)))
    M.LOCK_PATHS[0].parent.mkdir(parents=True)
    M.LOCK_PATHS[0].write_text("123", encoding="utf-8")
    assert any("run lock present" in p for p in _pre(prod))
    M.LOCK_PATHS[0].unlink()

    prod.execute("UPDATE leadsfinder_query_terms SET times_searched = 1 WHERE term = 'home fragrance'")
    assert any("already searched in production" in p for p in _pre(prod))

    tight = _prod(tmp_path / "b", used_cents=1490)  # $14.90 spent: $0.20 more would breach the $4 reserve
    assert any("budget projection failed" in p for p in _pre(tight))


def test_preflight_stops_while_an_earlier_experiment_call_has_no_actual_cost(tmp_path):
    prod = _prod(tmp_path)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    out = _run(prod, exp, _Inner([[]]), reconcile="none")
    assert out.stopped_reason.startswith("actual cost could not be recorded")
    assert any("no recorded actual cost" in p for p in _pre(prod, group=2, exp=exp))


# --- the calls themselves ----------------------------------------------------------

def test_each_pair_sends_identical_inputs_except_an_explicit_mode(tmp_path):
    prod = _prod(tmp_path)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    inner = _Inner([[], [], [], []])

    out = _run(prod, exp, inner)

    assert out.stopped_reason is None and len(inner.calls) == 4
    modes = [(c["input"]["companyKeywordIncludes"], c["input"]["companyKeywordMode"]) for c in inner.calls]
    assert modes == [(["home fragrance"], "phrase"), (["home fragrance"], "broad"),
                     (["body wash"], "broad"), (["body wash"], "phrase")]
    for a, b in ((inner.calls[0], inner.calls[1]), (inner.calls[2], inner.calls[3])):
        strip = lambda c: {k: v for k, v in c["input"].items() if k != "companyKeywordMode"}  # noqa: E731
        assert strip(a) == strip(b)
    for c in inner.calls:
        assert c["input"]["resetProgress"] is True and c["input"]["totalResults"] == 15
        assert "companyNameIncludes" not in c["input"] and "personLocationStateIncludes" not in c["input"]
        assert c["charge"] == 0.05 and c["max_items"] == 15
    tasks = {r["task"] for r in prod.execute("SELECT task FROM apify_paid_budget_calls")}
    assert tasks == {M.LEDGER_TASK}


def test_previously_discovered_leads_are_never_processed_and_production_is_untouched(tmp_path):
    prod = _prod(tmp_path)
    old = _full_lead("old1")
    old.email = "buyer@glowcandle.com"
    repository.insert_lead(prod, old)
    quarantine_lead(prod, old, reason_category="suspicious_data", details="open review - must stay open")
    prod.commit()
    before = _snapshot(prod)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    inner = _Inner([
        [_item("buyer@glowcandle.com", "Glow Candle Co", "glowcandle.com"),
         _item("jane@emberwickcandles.com", "Ember Candle Studio", "emberwickcandles.com")],
        [], [], [],
    ])

    _run(prod, exp, inner)

    assert _snapshot(prod) == before  # no lead/assignment/export/review/keyword-statistics change
    classes = dict(exp.execute("SELECT email, classification FROM phrase_experiment_items").fetchall())
    assert classes == {"buyer@glowcandle.com": "previously_discovered", "jane@emberwickcandles.com": "new"}
    assert repository.find_lead_by_email(prod, "jane@emberwickcandles.com") is None
    assert repository.find_lead_by_email(exp, "jane@emberwickcandles.com") is not None
    assert repository.has_open_quarantine_entry(exp, old.lead_id)  # copied, still open, never resolved


def test_a_lead_found_by_both_modes_is_processed_once_and_counted_for_both(tmp_path):
    prod = _prod(tmp_path)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    shared = _item("jane@emberwickcandles.com", "Ember Candle Studio", "emberwickcandles.com")
    _run(prod, exp, _Inner([[shared], [shared], [], []]))

    rows = exp.execute("SELECT classification, lead_id FROM phrase_experiment_items ORDER BY rowid").fetchall()
    assert [r["classification"] for r in rows] == ["new", "seen_in_experiment"]
    assert rows[0]["lead_id"] and rows[0]["lead_id"] == rows[1]["lead_id"]
    assert exp.execute("SELECT COUNT(*) FROM leads WHERE email = 'jane@emberwickcandles.com'").fetchone()[0] == 1

    report = M.build_report(exp, CAMPAIGNS)
    pair = next(p for p in report["pairs"] if p["term"] == "home fragrance")
    assert pair["overlap"] == 1 and pair["conclusive"]
    assert report["totals"]["phrase"]["qualified"] == report["totals"]["broad"]["qualified"] == 1


def test_qualification_comes_from_routing_not_the_keyword_match(tmp_path):
    prod = _prod(tmp_path)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    _run(prod, exp, _Inner([[
        _item("jane@emberwickcandles.com", "Ember Candle Studio", "emberwickcandles.com"),
        _item("hr@acmehome.com", "Acme Home Goods", "acmehome.com", title="HR Manager"),
    ], [], [], []]))

    call = M.build_report(exp, CAMPAIGNS)["calls"][0]
    assert call["new"] == 2 and call["qualified"] == 1
    assert call["rejection_reasons"]  # the HR contact at a non-candle company is rejected, with a reason


def test_a_transport_error_stops_the_group_without_retrying_the_paid_call(tmp_path):
    prod = _prod(tmp_path)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    inner = _Inner([], raise_on_call=1)

    out = _run(prod, exp, inner)

    assert len(inner.calls) == 1 and out.stopped_reason
    assert exp.execute("SELECT status FROM phrase_experiment_calls").fetchone()["status"] == "failed"


def test_the_apify_client_makes_exactly_one_attempt():
    attempts = []

    class _Transport:
        def request(self, *args, **kwargs):
            attempts.append(1)
            raise OSError("timeout")

    with pytest.raises(OSError):
        M.single_attempt_client("tok", _Transport()).run_actor_sync_get_dataset_items(
            "actor", {}, max_items=15, max_total_charge_usd=0.05)
    assert len(attempts) == 1


def test_a_failed_budget_check_stops_before_any_paid_call(tmp_path):
    prod = _prod(tmp_path, used_cents=1490)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    inner = _Inner([])

    out = _run(prod, exp, inner)

    assert inner.calls == [] and "budget check failed" in out.stopped_reason
    assert prod.execute("SELECT COUNT(*) FROM apify_paid_budget_calls").fetchone()[0] == 0


def test_an_incomplete_pair_is_reported_inconclusive(tmp_path):
    prod = _prod(tmp_path)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    _run(prod, exp, _Inner([[]]), reconcile="none")  # first call's cost never recorded -> stop

    pair = next(p for p in M.build_report(exp, CAMPAIGNS)["pairs"] if p["term"] == "home fragrance")
    assert not pair["conclusive"] and pair["problems"]


def test_rerunning_a_group_is_refused(tmp_path):
    prod = _prod(tmp_path)
    exp = M.ensure_experiment_db(prod, tmp_path / "exp.db")
    _run(prod, exp, _Inner([[], [], [], []]))
    assert any("already has experiment calls" in p for p in _pre(prod, exp=exp))


def test_verification_uses_the_free_chain_without_bounceverify(tmp_path):
    exp = connect(tmp_path / "e.db")
    init_db(exp)
    name, chain, _ = M._free_verification_chain(exp, COST)
    assert name == "verification_fallback_chain" and chain.bounceverify_provider is None
