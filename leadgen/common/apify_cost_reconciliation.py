# Actual Apify cost accounting (2026-10-26).
#
# Why: every call through the paid account is reserved in the local ledger
# (apify_paid_budget_calls) at its per-run cap ($0.05) and resolved without
# an actual cost - run-sync-get-dataset-items returns dataset items, never
# the run object. The daily and per-workflow caps therefore counted every
# call at $0.05, while Apify's own run records showed real costs around
# $0.03 or less (e.g. $0.03001 = 15 leads x $0.002 + $0.00001 start).
#
# What this does - and deliberately does not do:
#   * reads this account's run records (GET /v2/actor-runs, free and
#     read-only); every run carries its OWN usageTotalUsd;
#   * matches a ledger row to a run ONLY when the match is unambiguous: the
#     run started inside the row's own reserve-to-resolve window (plus a
#     small clock tolerance), no other row could claim that run, and no
#     other run falls in that row's window. Anything else is left as an
#     estimate, with the reason reported - never guessed;
#   * writes actual_cost_usd once, with source "apify_run_record";
#   * keeps the ACCOUNT-WIDE meter (GET /v2/users/me/limits, stored in
#     provider_quota_pools) a separate figure in the report: it is never
#     split into per-run costs;
#   * never changes any cap. leadgen/common/apify_paid_budget.py already
#     prefers actual_cost_usd over the estimate wherever one is known, so
#     recorded actuals simply make the existing caps measure real spend.
#     A row with no matched run keeps counting at its estimate (missing
#     actual cost is never treated as confirmed spending, nor as zero).
#
# 2026-10-28 settlement fix. Real defect: the phrase-mode experiment
# reconciled each call seconds after it returned, and four runs were
# recorded at $0.00001 (the start fee) although their settled costs were
# $0.03001/$0.03001/$0.03001/$0.02801 - the run list already said SUCCEEDED
# while the per-lead charges were not yet in usageTotalUsd. Because a cost is
# written only once, the early figure stuck and the caps under-counted.
# A cost is now recorded only from the run's DETAIL record, and only once it
# is settled (settlement_problem): final status, a finishedAt, a numeric
# usageTotalUsd, every charged event accounted (pay-per-event runs), and at
# least SETTLE_SECONDS since finishedAt. Anything else is PENDING: nothing
# is written, the row keeps counting at its estimate (the server-enforced
# per-call maximum), and reconcile_until_settled() polls for a bounded time.
# A settled $0 or start-fee-only run is a legitimate cost and is recorded.

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from leadgen.storage import repository

ACTUAL_COST_SOURCE = "apify_run_record"
FINAL_RUN_STATUSES = frozenset({"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"})
# The early reads were taken 0-3 s after the run finished; the settled
# values were read minutes later. 180 s leaves margin for clock skew too.
SETTLE_SECONDS = 180
DEFAULT_SETTLE_TIMEOUT_SECONDS = 600
DEFAULT_POLL_SECONDS = 30
# Measured 2026-10-26 on this account's 30 initially-unique matches: a run
# starts 0.8-2.6 s AFTER its ledger row is reserved and before the row is
# resolved, while consecutive calls can be as little as 0.07 s apart - so
# the call's own reserve-to-resolve window plus a 0.5 s margin is both wide
# enough and narrow enough not to overlap the next call.
DEFAULT_TOLERANCE_SECONDS = 0.5
# A row that was never resolved still has a bounded window: the sync call's
# own transport timeout (leadgen/sourcing/apify_client.py, 310 s).
_UNRESOLVED_WINDOW_SECONDS = 330


@dataclass(frozen=True)
class ApifyRunRecord:
    run_id: str
    started_at: str
    status: str
    usage_total_usd: float | None


@dataclass
class ReconciliationReport:
    account_label: str
    matched: list[tuple[int, str, float]] = field(default_factory=list)  # (ledger_id, run_id, usd)
    unmatched_rows: dict[int, str] = field(default_factory=dict)  # ledger_id -> reason
    # ledger_id -> why its (uniquely matched) run's cost is not settled yet;
    # nothing written, still counted at its estimate. Callers stop paid work.
    pending: dict[int, str] = field(default_factory=dict)
    timed_out: bool = False  # reconcile_until_settled gave up with rows still pending
    unattributed_runs: list[ApifyRunRecord] = field(default_factory=list)
    already_actual: int = 0
    ledger_estimate_usd: float = 0.0  # every non-blocked row at its ESTIMATE
    ledger_actual_usd: float = 0.0  # rows with a recorded actual cost
    ledger_estimate_only_usd: float = 0.0  # rows still counted at their estimate
    run_records_usd: float = 0.0  # sum of usageTotalUsd over the listed runs in the window
    meter_usd: float | None = None  # account-wide monthly meter (separate - never apportioned)
    meter_observed_at: str | None = None


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_runs(items: list[dict]) -> list[ApifyRunRecord]:
    runs = []
    for it in items or []:
        if not isinstance(it, dict) or not it.get("id") or not it.get("startedAt"):
            continue
        usage = it.get("usageTotalUsd")
        runs.append(ApifyRunRecord(
            run_id=str(it["id"]), started_at=str(it["startedAt"]), status=str(it.get("status") or ""),
            usage_total_usd=float(usage) if isinstance(usage, (int, float)) else None,
        ))
    return runs


def match_runs_to_ledger(rows, runs: list[ApifyRunRecord], *, tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS):
    """Pure. -> (matches [(row, run)], unmatched {ledger_id: reason}). A
    match needs exactly one candidate run for the row AND exactly one
    candidate row for that run."""
    tol = timedelta(seconds=tolerance_seconds)
    open_rows = [r for r in rows if r.status in ("completed", "failed") and r.actual_cost_usd is None]

    def window(r):
        start = _ts(r.created_at) - tol
        end = (_ts(r.resolved_at) if r.resolved_at else _ts(r.created_at) + timedelta(seconds=_UNRESOLVED_WINDOW_SECONDS)) + tol
        return start, end

    candidates = {}
    for r in open_rows:
        start, end = window(r)
        candidates[r.id] = [run for run in runs if start <= _ts(run.started_at) <= end]
    claimed_by: dict[str, list[int]] = {}
    for row_id, cands in candidates.items():
        for run in cands:
            claimed_by.setdefault(run.run_id, []).append(row_id)

    matches, unmatched = [], {}
    by_id = {r.id: r for r in open_rows}
    for row_id, cands in candidates.items():
        if not cands:
            unmatched[row_id] = "no Apify run started in this call's window (e.g. the request never reached Apify)"
            continue
        if len(cands) > 1:
            unmatched[row_id] = f"ambiguous: {len(cands)} runs started in this call's window"
            continue
        run = cands[0]
        if len(claimed_by[run.run_id]) > 1:
            unmatched[row_id] = "ambiguous: the run falls in more than one call's window"
            continue
        # Structural match only - whether its cost is settled is decided from
        # the run's detail record (settlement_problem), never from the list.
        matches.append((by_id[row_id], run))
    return matches, unmatched


def settlement_problem(detail: dict | None, *, now: datetime, settle_seconds: float = SETTLE_SECONDS) -> str | None:
    """Pure. None when `detail` (GET /v2/actor-runs/<id> "data") carries a
    settled, usable final cost; otherwise why not - the caller then writes
    nothing. A settled usageTotalUsd of 0 is a real cost, not missing data."""
    if not isinstance(detail, dict):
        return "run detail unavailable"
    status = str(detail.get("status") or "")
    if status not in FINAL_RUN_STATUSES:
        return f"run not finished yet (status {status or 'unknown'})"
    if not detail.get("finishedAt"):
        return "run has no finishedAt yet"
    usage = detail.get("usageTotalUsd")
    if isinstance(usage, bool) or not isinstance(usage, (int, float)) or usage < 0:
        return "run record has no usable usageTotalUsd"
    if (detail.get("pricingInfo") or {}).get("pricingModel") == "PAY_PER_EVENT":
        charged, accounted = detail.get("chargedEventCounts"), detail.get("accountedChargedEventCounts")
        if not isinstance(charged, dict) or not isinstance(accounted, dict):
            return "pay-per-event run without charged-event counts"
        if charged != accounted:
            return f"charged events not fully accounted yet (charged {charged}, accounted {accounted})"
    age = (now - _ts(str(detail["finishedAt"]))).total_seconds()
    if age < settle_seconds:
        return f"finished {max(age, 0):.0f}s ago - final cost not settled until {settle_seconds:.0f}s"
    return None


def fetch_runs_since(client, since_iso: str, *, page_size: int = 100, max_pages: int = 50) -> list[ApifyRunRecord]:
    """Newest-first pages until a page reaches past `since_iso`. Raises on
    an unusable response - a reconciliation never runs on partial data."""
    since = _ts(since_iso)
    out: list[ApifyRunRecord] = []
    for page in range(max_pages):
        response = client.list_actor_runs(offset=page * page_size, limit=page_size)
        if response.status_code != 200 or not isinstance(response.json_body, dict):
            raise RuntimeError(f"Apify run list unavailable (HTTP {response.status_code})")
        items = (response.json_body.get("data") or {}).get("items") or []
        runs = parse_runs(items)
        out.extend(r for r in runs if _ts(r.started_at) >= since)
        if len(items) < page_size or (runs and _ts(runs[-1].started_at) < since):
            return out
    raise RuntimeError(f"Apify run list longer than {max_pages} pages - refusing a partial reconciliation")


def _run_detail(client, run_id: str) -> dict | None:
    try:
        response = client.get_actor_run(run_id)
    except OSError:
        return None  # transport failure -> pending, retried by the next poll (free read)
    if response.status_code != 200 or not isinstance(response.json_body, dict):
        return None
    data = response.json_body.get("data")
    return data if isinstance(data, dict) else None


def reconcile_account(
    conn: sqlite3.Connection, client, *, account_label: str, since_iso: str, apply: bool,
    tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS, now: datetime | None = None,
    settle_seconds: float = SETTLE_SECONDS,
) -> ReconciliationReport:
    """Matches this account's ledger rows since `since_iso` to its real run
    records. `apply=False` reports only; `apply=True` also writes the
    actual costs (once per row; see repository.record_apify_call_actual_cost)
    - and only SETTLED ones (settlement_problem); the rest go to `pending`."""
    report = ReconciliationReport(account_label=account_label)
    rows = [r for r in repository.list_apify_paid_budget_calls_since(conn, account_label, since_iso)
            if r.status != "blocked"]
    report.already_actual = sum(1 for r in rows if r.actual_cost_usd is not None)
    # Runs a little before the window too, so a row reserved right at the
    # boundary can still find its run; only the runs inside count below.
    runs = fetch_runs_since(client, (_ts(since_iso) - timedelta(seconds=tolerance_seconds)).isoformat())
    matches, report.unmatched_rows = match_runs_to_ledger(rows, runs, tolerance_seconds=tolerance_seconds)
    now = now or datetime.now(timezone.utc)
    for row, run in matches:
        detail = _run_detail(client, run.run_id)
        problem = settlement_problem(detail, now=now, settle_seconds=settle_seconds)
        if problem is not None:
            report.pending[row.id] = problem
            continue
        usd = float(detail["usageTotalUsd"])
        written = True
        if apply:
            written = repository.record_apify_call_actual_cost(
                conn, row.id, actual_cost_usd=usd, apify_run_id=run.run_id, source=ACTUAL_COST_SOURCE,
            )
        if written:
            report.matched.append((row.id, run.run_id, usd))
        else:
            report.unmatched_rows[row.id] = "not written: the row or the run already carries an actual cost"
    matched_ids = {m[1] for m in report.matched} | {r.apify_run_id for r in rows if r.apify_run_id}
    in_window = [r for r in runs if _ts(r.started_at) >= _ts(since_iso)]
    report.unattributed_runs = [r for r in in_window if r.run_id not in matched_ids]
    report.run_records_usd = round(sum(r.usage_total_usd or 0.0 for r in in_window), 6)

    actual_by_id = {m[0]: m[2] for m in report.matched}
    report.ledger_estimate_usd = round(sum(r.estimated_cost_usd for r in rows), 6)
    report.ledger_actual_usd = round(
        sum(actual_by_id.get(r.id, r.actual_cost_usd) or 0.0 for r in rows
            if r.actual_cost_usd is not None or r.id in actual_by_id), 6)
    report.ledger_estimate_only_usd = round(
        sum(r.estimated_cost_usd for r in rows if r.actual_cost_usd is None and r.id not in actual_by_id), 6)
    meter = repository.get_quota_pool(conn, account_label, "monthly_usage_usd_x100")
    if meter is not None:
        report.meter_usd, report.meter_observed_at = meter.used / 100, meter.observed_at
    return report


def reconcile_until_settled(
    conn: sqlite3.Connection, client, *, account_label: str, since_iso: str, apply: bool = True,
    timeout_seconds: float = DEFAULT_SETTLE_TIMEOUT_SECONDS, poll_seconds: float = DEFAULT_POLL_SECONDS,
    settle_seconds: float = SETTLE_SECONDS, clock=time.monotonic, sleep=time.sleep, now_fn=None,
) -> ReconciliationReport:
    """reconcile_account() repeated (free reads only) until no row is pending
    or `timeout_seconds` has passed. Rows settled by an earlier poll are
    written once and simply counted as already_actual by later polls, so the
    returned report carries every row matched across all polls. On timeout
    the remaining rows stay pending (estimate, nothing written) and
    `timed_out` is set - the caller must then stop further paid work."""
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    deadline = clock() + max(timeout_seconds, 0)
    matched: list[tuple[int, str, float]] = []
    while True:
        report = reconcile_account(conn, client, account_label=account_label, since_iso=since_iso, apply=apply,
                                   now=now_fn(), settle_seconds=settle_seconds)
        matched.extend(m for m in report.matched if m[0] not in {x[0] for x in matched})
        remaining = deadline - clock()
        if not report.pending or remaining <= 0 or not apply:
            report.matched = matched
            report.timed_out = bool(report.pending) and apply
            return report
        sleep(min(poll_seconds, remaining))


def reconcile_paid_account(conn: sqlite3.Connection, cost_policy, *, budget_key: str = "token_3",
                           token_env: str = "APIFY_API_TOKEN_3", apply: bool = True, client=None,
                           settle_timeout_seconds: float = DEFAULT_SETTLE_TIMEOUT_SECONDS,
                           poll_seconds: float = DEFAULT_POLL_SECONDS, sleep=time.sleep):
    """Convenience wrapper used by scripts/run_reconcile_apify_costs.py and
    the daily job: refresh the account-wide meter (free), then reconcile the
    current budget period, waiting (bounded) for unsettled costs - see
    reconcile_until_settled. -> (report | None, problem | None). Never raises
    for a missing token/config; an Apify read failure propagates so the
    caller records it."""
    import os
    from datetime import datetime, timezone

    from leadgen.common.apify_paid_budget import _current_period_start
    from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport, refresh_apify_budget_pool

    budget = (getattr(cost_policy, "apify_paid_budgets", {}) or {}).get(budget_key)
    if budget is None:
        return None, f"no apify_paid_budgets.{budget_key} configured"
    if client is None:
        token = os.environ.get(token_env)
        if not token:
            return None, f"{token_env} not configured"
        client = ApifyClient(token, RequestsHttpTransport(timeout_seconds=30))
    refresh_apify_budget_pool(conn, client, quota_account=budget.account_label)
    period_start = _current_period_start(budget, datetime.now(timezone.utc).date())
    since = datetime.combine(period_start, datetime.min.time(), tzinfo=timezone.utc).isoformat()
    return reconcile_until_settled(conn, client, account_label=budget.account_label, since_iso=since, apply=apply,
                                   timeout_seconds=settle_timeout_seconds, poll_seconds=poll_seconds,
                                   sleep=sleep), None
