"""Real tests for leadgen/common/apify_paid_budget.py (2026-10-17
"cost-conscious $19/month paid Apify account" requirement). Every test
uses a real on-disk SQLite DB (via connect()/init_db()) and a fake
ApifyRunner - no real network call or real Apify credential anywhere in
this file, and no paid credit is ever consumed by running this suite.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from leadgen.campaigns.schema import ApifyPaidBudgetConfig, CostPolicyConfig, CostPolicyProvider
from leadgen.common.apify_paid_budget import (
    BudgetGuardedApifyRunner,
    authorize_and_reserve,
    resolve_call,
)
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _budget_config(**overrides) -> ApifyPaidBudgetConfig:
    defaults = dict(
        account_label="apify_token_3",
        enabled=True,
        period_start_date="2026-10-01",
        period_length_days=30,
        monthly_budget_usd=19.0,
        reserve_usd=4.0,
        max_spend_per_actor_run_usd=0.25,
        max_spend_per_workflow_run_usd=0.75,
        daily_spend_limit_usd=1.0,
        max_actor_runs_per_workflow=5,
    )
    defaults.update(overrides)
    return ApifyPaidBudgetConfig(**defaults)


def _cost_policy(*, authorized: bool = True) -> CostPolicyConfig:
    return CostPolicyConfig(providers={
        "apify_token3_paid_discovery": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=authorized,
        ),
    })


def _as_of(day_offset: int = 0, hour: int = 12) -> datetime:
    """A fixed moment `day_offset` days into the default config's period
    (period_start_date="2026-10-01")."""
    return datetime(2026, 10, 1, hour, 0, 0, tzinfo=timezone.utc) + timedelta(days=day_offset)


# --- the account-level on/off switch (cost_policy gate) -----------------


def test_blocks_when_paid_usage_not_authorized(tmp_path):
    conn = _db(tmp_path)
    try:
        decision = authorize_and_reserve(
            conn, _budget_config(), _cost_policy(authorized=False),
            run_id="r1", workflow_name="wf", campaign_id=None, actor_id="a1", task="t",
            estimated_cost_usd=0.10,
        )
        assert decision.allowed is False
        assert decision.reason == "cost_policy:paid_not_authorized"
        # CLAUDE.md §7 - even a block is recorded, never silently skipped.
        assert decision.ledger_id is not None
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        assert row.status == "blocked"
    finally:
        conn.close()


def test_blocks_when_budget_definition_disabled(tmp_path):
    conn = _db(tmp_path)
    try:
        decision = authorize_and_reserve(
            conn, _budget_config(enabled=False), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id=None, actor_id="a1", task="t",
            estimated_cost_usd=0.10,
        )
        assert decision.allowed is False
        assert decision.reason == "budget_disabled"
    finally:
        conn.close()


def test_never_sets_authorization_itself(tmp_path):
    """This module must never grant its own cost_policy approval - a
    structural guarantee, not just a behavioral one: it never takes a
    cost_policy it could mutate and persist, and nothing it does writes
    to config/cost_policy.yaml."""
    conn = _db(tmp_path)
    try:
        cost_policy_before = _cost_policy(authorized=False)
        authorize_and_reserve(
            conn, _budget_config(), cost_policy_before,
            run_id="r1", workflow_name="wf", campaign_id=None, actor_id="a1", task="t",
            estimated_cost_usd=0.10,
        )
        assert cost_policy_before.providers["apify_token3_paid_discovery"].paid_usage_authorized is False
    finally:
        conn.close()


# --- basic allow path -----------------------------------------------------


def test_allows_first_call_within_every_limit(tmp_path):
    conn = _db(tmp_path)
    try:
        decision = authorize_and_reserve(
            conn, _budget_config(), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id="camp-05", actor_id="a1", task="company_discovery",
            estimated_cost_usd=0.10, as_of=_as_of(0),
        )
        assert decision.allowed is True
        assert decision.reason is None
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        assert row.status == "reserved"
        assert row.campaign_id == "camp-05"
        assert row.estimated_cost_usd == 0.10
    finally:
        conn.close()


# --- reserve enforcement ---------------------------------------------------


def test_reserve_protected_blocks_a_call_that_would_dip_below_reserve(tmp_path):
    conn = _db(tmp_path)
    try:
        # monthly_budget=19, reserve=4 -> at most 15 may ever be spent.
        # Record prior spend of 14.95 already committed this period.
        repository.insert_apify_paid_budget_call(
            conn, __import__("leadgen.storage.models", fromlist=["ApifyPaidBudgetCall"]).ApifyPaidBudgetCall(
                account_label="apify_token_3", run_id="prior", workflow_name="wf", campaign_id=None,
                actor_id="a0", task="t", status="completed", estimated_cost_usd=14.95,
                created_at=_as_of(0).isoformat(),
            ),
        )
        decision = authorize_and_reserve(
            conn, _budget_config(), _cost_policy(),
            run_id="r2", workflow_name="wf", campaign_id=None, actor_id="a1", task="t",
            estimated_cost_usd=0.10, as_of=_as_of(1),
        )
        assert decision.allowed is False
        assert decision.reason == "reserve_protected"
    finally:
        conn.close()


def test_reserve_not_triggered_when_comfortably_within_budget(tmp_path):
    conn = _db(tmp_path)
    try:
        decision = authorize_and_reserve(
            conn, _budget_config(), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id=None, actor_id="a1", task="t",
            estimated_cost_usd=0.05, as_of=_as_of(0),
        )
        assert decision.allowed is True
    finally:
        conn.close()


# --- per-run limit ----------------------------------------------------------


def test_per_run_limit_blocks_a_single_call_exceeding_the_cap(tmp_path):
    conn = _db(tmp_path)
    try:
        decision = authorize_and_reserve(
            conn, _budget_config(max_spend_per_actor_run_usd=0.25), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id=None, actor_id="a1", task="t",
            estimated_cost_usd=0.30, as_of=_as_of(0),
        )
        assert decision.allowed is False
        assert decision.reason == "exceeds_per_run_limit"
    finally:
        conn.close()


# --- per-workflow caps (concurrent/overlapping workflow protection) --------


def test_per_workflow_dollar_cap_blocks_a_second_call_in_the_same_workflow(tmp_path):
    conn = _db(tmp_path)
    try:
        config = _budget_config(max_spend_per_actor_run_usd=0.25, max_spend_per_workflow_run_usd=0.30)
        first = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="same-run", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.20, as_of=_as_of(0),
        )
        assert first.allowed is True
        resolve_call(conn, first.ledger_id, status="completed", actual_cost_usd=0.20)

        second = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="same-run", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.20, as_of=_as_of(0),
        )
        assert second.allowed is False
        assert second.reason == "exceeds_per_workflow_limit"
    finally:
        conn.close()


def test_per_workflow_max_runs_cap_blocks_after_the_configured_count(tmp_path):
    conn = _db(tmp_path)
    try:
        config = _budget_config(max_actor_runs_per_workflow=2, max_spend_per_workflow_run_usd=10.0)
        for _ in range(2):
            decision = authorize_and_reserve(
                conn, config, _cost_policy(), run_id="same-run", workflow_name="wf", campaign_id=None,
                actor_id="a1", task="t", estimated_cost_usd=0.01, as_of=_as_of(0),
            )
            assert decision.allowed is True
            resolve_call(conn, decision.ledger_id, status="completed", actual_cost_usd=0.01)

        third = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="same-run", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.01, as_of=_as_of(0),
        )
        assert third.allowed is False
        assert third.reason == "exceeds_max_runs_per_workflow"
    finally:
        conn.close()


def test_different_workflow_runs_are_tracked_independently(tmp_path):
    """Two overlapping/concurrent workflow invocations (different run_ids)
    must never share - or let one silently consume - the other's
    per-workflow allowance."""
    conn = _db(tmp_path)
    try:
        config = _budget_config(max_spend_per_workflow_run_usd=0.30, max_spend_per_actor_run_usd=0.25)
        d1 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="run-A", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.20, as_of=_as_of(0),
        )
        resolve_call(conn, d1.ledger_id, status="completed", actual_cost_usd=0.20)

        d2 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="run-B", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.20, as_of=_as_of(0),
        )
        assert d2.allowed is True  # run-B's own workflow total is still 0 so far
    finally:
        conn.close()


# --- daily limit + pacing ---------------------------------------------------


def test_daily_limit_blocks_once_todays_spend_reaches_the_cap(tmp_path):
    conn = _db(tmp_path)
    try:
        config = _budget_config(daily_spend_limit_usd=0.20, max_spend_per_actor_run_usd=0.20, max_spend_per_workflow_run_usd=1.0)
        d1 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.20, as_of=_as_of(0),
        )
        assert d1.allowed is True
        resolve_call(conn, d1.ledger_id, status="completed", actual_cost_usd=0.20)

        d2 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r2", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.01, as_of=_as_of(0),
        )
        assert d2.allowed is False
        assert d2.reason == "exceeds_daily_pace_adjusted_limit"
    finally:
        conn.close()


def test_daily_limit_resets_on_a_new_day(tmp_path):
    conn = _db(tmp_path)
    try:
        config = _budget_config(daily_spend_limit_usd=0.20, max_spend_per_actor_run_usd=0.20, max_spend_per_workflow_run_usd=1.0)
        d1 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.20, as_of=_as_of(0),
        )
        resolve_call(conn, d1.ledger_id, status="completed", actual_cost_usd=0.20)

        d2 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r2", workflow_name="wf2", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.20, as_of=_as_of(1),  # next day
        )
        assert d2.allowed is True
    finally:
        conn.close()


def test_pace_adjustment_tightens_daily_cap_when_running_ahead_of_schedule(tmp_path):
    """monthly_budget=19 over 30 days -> ideal pace ~$0.633/day. Spending
    way ahead of that pace (simulating day 1 already having spent far more
    than one day's even share) must REDUCE the configured flat daily cap
    for the next call, per this task's §3.4/§3.5 - never increase it."""
    conn = _db(tmp_path)
    try:
        config = _budget_config(
            monthly_budget_usd=19.0, period_length_days=30, daily_spend_limit_usd=1.0,
            max_spend_per_actor_run_usd=0.5, max_spend_per_workflow_run_usd=5.0, reserve_usd=0.0,
        )
        # Day 0: spend 5.0 in one shot (way ahead of the ~0.633/day ideal pace).
        d0 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r0", workflow_name="wf0", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.5, as_of=_as_of(0),
        )
        assert d0.allowed is True
        resolve_call(conn, d0.ledger_id, status="completed", actual_cost_usd=5.0)

        # Day 1: the flat daily_spend_limit_usd (1.0) would normally allow
        # 0.5 more, but spend_so_far (5.0) is already far ahead of the
        # 2-day ideal pace (~1.27), so the effective cap today should be
        # reduced to roughly 0 - this call must be blocked.
        d1 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r1", workflow_name="wf1", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.5, as_of=_as_of(1),
        )
        assert d1.allowed is False
        assert d1.reason == "exceeds_daily_pace_adjusted_limit"
    finally:
        conn.close()


def test_pace_adjustment_never_raises_the_cap_above_the_configured_flat_limit(tmp_path):
    """Running BEHIND pace (nothing spent yet) must not raise today's
    allowance above the configured daily_spend_limit_usd - this task's
    explicit "never automatically increase... spending limits"."""
    conn = _db(tmp_path)
    try:
        config = _budget_config(
            monthly_budget_usd=19.0, period_length_days=30, daily_spend_limit_usd=0.5,
            max_spend_per_actor_run_usd=0.6, max_spend_per_workflow_run_usd=5.0, reserve_usd=0.0,
        )
        # Nothing spent yet, 10 days into the period (far behind the ideal
        # pace) - today's allowance must still be capped at 0.5, not more.
        decision = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.55, as_of=_as_of(10),
        )
        assert decision.allowed is False
        assert decision.reason == "exceeds_daily_pace_adjusted_limit"
    finally:
        conn.close()


# --- spend accounting: real observation + ledger reconciliation -----------


def test_spend_so_far_falls_back_to_ledger_only_when_no_real_observation_exists(tmp_path):
    """Safe operation when usage data is unavailable: no real Apify
    account-limits observation has ever been stored for this account - the
    function must not crash or treat that as "unlimited"; it falls back to
    summing its own ledger."""
    conn = _db(tmp_path)
    try:
        config = _budget_config(monthly_budget_usd=1.0, reserve_usd=0.0, max_spend_per_actor_run_usd=0.6, max_spend_per_workflow_run_usd=2.0, daily_spend_limit_usd=2.0)
        d1 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.5, as_of=_as_of(0),
        )
        resolve_call(conn, d1.ledger_id, status="completed", actual_cost_usd=0.5)

        # 0.5 spent of a 1.0 budget -> only 0.5 left; a second 0.5 call
        # should still just fit (no reserve configured here).
        d2 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r2", workflow_name="wf2", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.5, as_of=_as_of(0),
        )
        assert d2.allowed is True
    finally:
        conn.close()


def test_spend_so_far_blends_real_observation_with_ledger_rows_created_after_it(tmp_path):
    """Account usage reconciliation (this task's §7): a real observed
    account total (e.g. from refresh_apify_budget_pool() against this
    account) is preferred over our own estimate for anything already
    reflected in it, but ledger rows created AFTER that observation must
    still be added on top - never silently dropped, never double-counted."""
    conn = _db(tmp_path)
    try:
        # Observation and the two ledger rows all happen on EARLY days,
        # well before the final check (day 29) - so _today_spend() (which
        # only looks at the check day itself) sees none of them, and only
        # the pace-adjusted daily cap's own dedicated tests above exercise
        # that dimension; this test stays focused purely on the real-
        # observation-vs-ledger blending.
        real_observed_at = _as_of(0, hour=10).isoformat()
        repository.set_quota_pool(
            conn, "apify_token_3", "monthly_usage_usd_x100", used=1000, limit_value=1900, source="apify_account_endpoint",
        )
        # Force the observed_at timestamp to a known value for the test
        # (set_quota_pool always stamps "now", so overwrite it directly).
        conn.execute(
            "UPDATE provider_quota_pools SET observed_at = ? WHERE provider_key = ? AND pool = ?",
            (real_observed_at, "apify_token_3", "monthly_usage_usd_x100"),
        )
        conn.commit()

        config = _budget_config(monthly_budget_usd=19.0, reserve_usd=0.0, max_spend_per_actor_run_usd=0.5, max_spend_per_workflow_run_usd=2.0, daily_spend_limit_usd=2.0)

        # A ledger row created BEFORE the real observation - already
        # reflected in the real $10.00 figure, must NOT be double-counted.
        from leadgen.storage.models import ApifyPaidBudgetCall
        repository.insert_apify_paid_budget_call(conn, ApifyPaidBudgetCall(
            account_label="apify_token_3", run_id="before", workflow_name="wf", campaign_id=None,
            actor_id="a0", task="t", status="completed", estimated_cost_usd=1.0,
            created_at=_as_of(0, hour=5).isoformat(),
        ))
        # A ledger row created AFTER the real observation - NOT yet
        # reflected in Apify's own reported total, must be added on top.
        repository.insert_apify_paid_budget_call(conn, ApifyPaidBudgetCall(
            account_label="apify_token_3", run_id="after", workflow_name="wf", campaign_id=None,
            actor_id="a0", task="t", status="completed", estimated_cost_usd=8.5,
            created_at=_as_of(5, hour=11).isoformat(),
        ))

        # Real observed ($10.00) + after-only ledger ($8.50) = $18.50 spent
        # of $19.00 -> only $0.50 left. A $0.50 call should just fit - by
        # day 29, the even-pace daily allowance has caught up enough that
        # the (separately tested) pacing dimension does not also block it.
        decision = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.5, as_of=_as_of(29, hour=12),
        )
        assert decision.allowed is True
        assert decision.details["spend_so_far_usd"] == pytest.approx(18.5)
    finally:
        conn.close()


def test_blocked_calls_never_count_toward_spend(tmp_path):
    conn = _db(tmp_path)
    try:
        config = _budget_config(monthly_budget_usd=1.0, reserve_usd=0.0, max_spend_per_actor_run_usd=2.0, max_spend_per_workflow_run_usd=2.0, daily_spend_limit_usd=2.0)
        blocked = authorize_and_reserve(
            conn, config, _cost_policy(authorized=False), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.9, as_of=_as_of(0),
        )
        assert blocked.allowed is False

        # The blocked attempt never risked any money - a full-budget call
        # right after it must still be allowed.
        allowed = authorize_and_reserve(
            conn, config, _cost_policy(authorized=True), run_id="r2", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.9, as_of=_as_of(0),
        )
        assert allowed.allowed is True
    finally:
        conn.close()


# --- period rollover ---------------------------------------------------


def test_period_rolls_over_automatically_after_period_length_days(tmp_path):
    """No manual "reset" action is ever needed - spend from a PREVIOUS
    period must never leak into the current one."""
    conn = _db(tmp_path)
    try:
        config = _budget_config(
            period_start_date="2026-10-01", period_length_days=30, monthly_budget_usd=1.0,
            reserve_usd=0.0, max_spend_per_actor_run_usd=0.9, max_spend_per_workflow_run_usd=2.0, daily_spend_limit_usd=2.0,
        )
        d1 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.9, as_of=_as_of(0),
        )
        resolve_call(conn, d1.ledger_id, status="completed", actual_cost_usd=0.9)

        # 31 days later - a brand new period; the 0.9 spent in the OLD
        # period must not count against the new period's $1.00 budget.
        d2 = authorize_and_reserve(
            conn, config, _cost_policy(), run_id="r2", workflow_name="wf2", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.9, as_of=_as_of(31),
        )
        assert d2.allowed is True
    finally:
        conn.close()


# --- resolve_call / provisional vs actual cost -----------------------------


def test_resolve_call_leaves_estimate_as_provisional_when_actual_unknown(tmp_path):
    conn = _db(tmp_path)
    try:
        decision = authorize_and_reserve(
            conn, _budget_config(), _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.10, as_of=_as_of(0),
        )
        resolve_call(conn, decision.ledger_id, status="completed")  # no actual_cost_usd given

        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        assert row.status == "completed"
        assert row.actual_cost_usd is None
        assert row.estimated_cost_usd == 0.10  # the provisional figure stands
    finally:
        conn.close()


# --- BudgetGuardedApifyRunner (the actual circuit breaker at the call site) -


class _FakeInnerRunner:
    def __init__(self, result=None, exc=None):
        self.result = result or ApifyRunResult(status_code=201, items=[{"a": 1}])
        self.exc = exc
        self.calls = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append((actor_id, actor_input, max_items, max_total_charge_usd))
        if self.exc is not None:
            raise self.exc
        return self.result


def test_guarded_runner_blocks_before_touching_the_inner_runner(tmp_path):
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner()
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _budget_config(), _cost_policy(authorized=False),
            run_id="r1", workflow_name="wf", campaign_id=None, task="t",
        )
        result = guarded.run("actor-x", {"q": 1}, max_items=5, max_total_charge_usd=0.10)

        assert inner.calls == []  # never reached the real runner - no money at risk
        assert result.items is None
        assert result.status_code == 429  # reuses the EXISTING 429 -> QUOTA_EXHAUSTED classification
    finally:
        conn.close()


def test_guarded_runner_delegates_and_records_completed_on_success(tmp_path):
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner(result=ApifyRunResult(status_code=201, items=[{"a": 1}, {"a": 2}]))
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _budget_config(), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id="camp-05", task="company_discovery",
        )
        result = guarded.run("actor-x", {"q": 1}, max_items=5, max_total_charge_usd=0.10)

        assert len(inner.calls) == 1
        assert result.status_code == 201
        assert result.items == [{"a": 1}, {"a": 2}]
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        assert row.status == "completed"
        assert row.items_returned == 2
        assert row.campaign_id == "camp-05"
    finally:
        conn.close()


def test_guarded_runner_records_failed_on_a_non_success_status_code(tmp_path):
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner(result=ApifyRunResult(status_code=500, items=None))
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _budget_config(), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id=None, task="t",
        )
        guarded.run("actor-x", {}, max_items=5, max_total_charge_usd=0.10)

        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        assert row.status == "failed"
    finally:
        conn.close()


def test_guarded_runner_records_failed_and_reraises_on_an_inner_exception(tmp_path):
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner(exc=ConnectionError("boom"))
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _budget_config(), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id=None, task="t",
        )
        with pytest.raises(ConnectionError):
            guarded.run("actor-x", {}, max_items=5, max_total_charge_usd=0.10)

        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        assert row.status == "failed"
    finally:
        conn.close()


def test_guarded_runner_clamps_the_real_charge_to_this_accounts_own_per_run_cap(tmp_path):
    """A caller's own max_total_charge_usd (e.g. company discovery's
    generic $1.00 ceiling) must never be sent to Apify AS-IS through this
    paid account when this account's own max_spend_per_actor_run_usd is
    smaller - both the local authorization check AND the real call must
    use the SAME, more conservative, clamped figure (this task §4: use an
    actor-side maximum charge parameter that genuinely reflects what we
    are willing to risk, not merely a generic adapter ceiling)."""
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner()
        config = _budget_config(max_spend_per_actor_run_usd=0.25, max_spend_per_workflow_run_usd=5.0)
        guarded = BudgetGuardedApifyRunner(
            inner, conn, config, _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None, task="t",
        )
        guarded.run("actor-x", {}, max_items=5, max_total_charge_usd=1.0)  # the adapter's generic $1.00 ceiling

        assert inner.calls[0][3] == 0.25  # the REAL call was clamped, not sent as $1.00
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        assert row.estimated_cost_usd == 0.25
    finally:
        conn.close()


def test_guarded_runner_never_calls_inner_twice_for_one_authorized_call(tmp_path):
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner()
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _budget_config(), _cost_policy(),
            run_id="r1", workflow_name="wf", campaign_id=None, task="t",
        )
        guarded.run("actor-x", {}, max_items=5, max_total_charge_usd=0.10)
        assert len(inner.calls) == 1
    finally:
        conn.close()


# --- secret handling --------------------------------------------------------


def test_authorize_and_reserve_signature_never_accepts_a_token():
    """Structural guarantee (CLAUDE.md §22): this function has no way to
    leak a credential because it is never given one in the first place -
    it only ever sees the non-secret account_label, never an API token."""
    import inspect

    from leadgen.common.apify_paid_budget import authorize_and_reserve as fn

    params = set(inspect.signature(fn).parameters)
    assert not any("token" in p.lower() or "secret" in p.lower() or "key" in p.lower() for p in params)


def test_ledger_rows_never_contain_anything_token_shaped(tmp_path):
    conn = _db(tmp_path)
    try:
        decision = authorize_and_reserve(
            conn, _budget_config(), _cost_policy(), run_id="r1", workflow_name="wf", campaign_id=None,
            actor_id="a1", task="t", estimated_cost_usd=0.10, as_of=_as_of(0),
        )
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_token_3", "2000-01-01")[0]
        # account_label is the only account-identifying string ever stored
        # - and it is explicitly the non-secret label, never a credential.
        assert row.account_label == "apify_token_3"
        for value in (row.task, row.actor_id, row.block_reason):
            assert value is None or "token" not in str(value).lower() or value == "apify_token_3"
    finally:
        conn.close()


# --- 2026-10-17: the REAL shipped config (no fixtures) ----------------------


def _real_cost_policy():
    from pathlib import Path

    from leadgen.campaigns.loader import load_cost_policy

    return load_cost_policy(Path(__file__).resolve().parents[1] / "config" / "cost_policy.yaml")


def test_real_config_limits_are_exactly_the_approved_figures():
    budget = _real_cost_policy().apify_paid_budgets["token_3"]
    assert budget.max_spend_per_actor_run_usd == 0.05
    assert budget.monthly_budget_usd == 19.0
    assert budget.reserve_usd == 4.0
    assert budget.max_spend_per_workflow_run_usd == 1.50  # 2026-11-07 client decision
    assert budget.daily_spend_limit_usd == 1.5  # 2026-11-07 client decision: $1.50, not more
    assert budget.max_actor_runs_per_workflow == 25  # 2026-11-07 client decision


def test_real_config_ledger_reservation_and_actor_side_cap_are_the_same_005(tmp_path):
    """A discovery call configured at $1.00 (config/apify_actors.yaml) is
    sent to Apify with maxTotalChargeUsd=$0.05 AND reserved in the ledger
    at exactly $0.05 - the two figures can never disagree."""
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner()
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _real_cost_policy().apify_paid_budgets["token_3"], _cost_policy(authorized=True),
            run_id="r1", workflow_name="wf", campaign_id="camp-06", task="keyword_leads_finder",
        )
        guarded.run("pipelinelabs~x", {}, max_items=15, max_total_charge_usd=1.0)

        assert inner.calls[0][3] == 0.05
        row = repository.list_apify_paid_budget_calls_for_run(conn, "r1")[0]
        assert row.estimated_cost_usd == 0.05 and row.status == "completed"
    finally:
        conn.close()


def test_real_config_authorizes_account_3_only_after_accounts_1_and_2_are_exhausted(tmp_path, monkeypatch):
    """2026-10-19: account 3 is authorized on disk for the daily scheduled
    runs - but select_apify_account() still only offers it once BOTH other
    accounts are confirmed exhausted, and every call still passes the
    circuit breaker at the $0.05 cap."""
    from leadgen.sourcing.apify_client import select_apify_account

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "t1")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "t2")
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: "t3")
    conn = _db(tmp_path)
    try:
        real = _real_cost_policy()
        assert real.providers["apify_token3_paid_discovery"].paid_usage_authorized is True

        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=100, limit_value=500, source="t")
        assert select_apify_account(conn, real).quota_account == "apify"  # account 1 has room
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="t")
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=100, limit_value=500, source="t")
        assert select_apify_account(conn, real).quota_account == "apify_2"  # account 2 has room
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=516, limit_value=500, source="t")
        assert select_apify_account(conn, real).quota_account == "apify_3"  # both exhausted -> account 3

        inner = _FakeInnerRunner()
        guarded = BudgetGuardedApifyRunner(
            inner, conn, real.apify_paid_budgets["token_3"], real,
            run_id="r1", workflow_name="wf", campaign_id="camp-06", task="keyword_leads_finder",
        )
        guarded.run("pipelinelabs~x", {}, max_items=15, max_total_charge_usd=1.0)
        assert inner.calls[0][3] == 0.05
    finally:
        conn.close()


def test_relocking_account_3_blocks_every_call_before_it_reaches_apify(tmp_path):
    conn = _db(tmp_path)
    try:
        real = _real_cost_policy()
        providers = dict(real.providers)
        providers["apify_token3_paid_discovery"] = dataclasses.replace(
            providers["apify_token3_paid_discovery"], paid_usage_authorized=False)
        locked = dataclasses.replace(real, providers=providers)
        inner = _FakeInnerRunner()
        guarded = BudgetGuardedApifyRunner(
            inner, conn, real.apify_paid_budgets["token_3"], locked,
            run_id="r1", workflow_name="wf", campaign_id="camp-06", task="keyword_leads_finder",
        )
        result = guarded.run("pipelinelabs~x", {}, max_items=15, max_total_charge_usd=1.0)

        assert inner.calls == [] and result.status_code == 429
        row = repository.list_apify_paid_budget_calls_for_run(conn, "r1")[0]
        assert row.status == "blocked" and row.block_reason == "cost_policy:paid_not_authorized"
    finally:
        conn.close()
