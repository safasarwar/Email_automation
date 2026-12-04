# Cost-conscious budget manager for a genuinely PAID Apify account
# (APIFY_API_TOKEN_3, 2026-10-17 "cost-conscious $19/month paid Apify
# budget manager" requirement). Layered ON TOP OF (never instead of) the
# existing, unmodified safeguards:
#
#   - leadgen/common/cost_policy.py's evaluate_provider() — the account's
#     own synthetic CostPolicyProvider entry (e.g.
#     "apify_token3_paid_discovery", cost_tier: paid) still requires a
#     human to set paid_usage_authorized: true in config/cost_policy.yaml
#     before this module's circuit breaker is even reachable. No code path
#     here ever sets that flag (CLAUDE.md §12B — absolute).
#   - Apify's own server-side maxTotalChargeUsd cap (leadgen/sourcing/
#     apify_client.py) — a real, provider-enforced per-call ceiling,
#     unchanged, still always passed on every real call.
#   - leadgen/sourcing/apify_client.py select_apify_account() — decides
#     WHICH credential to use at all (never offers this account until
#     BOTH apify/apify_2 are confirmed exhausted); this module decides,
#     for the chosen account, whether ONE SPECIFIC call may proceed right
#     now, given everything already spent/committed this period.
#
# Accounts 1/2 ("apify"/"apify_2") are governed by a single tracked
# free-allowance pool with no pacing/reserve/daily/per-workflow concept —
# adequate for "free, finite, eventually resets" accounts. A genuinely
# paid $19/month account needs richer governance (this task's explicit
# ask): a configurable budget PERIOD (never assumed to start on the 1st of
# a calendar month), a protected reserve, a daily spending pace that
# tightens automatically if spending is running ahead of schedule, and
# both a per-run and a per-workflow dollar/count cap — see
# leadgen/campaigns/schema.py's ApifyPaidBudgetConfig docstring for the
# full field list.
#
# PER-CALL LEDGER (leadgen/storage/schema.py migration 10,
# apify_paid_budget_calls table): every real-or-blocked attempt is
# recorded, append-only, via leadgen/storage/repository.py's
# insert_apify_paid_budget_call()/resolve_apify_paid_budget_call() — never
# a single rolling counter, so "outstanding estimated commitments" (calls
# authorized but not yet resolved) and "reconciled actual spend" (from a
# real leadgen/sourcing/apify_client.py refresh_apify_budget_pool() check
# against this account, stored the SAME way it already is for accounts
# 1/2) both stay independently inspectable and are blended conservatively
# — see _spend_so_far()'s own docstring.
#
# THE ACTUAL CIRCUIT BREAKER: BudgetGuardedApifyRunner, an ApifyRunner
# (leadgen/sourcing/apify_company_discovery.py protocol) implementation
# that wraps a real RealApifyRunner. Any real call site that would use
# account 3 constructs this wrapper instead of a bare RealApifyRunner —
# every existing adapter (ApifyCompanyDiscoveryProvider,
# ApifyContactDiscoveryProvider, the keyword leads-finder source,
# BounceVerifyProvider) is UNCHANGED; they already only know about the
# ApifyRunner protocol, never the concrete class behind it. A blocked call
# returns ApifyRunResult(status_code=429, items=None) — the EXACT same
# sentinel every existing classifier in this project (apify_company_
# discovery.py/apify_contact_discovery.py's _classify_status(),
# bounceverify_verify.py's _classify_http()) already maps to
# ProviderStatus.QUOTA_EXHAUSTED, so every downstream caller's existing,
# already-tested "quota exhausted, try the next source, do not crash"
# handling applies automatically — no other file needs to change.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from leadgen.campaigns.schema import ApifyPaidBudgetConfig, CostPolicyConfig
from leadgen.common import cost_policy as cost_policy_module
from leadgen.common import errors as errors_module
from leadgen.common.ids import now_iso
from leadgen.sourcing.apify_company_discovery import ApifyRunner, ApifyRunResult
from leadgen.storage import repository
from leadgen.storage.models import ApifyPaidBudgetCall

# Apify's documented success code for run-sync-get-dataset-items (see
# leadgen/sourcing/apify_company_discovery.py's _classify_status()).
_APIFY_SUCCESS_STATUS_CODE = 201
# A sentinel re-using the EXISTING, already-tested 429 -> QUOTA_EXHAUSTED
# mapping every real classifier in this project already has — see module
# docstring. Not a real HTTP response; never sent over the network.
_BLOCKED_SENTINEL_STATUS_CODE = 429


@dataclass(frozen=True)
class PaidBudgetDecision:
    allowed: bool
    reason: str | None  # None when allowed
    ledger_id: int | None  # set when a row was recorded (every real decision records one)
    details: dict = field(default_factory=dict)


def _today(as_of: datetime | None) -> date:
    return (as_of or datetime.now(timezone.utc)).date()


def _current_period_start(config: ApifyPaidBudgetConfig, today: date) -> date:
    """The start date of whichever period `today` falls in - a repeating
    `period_length_days`-day window anchored at `period_start_date`, so the
    budget automatically "resets" every period without ever assuming
    calendar-month alignment (this task's explicit instruction) and
    without needing any stored "current period" state of its own - it is
    always re-derived from the two configured facts plus today's date."""
    anchor = date.fromisoformat(config.period_start_date)
    if today < anchor:
        return anchor
    days_since_anchor = (today - anchor).days
    period_index = days_since_anchor // config.period_length_days
    return anchor + timedelta(days=period_index * config.period_length_days)


def _days_remaining_in_period(config: ApifyPaidBudgetConfig, today: date, period_start: date) -> int:
    days_elapsed = (today - period_start).days
    return max(config.period_length_days - days_elapsed, 1)


def _spend_so_far(conn: sqlite3.Connection, config: ApifyPaidBudgetConfig, period_start: date) -> float:
    """Conservative blend of REAL observed account usage (leadgen/sourcing/
    apify_client.py refresh_apify_budget_pool(), stored the same way for
    this account as for accounts 1/2 — provider_quota_pools, pool
    "monthly_usage_usd_x100") and this module's OWN ledger — this task's
    explicit §3.2/§7 requirement ("account for actual spend AND outstanding
    estimated commitments"; "use actual billing data when available").

    Rows with status='blocked' never risked any real money and are always
    excluded. Every other row (reserved/completed/failed — a failed call
    may still have incurred partial real cost before erroring, so it stays
    counted, conservatively, via its own actual_cost_usd if known else its
    estimated_cost_usd) counts once: if a real observation exists, rows
    created at or before that observation's timestamp are assumed already
    reflected in it (never double-counted); only rows created AFTER it are
    added on top as "not yet reflected in Apify's own reported total"."""
    period_start_iso = datetime.combine(period_start, datetime.min.time(), tzinfo=timezone.utc).isoformat()
    rows = repository.list_apify_paid_budget_calls_since(conn, config.account_label, period_start_iso)
    committed = [row for row in rows if row.status != "blocked"]

    real_observation = repository.get_quota_pool(conn, config.account_label, "monthly_usage_usd_x100")
    if real_observation is None:
        return sum((row.actual_cost_usd if row.actual_cost_usd is not None else row.estimated_cost_usd) for row in committed)

    real_actual_usd = real_observation.used / 100
    not_yet_reflected = sum(
        (row.actual_cost_usd if row.actual_cost_usd is not None else row.estimated_cost_usd)
        for row in committed
        if row.created_at > real_observation.observed_at
    )
    return real_actual_usd + not_yet_reflected


def _today_spend(conn: sqlite3.Connection, config: ApifyPaidBudgetConfig, today: date) -> float:
    today_start_iso = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc).isoformat()
    rows = repository.list_apify_paid_budget_calls_since(conn, config.account_label, today_start_iso)
    return sum(
        (row.actual_cost_usd if row.actual_cost_usd is not None else row.estimated_cost_usd)
        for row in rows
        if row.status != "blocked"
    )


def _workflow_totals(conn: sqlite3.Connection, run_id: str | None) -> tuple[float, int]:
    """(dollars committed, number of real-or-attempted calls) for ONE
    workflow run so far - leadgen/campaigns/schema.py's
    max_spend_per_workflow_run_usd and max_actor_runs_per_workflow both
    check against this. A run_id of None (a caller with no run context)
    means "no prior calls in this workflow" - never a shared/ambiguous
    bucket across unrelated callers."""
    if not run_id:
        return 0.0, 0
    rows = [row for row in repository.list_apify_paid_budget_calls_for_run(conn, run_id) if row.status != "blocked"]
    spend = sum((row.actual_cost_usd if row.actual_cost_usd is not None else row.estimated_cost_usd) for row in rows)
    return spend, len(rows)


def _pace_adjusted_daily_cap(config: ApifyPaidBudgetConfig, spend_so_far: float, days_remaining: int) -> float:
    """§3.4/3.5: "set the default spending pace based on days remaining...
    if spending is running ahead of the planned pace, reduce optional
    discovery activity." ideal_spend_to_date is what an even, linear pace
    across the whole period would have spent by now; any amount already
    spent BEYOND that ideal is subtracted from today's configured flat
    cap, floored at 0 - never increased above the configured
    daily_spend_limit_usd (this task: "never automatically increase...
    spending limits")."""
    days_elapsed = config.period_length_days - days_remaining
    ideal_daily_pace = config.monthly_budget_usd / config.period_length_days
    ideal_spend_to_date = ideal_daily_pace * days_elapsed
    ahead_by = max(0.0, spend_so_far - ideal_spend_to_date)
    return max(0.0, config.daily_spend_limit_usd - ahead_by)


def _record(
    conn: sqlite3.Connection, config: ApifyPaidBudgetConfig, *, run_id: str | None, workflow_name: str,
    campaign_id: str | None, actor_id: str, task: str | None, estimated_cost_usd: float,
    status: str, block_reason: str | None, as_of: datetime | None,
) -> int:
    """`created_at` is stamped from `as_of` when the caller supplied one,
    never the real wall clock in that case - every period/daily/pacing
    calculation in this module is already keyed off the SAME `as_of`, so a
    caller that deliberately simulates a different moment in time (tests;
    any future backfill/replay tool) must see ITS OWN ledger rows land at
    that same simulated moment, not real "now" - otherwise this row would
    silently fall outside the very period/day window it was just
    authorized against. Production callers never pass `as_of`, so this is
    real `now_iso()` for every real call, unchanged."""
    call = ApifyPaidBudgetCall(
        account_label=config.account_label, run_id=run_id, workflow_name=workflow_name,
        campaign_id=campaign_id, actor_id=actor_id, task=task, status=status,
        estimated_cost_usd=estimated_cost_usd,
        created_at=as_of.isoformat() if as_of is not None else now_iso(),
        block_reason=block_reason,
    )
    return repository.insert_apify_paid_budget_call(conn, call)


def authorize_and_reserve(
    conn: sqlite3.Connection,
    budget_config: ApifyPaidBudgetConfig,
    cost_policy: CostPolicyConfig,
    *,
    run_id: str | None,
    workflow_name: str,
    campaign_id: str | None,
    actor_id: str,
    task: str | None,
    estimated_cost_usd: float,
    cost_policy_provider_name: str = "apify_token3_paid_discovery",
    as_of: datetime | None = None,
) -> PaidBudgetDecision:
    """THE circuit breaker (this task's §8/§4). Checked immediately before
    every real paid Apify call this account would make - never only at
    startup or in a report. Every outcome - allowed or blocked - is
    recorded in apify_paid_budget_calls (CLAUDE.md §7: no silent skip), and
    a block is additionally logged via leadgen/common/errors.py exactly
    like every other real provider block in this project.

    Checks, in order, stopping at the first failure:
      1. the account's own cost_policy gate (enabled/approved/
         paid_usage_authorized) - a human must have explicitly authorized
         this account; this function never does so itself.
      2. budget_config.enabled (the budget definition's own switch).
      3. reserve: would this call push the period's remaining budget below
         the protected reserve?
      4. per-run cap: does this one call's own estimated cost exceed
         max_spend_per_actor_run_usd?
      5. per-workflow cap: would this call push THIS workflow run's total
         spend over max_spend_per_workflow_run_usd, or its call count to/
         over max_actor_runs_per_workflow?
      6. pace-adjusted daily cap: would this call push TODAY's spend over
         the (possibly pace-reduced) daily allowance?

    Returns allowed=True with a ledger_id (status='reserved') only if every
    check passes - the caller must resolve that ledger row afterward via
    resolve_call()."""
    today = _today(as_of)

    decision = cost_policy_module.evaluate_provider(cost_policy_provider_name, cost_policy)
    if not decision.allowed:
        ledger_id = _record(
            conn, budget_config, run_id=run_id, workflow_name=workflow_name, campaign_id=campaign_id,
            actor_id=actor_id, task=task, estimated_cost_usd=estimated_cost_usd,
            status="blocked", block_reason=f"cost_policy:{decision.reason}", as_of=as_of,
        )
        errors_module.record_error(
            conn, stage="apify_paid_budget", error_type="blocked_by_cost_policy", provider=budget_config.account_label,
            campaign_id=campaign_id, message=decision.reason, retryable=False, run_id=run_id,
        )
        return PaidBudgetDecision(allowed=False, reason=f"cost_policy:{decision.reason}", ledger_id=ledger_id)

    if not budget_config.enabled:
        ledger_id = _record(
            conn, budget_config, run_id=run_id, workflow_name=workflow_name, campaign_id=campaign_id,
            actor_id=actor_id, task=task, estimated_cost_usd=estimated_cost_usd,
            status="blocked", block_reason="budget_disabled", as_of=as_of,
        )
        return PaidBudgetDecision(allowed=False, reason="budget_disabled", ledger_id=ledger_id)

    period_start = _current_period_start(budget_config, today)
    days_remaining = _days_remaining_in_period(budget_config, today, period_start)
    spend_so_far = _spend_so_far(conn, budget_config, period_start)
    remaining_period_budget = budget_config.monthly_budget_usd - spend_so_far

    details = {
        "period_start": period_start.isoformat(), "days_remaining": days_remaining,
        "spend_so_far_usd": round(spend_so_far, 6), "remaining_period_budget_usd": round(remaining_period_budget, 6),
    }

    def _blocked(reason: str) -> PaidBudgetDecision:
        ledger_id = _record(
            conn, budget_config, run_id=run_id, workflow_name=workflow_name, campaign_id=campaign_id,
            actor_id=actor_id, task=task, estimated_cost_usd=estimated_cost_usd,
            status="blocked", block_reason=reason, as_of=as_of,
        )
        errors_module.record_error(
            conn, stage="apify_paid_budget", error_type="blocked_by_paid_budget_policy",
            provider=budget_config.account_label, campaign_id=campaign_id, message=f"{reason}: {details}",
            retryable=False, run_id=run_id,
        )
        return PaidBudgetDecision(allowed=False, reason=reason, ledger_id=ledger_id, details=details)

    if remaining_period_budget - estimated_cost_usd < budget_config.reserve_usd:
        return _blocked("reserve_protected")

    if estimated_cost_usd > budget_config.max_spend_per_actor_run_usd:
        return _blocked("exceeds_per_run_limit")

    workflow_spend, workflow_calls = _workflow_totals(conn, run_id)
    if workflow_spend + estimated_cost_usd > budget_config.max_spend_per_workflow_run_usd:
        return _blocked("exceeds_per_workflow_limit")
    if workflow_calls >= budget_config.max_actor_runs_per_workflow:
        return _blocked("exceeds_max_runs_per_workflow")

    effective_daily_cap = _pace_adjusted_daily_cap(budget_config, spend_so_far, days_remaining)
    today_spend = _today_spend(conn, budget_config, today)
    if today_spend + estimated_cost_usd > effective_daily_cap:
        return _blocked("exceeds_daily_pace_adjusted_limit")

    ledger_id = _record(
        conn, budget_config, run_id=run_id, workflow_name=workflow_name, campaign_id=campaign_id,
        actor_id=actor_id, task=task, estimated_cost_usd=estimated_cost_usd,
        status="reserved", block_reason=None, as_of=as_of,
    )
    return PaidBudgetDecision(allowed=True, reason=None, ledger_id=ledger_id, details=details)


def resolve_call(
    conn: sqlite3.Connection, ledger_id: int, *, status: str, actual_cost_usd: float | None = None,
    items_returned: int | None = None, unique_new_candidates: int | None = None,
    qualified_leads_produced: int | None = None,
) -> None:
    """Records the real outcome of a 'reserved' call - exactly once, right
    after the real Apify call returns (or raises). `actual_cost_usd` stays
    None unless real per-call billing data is genuinely available (this
    task's §7: never invent an actual cost) - the row's already-stored
    estimated_cost_usd remains the conservative provisional figure used by
    _spend_so_far() until a real account-level reconciliation
    (refresh_apify_budget_pool() against this account) supersedes it."""
    repository.resolve_apify_paid_budget_call(
        conn, ledger_id, status=status, resolved_at=now_iso(), actual_cost_usd=actual_cost_usd,
        items_returned=items_returned, unique_new_candidates=unique_new_candidates,
        qualified_leads_produced=qualified_leads_produced,
    )


class BudgetGuardedApifyRunner:
    """ApifyRunner (leadgen/sourcing/apify_company_discovery.py protocol)
    that wraps a real runner with this account's circuit breaker. Every
    existing adapter (ApifyCompanyDiscoveryProvider,
    ApifyContactDiscoveryProvider, the keyword leads-finder source,
    BounceVerifyProvider) only ever depends on the ApifyRunner protocol,
    never this concrete class - constructing this instead of a bare
    RealApifyRunner is the ENTIRE integration point; no adapter changes
    anywhere. Used only when leadgen/sourcing/apify_client.py
    select_apify_account() has selected the third (paid) account."""

    def __init__(
        self, inner: ApifyRunner, conn: sqlite3.Connection, budget_config: ApifyPaidBudgetConfig,
        cost_policy: CostPolicyConfig, *, run_id: str | None, workflow_name: str,
        campaign_id: str | None, task: str | None,
    ):
        self.inner = inner
        self.conn = conn
        self.budget_config = budget_config
        self.cost_policy = cost_policy
        self.run_id = run_id
        self.workflow_name = workflow_name
        self.campaign_id = campaign_id
        self.task = task

    def run(self, actor_id: str, actor_input: dict, *, max_items: int, max_total_charge_usd: float) -> ApifyRunResult:
        # This task's §4.4 ("estimate the MAXIMUM likely cost") - the
        # caller's own max_total_charge_usd IS that maximum, since Apify
        # enforces it server-side (the call can genuinely cost up to that
        # much). Clamped down to this account's own, more conservative
        # max_spend_per_actor_run_usd (never raised above what the caller
        # asked for) - and that SAME clamped figure is what actually gets
        # sent to Apify below, so a real call through this paid account
        # can never cost more than this account's own per-run cap, not
        # merely "whatever the generic adapter's own ceiling happened to
        # be" - real, server-enforced protection, not just a local
        # estimate (this task's §4's "use an actor-side maximum charge
        # parameter where the actor and Apify API genuinely support it").
        effective_max_charge = min(max_total_charge_usd, self.budget_config.max_spend_per_actor_run_usd)

        decision = authorize_and_reserve(
            self.conn, self.budget_config, self.cost_policy, run_id=self.run_id, workflow_name=self.workflow_name,
            campaign_id=self.campaign_id, actor_id=actor_id, task=self.task, estimated_cost_usd=effective_max_charge,
        )
        if not decision.allowed:
            return ApifyRunResult(status_code=_BLOCKED_SENTINEL_STATUS_CODE, items=None)

        try:
            result = self.inner.run(actor_id, actor_input, max_items=max_items, max_total_charge_usd=effective_max_charge)
        except Exception:
            resolve_call(self.conn, decision.ledger_id, status="failed")
            raise

        resolve_call(
            self.conn, decision.ledger_id,
            status="completed" if result.status_code == _APIFY_SUCCESS_STATUS_CODE else "failed",
            items_returned=len(result.items) if result.items else 0,
        )
        return result


def project_planned_run(
    conn: sqlite3.Connection, budget_config: ApifyPaidBudgetConfig, *, planned_calls: int,
    per_call_usd: float, as_of: datetime | None = None,
) -> dict:
    """READ-ONLY pre-flight projection (2026-10-17, controlled-run
    requirement): would `planned_calls` calls of at most `per_call_usd`
    each fit inside every cap RIGHT NOW? Uses exactly the same arithmetic
    as authorize_and_reserve() (same spend blending, same pace
    adjustment) but writes NO ledger row and grants nothing - the real
    per-call circuit breaker still runs on every actual call regardless."""
    today = _today(as_of)
    period_start = _current_period_start(budget_config, today)
    days_remaining = _days_remaining_in_period(budget_config, today, period_start)
    spend_so_far = _spend_so_far(conn, budget_config, period_start)
    remaining = budget_config.monthly_budget_usd - spend_so_far
    today_spend = _today_spend(conn, budget_config, today)
    daily_cap = _pace_adjusted_daily_cap(budget_config, spend_so_far, days_remaining)
    planned_total = planned_calls * per_call_usd
    checks = {
        "per_call_within_per_run_cap": per_call_usd <= budget_config.max_spend_per_actor_run_usd,
        "planned_total_within_per_workflow_cap": planned_total <= budget_config.max_spend_per_workflow_run_usd,
        "planned_calls_within_max_runs_per_workflow": planned_calls <= budget_config.max_actor_runs_per_workflow,
        "reserve_preserved_after_planned_total": remaining - planned_total >= budget_config.reserve_usd,
        "planned_total_within_pace_adjusted_daily_cap": today_spend + planned_total <= daily_cap,
    }
    return {
        "period_start": period_start.isoformat(), "days_remaining": days_remaining,
        "spend_so_far_usd": round(spend_so_far, 6), "remaining_period_budget_usd": round(remaining, 6),
        "today_spend_usd": round(today_spend, 6), "pace_adjusted_daily_cap_usd": round(daily_cap, 6),
        "planned_total_usd": round(planned_total, 6), "checks": checks,
    }
