"""Tests for the one-off controlled camp-06 run (scripts/run_controlled_
camp06_keyword_run_20261019.py) and leadgen/common/apify_paid_budget.py
project_planned_run(). Pure inputs / local SQLite only - no network, no
real Apify call, no paid credit."""

from __future__ import annotations

import dataclasses
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

from leadgen.campaigns.loader import load_cost_policy
from leadgen.common.apify_paid_budget import project_planned_run
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import ApifyPaidBudgetCall

REPO_ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location(
        "_controlled_run_under_test", REPO_ROOT / "scripts" / "run_controlled_camp06_keyword_run_20261019.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _real_policy():
    """The real policy, with the paid-account limits the 2026-10-19 one-off
    was approved under. The live limits were raised on 2026-11-07 ($1.50/day,
    $1.50 and 25 calls per run - client decision), and the one-off correctly refuses to run under it;
    these tests check the script's own logic, not today's live limits."""
    import dataclasses

    policy = load_cost_policy(REPO_ROOT / "config" / "cost_policy.yaml")
    budget = dataclasses.replace(policy.apify_paid_budgets["token_3"], daily_spend_limit_usd=1.0,
                                 max_spend_per_workflow_run_usd=0.75, max_actor_runs_per_workflow=5)
    return dataclasses.replace(policy, apify_paid_budgets={**policy.apify_paid_budgets, "token_3": budget})


_GOOD_USAGE = {
    "apify": {"used_usd": 4.93, "limit_usd": 5.0},
    "apify_2": {"used_usd": 5.16, "limit_usd": 5.0},
    "apify_3": {"used_usd": 0.09, "limit_usd": 19.0},
}
_GOOD_PRICING = {"model": "PAY_PER_EVENT", "max_lead_usd": 0.002, "start_usd": 0.00001, "minimal_max_total_charge_usd": None}
_GOOD_PROJECTION = {"checks": {"reserve_preserved_after_planned_total": True, "planned_total_within_pace_adjusted_daily_cap": True}}


def _evaluate(module, **overrides):
    kwargs = dict(
        today=module.RUN_DATE, marker_exists=False, disk_policy=_real_policy(), pipeline_max_items=15,
        account_usage=_GOOD_USAGE, actor_pricing=_GOOD_PRICING, projection=_GOOD_PROJECTION,
    )
    kwargs.update(overrides)
    return module.evaluate_preflight(**kwargs)


def test_preflight_passes_with_the_real_config_and_good_inputs():
    module = _script()
    assert _evaluate(module) == []


def test_plan_is_exactly_the_four_approved_states_keyword_pass_only_for_camp_06():
    module = _script()
    assert module.STATES == ["Indiana", "Maryland", "Missouri", "Wisconsin"]
    assert module.PLANNED_MAX_CALLS == 4
    args = module.CYCLE_ARGS
    assert "--keyword-pass-only" in args and "--live" in args
    assert args[args.index("--campaigns") + 1] == "camp-06"
    assert args[args.index("--keyword-states") + 1] == "Indiana,Maryland,Missouri,Wisconsin"


def test_refuses_on_any_date_other_than_the_scheduled_one():
    from datetime import date

    module = _script()
    assert any("only valid on" in f for f in _evaluate(module, today=date(2026, 10, 20)))


def test_refuses_a_second_execution():
    module = _script()
    assert any("single run only" in f for f in _evaluate(module, marker_exists=True))


def test_accepts_the_on_disk_flag_in_either_state():
    """2026-10-19: account 3 is now authorized on disk for daily runs - the
    one-off run must not abort because of that (nor if it is re-locked)."""
    module = _script()
    policy = _real_policy()
    for value in (True, False):
        providers = dict(policy.providers)
        providers["apify_token3_paid_discovery"] = dataclasses.replace(
            providers["apify_token3_paid_discovery"], paid_usage_authorized=value)
        assert _evaluate(module, disk_policy=dataclasses.replace(policy, providers=providers)) == []


def test_refuses_if_the_account_3_gate_entry_is_missing():
    module = _script()
    policy = _real_policy()
    providers = {k: v for k, v in policy.providers.items() if k != "apify_token3_paid_discovery"}
    failures = _evaluate(module, disk_policy=dataclasses.replace(policy, providers=providers))
    assert any("missing apify_token3_paid_discovery" in f for f in failures)


def test_refuses_if_any_approved_limit_has_changed():
    module = _script()
    policy = _real_policy()
    budgets = {"token_3": dataclasses.replace(policy.apify_paid_budgets["token_3"], daily_spend_limit_usd=2.0)}
    failures = _evaluate(module, disk_policy=dataclasses.replace(policy, apify_paid_budgets=budgets))
    assert any("daily_spend_limit_usd" in f for f in failures)


def test_refuses_if_account_1_or_2_still_has_room():
    module = _script()
    usage = dict(_GOOD_USAGE, apify={"used_usd": 1.0, "limit_usd": 5.0})
    assert any("apify is NOT exhausted" in f for f in _evaluate(module, account_usage=usage))


def test_refuses_if_account_usage_cannot_be_read():
    module = _script()
    usage = dict(_GOOD_USAGE, apify_2=None)
    assert any("cannot confirm" in f for f in _evaluate(module, account_usage=usage))


def test_refuses_if_the_cap_is_not_guaranteed_server_side():
    module = _script()
    pricing = dict(_GOOD_PRICING, model="PRICE_PER_DATASET_ITEM")
    assert any("not PAY_PER_EVENT" in f for f in _evaluate(module, actor_pricing=pricing))
    assert any("pricing" in f for f in _evaluate(module, actor_pricing=None))


def test_refuses_if_a_full_call_could_exceed_the_005_cap():
    module = _script()
    pricing = dict(_GOOD_PRICING, max_lead_usd=0.004)  # 15 x $0.004 = $0.06 > $0.05
    assert any("could cost" in f for f in _evaluate(module, actor_pricing=pricing))


def test_refuses_if_keyword_batch_size_differs_from_the_plan():
    module = _script()
    assert any("max_items" in f for f in _evaluate(module, pipeline_max_items=30))


def test_refuses_on_any_failed_budget_projection_check():
    module = _script()
    projection = {"checks": {"planned_total_within_pace_adjusted_daily_cap": False}}
    assert any("planned_total_within_pace_adjusted_daily_cap" in f for f in _evaluate(module, projection=projection))


# --- project_planned_run (read-only) ---------------------------------------


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _friday_reservations(conn):
    for hour in (11, 11, 11):
        repository.insert_apify_paid_budget_call(conn, ApifyPaidBudgetCall(
            account_label="apify_3", run_id="fri", workflow_name="wf", campaign_id=None, actor_id="a",
            task="keyword_leads_finder", status="completed", estimated_cost_usd=0.25,
            created_at=datetime(2026, 10, 17, hour, 50, tzinfo=timezone.utc).isoformat(),
        ))


def test_monday_projection_passes_with_fridays_reservations_left_unreconciled(tmp_path):
    conn = _db(tmp_path)
    try:
        _friday_reservations(conn)
        budget = _real_policy().apify_paid_budgets["token_3"]
        projection = project_planned_run(
            conn, budget, planned_calls=4, per_call_usd=0.05,
            as_of=datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc),
        )
        assert all(projection["checks"].values()), projection
        assert projection["spend_so_far_usd"] == 0.75  # Friday's $0.25 reservations kept as-is
        assert projection["today_spend_usd"] == 0.0
        assert projection["planned_total_usd"] == 0.2
    finally:
        conn.close()


def test_projection_writes_no_ledger_row(tmp_path):
    conn = _db(tmp_path)
    try:
        project_planned_run(conn, _real_policy().apify_paid_budgets["token_3"], planned_calls=4, per_call_usd=0.05)
        assert repository.list_apify_paid_budget_calls_since(conn, "apify_3", "2000-01-01") == []
    finally:
        conn.close()


def test_projection_flags_a_breach_of_the_reserve(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.insert_apify_paid_budget_call(conn, ApifyPaidBudgetCall(
            account_label="apify_3", run_id="x", workflow_name="wf", campaign_id=None, actor_id="a", task="t",
            status="completed", estimated_cost_usd=14.9, created_at=datetime(2026, 10, 17, tzinfo=timezone.utc).isoformat(),
        ))
        projection = project_planned_run(
            conn, _real_policy().apify_paid_budgets["token_3"], planned_calls=4, per_call_usd=0.05,
            as_of=datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc),
        )
        assert projection["checks"]["reserve_preserved_after_planned_total"] is False
    finally:
        conn.close()
