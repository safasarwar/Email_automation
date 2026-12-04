"""THE daily scheduled lead-supply run (2026-10-23) - one ordered, bounded
job that replaces running scripts/run_outreach_cycle.py and
scripts/run_location_sourcing_cycle.py as two independent scheduled tasks.

Why one job: both tasks had "start when available" set, so after a missed
start (machine off/asleep at 07:00) they fired at the SAME moment - the
"outreach first, then sourcing" order was never actually guaranteed - and
nothing re-verified aged-out leads or retried leads stuck on a temporary
verification outage unless someone ran a script by hand.

Steps, strictly in order (each one bounded; a failing step is recorded and
the run continues with the next step - never a silent stop):
  1. free Hunter GET /account quota refresh (so Hunter is used again
     automatically once its monthly quota resets - the quota gate only
     reads what this stores; consumes no search/verification);
  2. recovery of EXISTING records (scripts/run_recover_eligible_leads.py
     --no-outreach): free re-verification of aged-out leads that could
     still be exported, dry-run-stranded pairs re-routed under today's rules,
     never-routed verified leads;
  3. free re-verification of leads stuck on a TEMPORARY verification
     failure that could actually be exported (scripts/run_reverify_stuck_
     leads.py --routable-only);
  4. an outreach cycle (scripts/run_outreach_cycle.py). With
     pipeline.yaml one_campaign_per_lead_per_day true it excludes every lead
     already exported to ANY campaign earlier today (UTC day); false
     (2026-11-13 client decision) exports every eligible match, and a second
     outreach cycle runs after step 6 for the matches of leads found today;
  5. up to --max-sourcing-passes bounded deficit-driven sourcing passes
     (scripts/run_location_sourcing_cycle.py --mode deficit), each with the
     SAME per-pass bounds the old scheduled task used. Every provider cap
     (Apify account-3 per-call/per-run/daily/pace/monthly limits, cost
     policy, quotas) is enforced by the pass itself; this job only decides
     whether ANOTHER pass is worthwhile (see should_run_another_pass());
  6. (2026-11-07, client-approved) the website business-inbox step for
     camp-05..08 (scripts/run_website_inbox_supply.py --daily): free vetting
     of new shops (Overture + homepage check, bounded per campaign), one
     inbox per vetted company from its own site (robots.txt respected),
     then the normal pipeline incl. the unchanged verification gate (free
     chain only). Those leads may go to camp-05..08 only
     (campaigns.yaml source_restrictions). --skip-website-inbox skips it;
  7. a per-campaign supply report with a specific blocker for every
     campaign still below target (leadgen/observability/supply_report.py),
     recorded as a run (counts_json cycle_type "daily_lead_supply").

Same-day guard: if a daily run already completed today (UTC day - the same
day boundary every campaign target uses), this exits without doing
anything unless --force-same-day, so a catch-up start can never run a
second outreach cycle on the same day.

No email is ever sent - the pipeline only writes Google Sheet rows.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

PYTHON = sys.executable
LOGS = REPO_ROOT / "logs"
STEP_TIMEOUT_SECONDS = 3 * 60 * 60  # hard ceiling per step - never an unbounded run
CYCLE_TYPE = "daily_lead_supply"
LOCK_PATH = REPO_ROOT / "data" / "locks" / "daily_lead_supply.lock"

# 2026-10-26 outage-aware same-day guard. Real incident 2026-10-26 02:00
# UTC: the machine had no DNS for ~6 minutes; every network call failed,
# the run finished "partial", and the same-day guard then treated the day as
# done, so the 08:00 safety-net start skipped and NOTHING ran that day.
INFRA_FAILURE_STATUS = "infrastructure_failure"
DONE_STATUSES = ("completed", "partial")  # only these end the day
# Hosts every daily run needs (Google OAuth + Sheets for exports, Apify for
# sourcing, EmailAwesome for verification). DNS only - no request is sent.
REQUIRED_HOSTS = ("oauth2.googleapis.com", "sheets.googleapis.com", "api.apify.com", "api.emailawesome.com")
# Signatures of a transient network/DNS failure in recorded error messages.
NETWORK_ERROR_PATTERNS = (
    "NameResolutionError", "getaddrinfo failed", "Failed to resolve", "Temporary failure in name resolution",
    "Max retries exceeded", "Connection aborted", "ConnectionError", "Network is unreachable",
)


@dataclass
class StepResult:
    name: str
    returncode: int | None
    started_at: str
    ended_at: str
    note: str = ""


@dataclass
class DailyRunPlan:
    started_at: str
    max_sourcing_passes: int
    steps: list[StepResult] = field(default_factory=list)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def start_of_utc_day(iso_timestamp: str) -> str:
    """The day boundary every campaign target uses (leadgen/campaigns/
    target_tracking.py) - the outreach exclusion uses the SAME one, so "one
    campaign per lead per day" holds even if an outreach cycle already ran
    earlier today outside this job."""
    day = datetime.fromisoformat(iso_timestamp).astimezone(timezone.utc)
    return day.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()


def build_step_commands(started_at: str, *, reverify_since: str, recovery_max_leads: int,
                        reverify_max_leads: int, units_per_pass: int, locations_per_pass: int,
                        sourcing_campaigns: list[str] | None = None,
                        one_campaign_per_lead_per_day: bool = True) -> dict[str, list[str]]:
    """The exact command line of every subprocess step, in run order.
    one_campaign_per_lead_per_day False (2026-11-13 client decision): the
    outreach cycle no longer excludes leads already exported today."""
    s = str(REPO_ROOT / "scripts")
    exclude = (["--exclude-leads-exported-since", start_of_utc_day(started_at)]
               if one_campaign_per_lead_per_day else [])
    return {
        "recover_existing_leads": [PYTHON, "-u", f"{s}/run_recover_eligible_leads.py",
                                   "--max-leads", str(recovery_max_leads), "--live", "--no-outreach"],
        "reverify_stuck_leads": [PYTHON, "-u", f"{s}/run_reverify_stuck_leads.py", "--since", reverify_since,
                                 "--routable-only", "--max-leads", str(reverify_max_leads), "--live"],
        "outreach_cycle": [PYTHON, "-u", f"{s}/run_outreach_cycle.py", "--live"] + exclude,
        "sourcing_pass": [PYTHON, "-u", f"{s}/run_location_sourcing_cycle.py", "--mode", "deficit",
                          "--max-units-total", str(units_per_pass), "--max-locations", str(locations_per_pass),
                          "--live"] + (["--campaigns", ",".join(sourcing_campaigns)] if sourcing_campaigns else []),
        "website_inbox_supply": [PYTHON, "-u", f"{s}/run_website_inbox_supply.py", "--daily", "--from-daily-job"],
    }


STEP_LOGS = {
    "recover_existing_leads": "recover_eligible_leads.log",
    "reverify_stuck_leads": "reverify_stuck_leads.log",
    "outreach_cycle": "outreach_cycle.log",
    "sourcing_pass": "location_sourcing_cycle.log",
    "website_inbox_supply": "website_inbox_supply.log",
}


def run_subprocess_step(name: str, argv: list[str]) -> StepResult:
    started = _now()
    with open(LOGS / STEP_LOGS[name], "a", encoding="utf-8") as log:
        log.write(f"\n=== [daily_lead_supply] step {name} starting {started} ===\n")
        log.flush()
        try:
            proc = subprocess.run(argv, cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT,
                                  timeout=STEP_TIMEOUT_SECONDS)
            return StepResult(name, proc.returncode, started, _now())
        except subprocess.TimeoutExpired:
            return StepResult(name, None, started, _now(), note=f"timed out after {STEP_TIMEOUT_SECONDS}s")


@dataclass
class PassOutcome:
    real_paid_calls: int  # completed Apify account-3 calls in the pass window
    discovered: int  # leads discovered by sourcing runs in the pass window
    budget_blocked: int  # account-3 calls refused by the budget circuit breaker
    campaigns_with_deficit: int


def should_run_another_pass(outcome: PassOutcome, passes_done: int, max_passes: int) -> tuple[bool, str]:
    """Bounded, adaptive decision - never loops on its own."""
    if passes_done >= max_passes:
        return False, f"reached --max-sourcing-passes ({max_passes})"
    if outcome.campaigns_with_deficit == 0:
        return False, "every campaign's target + reserve is covered"
    if outcome.real_paid_calls == 0 and outcome.discovered == 0:
        return False, "the last pass made no provider call and found nothing (budget/quota exhausted or no work left)"
    if outcome.budget_blocked and outcome.real_paid_calls == 0:
        return False, "the paid-discovery budget refused every call in the last pass"
    return True, "deficits remain and the last pass still made real progress"


def measure_pass(conn, since_iso: str, campaigns, pipeline_config, only_campaigns=None) -> PassOutcome:
    import leadgen.campaigns.target_tracking as target_tracking

    paid = conn.execute(
        "SELECT SUM(status = 'completed') AS done, SUM(status = 'blocked') AS blocked "
        "FROM apify_paid_budget_calls WHERE created_at >= ?", (since_iso,),
    ).fetchone()
    discovered = 0
    for row in conn.execute("SELECT counts_json FROM runs WHERE started_at >= ?", (since_iso,)):
        try:
            discovered += int((json.loads(row["counts_json"] or "{}") or {}).get("discovered") or 0)
        except (ValueError, TypeError):
            pass
    deficits = target_tracking.compute_sourcing_deficits(conn, campaigns, pipeline_config)
    if only_campaigns:
        deficits = {cid: v for cid, v in deficits.items() if cid in only_campaigns}
    return PassOutcome(
        real_paid_calls=int(paid["done"] or 0), discovered=discovered, budget_blocked=int(paid["blocked"] or 0),
        campaigns_with_deficit=sum(1 for v in deficits.values() if v > 0),
    )


def already_ran_today(conn) -> bool:
    """True once a daily run has really finished today: completed, or partial
    for a NON-network reason. An infrastructure_failure (network/DNS outage)
    never ends the day - the next scheduled start may try again."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM runs WHERE started_at >= ? AND status IN (?, ?) AND counts_json LIKE ?",
        (f"{day}T00:00:00", *DONE_STATUSES, f'%"cycle_type": "{CYCLE_TYPE}"%'),
    ).fetchone()
    return int(row["n"]) > 0


def attempts_today(conn) -> int:
    """Every daily-run attempt started today, whatever its outcome - bounds
    re-attempts after outages (--max-daily-attempts), so a flaky network can
    never turn into a retry loop."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM runs WHERE started_at >= ? AND counts_json LIKE ?",
        (f"{day}T00:00:00", f'%"cycle_type": "{CYCLE_TYPE}"%'),
    ).fetchone()
    return int(row["n"])


def network_preflight(hosts=REQUIRED_HOSTS, *, resolver=None) -> list[str]:
    """DNS-resolves each required host (no request is sent). Returns the
    hosts that could NOT be resolved; empty = network usable."""
    import socket

    resolve = resolver or socket.getaddrinfo
    failed = []
    for host in hosts:
        try:
            resolve(host, 443)
        except OSError:
            failed.append(host)
    return failed


def wait_for_network(hosts=REQUIRED_HOSTS, *, attempts: int = 6, interval_seconds: float = 30.0,
                     resolver=None, sleep=None) -> list[str]:
    """Bounded wait for the network (a machine waking from sleep often has
    no DNS for a minute or two). -> hosts still failing after the last try."""
    import time

    nap = sleep or time.sleep
    failed: list[str] = []
    for attempt in range(max(attempts, 1)):
        failed = network_preflight(hosts, resolver=resolver)
        if not failed:
            return []
        if attempt < attempts - 1:
            nap(interval_seconds)
    return failed


def network_errors_since(conn, since_iso: str) -> int:
    """processing_errors recorded since `since_iso` whose message carries a
    transient network/DNS failure signature."""
    clauses = " OR ".join("message LIKE ?" for _ in NETWORK_ERROR_PATTERNS)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM processing_errors WHERE timestamp >= ? AND ({clauses})",
        (since_iso, *[f"%{p}%" for p in NETWORK_ERROR_PATTERNS]),
    ).fetchone()
    return int(row["n"])


def classify_run_status(steps: list[dict], network_error_count: int) -> str:
    """infrastructure_failure if the network failed during the run (any
    step's work may be incomplete for that reason); otherwise partial if a
    step failed, completed if none did."""
    if network_error_count > 0:
        return INFRA_FAILURE_STATUS
    failed = [s for s in steps if "returncode" in s and s["returncode"] != 0]  # None = timed out
    return "partial" if failed else "completed"


def record_infrastructure_failure(conn, pipeline_config, failed_hosts: list[str]) -> None:
    """A run that never started its steps because the network was down -
    recorded (never silent), and NOT counted as the day's run."""
    from leadgen.observability.run_log import RunCounters, finish_run, start_run
    from leadgen.storage import repository

    run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                    config_version=pipeline_config.pipeline_version, dry_run=False)
    run = finish_run(conn, run, status=INFRA_FAILURE_STATUS, counters=RunCounters())
    run.counts = {**(run.counts or {}), "cycle_type": CYCLE_TYPE, "steps": [],
                  "preflight_failed_hosts": list(failed_hosts), "emails_sent": 0}
    repository.update_run(conn, run)


def reconcile_costs_step(conn, cost_policy, reconcile=None) -> dict:
    """Free, read-only towards Apify: record actual per-run costs so the
    existing daily / per-workflow caps measure real spend during the day.
    2026-10-28: waits (bounded) for each run's cost to SETTLE before writing
    it. `stop_paid_work` is set when a cost is still unsettled after the wait,
    or when reconciliation failed - run_daily() then starts no further
    sourcing pass (the unsettled rows keep counting at their estimate)."""
    from leadgen.common.apify_cost_reconciliation import reconcile_paid_account

    try:
        report, problem = (reconcile or reconcile_paid_account)(conn, cost_policy, apply=True)
    except Exception as exc:  # noqa: BLE001 - recorded; caps keep using estimates; no further paid pass
        return {"name": "reconcile_apify_costs", "result": f"failed: {type(exc).__name__}", "stop_paid_work": True}
    if problem:
        return {"name": "reconcile_apify_costs", "result": f"skipped: {problem}"}
    pending = getattr(report, "pending", {}) or {}
    step = {"name": "reconcile_apify_costs",
            "result": f"matched {len(report.matched)} call(s), {len(pending)} cost(s) not settled, "
                      f"{len(report.unmatched_rows)} still estimated"}
    if pending:
        step["stop_paid_work"] = True
        step["pending"] = {str(k): v for k, v in pending.items()}
    return step


def refresh_hunter_quota(conn, cost_policy) -> str:
    import os

    from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
    from leadgen.sourcing.providers import refresh_hunter_quota_pools

    key = os.environ.get("HUNTER_API_KEY")
    if not key:
        return "skipped: HUNTER_API_KEY not configured"
    status = refresh_hunter_quota_pools(conn, HunterClient(key, RequestsHttpTransport()), cost_policy)
    pools = {p: repository_pool(conn, p) for p in ("searches", "verifications")}
    return f"{status.value} {pools}"


def repository_pool(conn, pool: str) -> str:
    from leadgen.storage import repository

    q = repository.get_quota_pool(conn, "hunter", pool)
    return "unknown" if q is None else f"{q.used}/{q.limit_value}"


def run_daily(conn, *, campaigns, pipeline_config, cost_policy, args, step_runner=run_subprocess_step) -> dict:
    """The ordered daily run. `step_runner` is the test seam."""
    from leadgen.observability.run_log import start_run
    from leadgen.storage import repository

    run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                    config_version=pipeline_config.pipeline_version, dry_run=False)
    started_at = run.started_at
    steps: list[dict] = []
    pass_decisions: list[dict] = []
    # 2026-11-02: recorded from the START (not only at the end), so a run the
    # machine kills mid-way is still identifiable as a daily attempt (attempts_
    # today) with every step it finished, and is never finalized by its own
    # child steps (run_log.finalize_interrupted_runs honours owner_pid).
    _checkpoint(conn, run, steps, pass_decisions)
    try:
        return _run_daily_steps(conn, run, steps, pass_decisions, campaigns=campaigns,
                                pipeline_config=pipeline_config, cost_policy=cost_policy, args=args,
                                step_runner=step_runner)
    except BaseException as exc:
        # never silent (CLAUDE.md §7): the run row says it failed, where, and why
        from leadgen.observability.run_log import RunCounters, finish_run

        run = finish_run(conn, run, status="failed", counters=RunCounters())
        run.counts = {**(run.counts or {}), **_progress(steps, pass_decisions),
                      "finalization_completed": False, "run_status": "failed",
                      "failure": {"error_type": type(exc).__name__, "message": str(exc)[:500],
                                  "after_step": steps[-1]["name"] if steps else None}}
        repository.update_run(conn, run)
        raise


def _progress(steps: list[dict], pass_decisions: list[dict]) -> dict:
    return {"cycle_type": CYCLE_TYPE, "owner_pid": os.getpid(), "steps": list(steps),
            "sourcing_passes": list(pass_decisions), "last_checkpoint_at": _now()}


def _checkpoint(conn, run, steps: list[dict], pass_decisions: list[dict]) -> None:
    from leadgen.storage import repository

    run.counts = {**(run.counts or {}), **_progress(steps, pass_decisions), "finalization_completed": False}
    repository.update_run(conn, run)


def run_activity(conn, started_at: str) -> dict:
    """What this run actually did, read back from the records it wrote:
    confirmed exports per campaign, export failures/blocks, leads discovered
    and pairs qualified since the run started."""
    exported = {r[0]: r[1] for r in conn.execute(
        "SELECT campaign_id, COUNT(*) FROM export_records WHERE status = 'exported' AND exported_at >= ? "
        "GROUP BY campaign_id ORDER BY campaign_id", (started_at,))}
    problems: dict[str, dict[str, int]] = {}
    for status, campaign_id, n in conn.execute(
            "SELECT assignment_status, campaign_id, COUNT(*) FROM campaign_assignments WHERE created_at >= ? "
            "AND assignment_status IN ('export_failed', 'export_blocked') GROUP BY 1, 2", (started_at,)):
        problems.setdefault(status, {})[campaign_id] = n
    return {
        "exports_this_run_by_campaign": exported,
        "exports_this_run_total": sum(exported.values()),
        "export_failed_this_run": problems.get("export_failed", {}),
        "export_blocked_this_run": problems.get("export_blocked", {}),
        "leads_discovered_this_run": conn.execute(
            "SELECT COUNT(*) FROM leads WHERE created_at >= ?", (started_at,)).fetchone()[0],
        "pairs_qualified_this_run": conn.execute(
            "SELECT COUNT(DISTINCT lead_id || ':' || campaign_id) FROM campaign_assignments WHERE created_at >= ? "
            "AND assignment_status = 'assigned'", (started_at,)).fetchone()[0],
    }


def _run_daily_steps(conn, run, steps, pass_decisions, *, campaigns, pipeline_config, cost_policy, args,
                     step_runner) -> dict:
    from leadgen.observability.run_log import RunCounters, finish_run
    from leadgen.observability.supply_report import build_supply_report, provider_conditions
    from leadgen.storage import repository

    started_at = run.started_at
    commands = build_step_commands(
        started_at, reverify_since=args.reverify_since, recovery_max_leads=args.recovery_max_leads,
        reverify_max_leads=args.reverify_max_leads, units_per_pass=args.units_per_pass,
        locations_per_pass=args.locations_per_pass, sourcing_campaigns=getattr(args, "campaigns", None),
        one_campaign_per_lead_per_day=pipeline_config.one_campaign_per_lead_per_day,
    )

    try:
        steps.append({"name": "hunter_quota_refresh", "result": refresh_hunter_quota(conn, cost_policy)})
    except Exception as exc:  # noqa: BLE001 - recorded, never fatal: the quota gate then simply stays as it was
        steps.append({"name": "hunter_quota_refresh", "result": f"failed: {type(exc).__name__}"})
    _checkpoint(conn, run, steps, pass_decisions)

    for name in ("recover_existing_leads", "reverify_stuck_leads", "outreach_cycle"):
        steps.append(asdict(step_runner(name, commands[name])))
        _checkpoint(conn, run, steps, pass_decisions)

    passes = 0
    while True:
        reconcile_step = reconcile_costs_step(conn, cost_policy, getattr(args, "reconcile", None))
        steps.append(reconcile_step)
        _checkpoint(conn, run, steps, pass_decisions)
        if reconcile_step.get("stop_paid_work"):
            pass_decisions.append({"pass": passes + 1, "real_paid_calls": 0, "discovered": 0, "budget_blocked": 0,
                                   "run_another": False,
                                   "reason": f"not started: Apify cost reconciliation {reconcile_step['result']}"})
            break
        pass_started = _now()
        steps.append(asdict(step_runner("sourcing_pass", commands["sourcing_pass"])))
        passes += 1
        outcome = measure_pass(conn, pass_started, campaigns, pipeline_config, getattr(args, "campaigns", None))
        again, why = should_run_another_pass(outcome, passes, args.max_sourcing_passes)
        pass_decisions.append({"pass": passes, **asdict(outcome), "run_another": again, "reason": why})
        _checkpoint(conn, run, steps, pass_decisions)
        if not again:
            break

    if not getattr(args, "skip_website_inbox", False):
        steps.append(asdict(step_runner("website_inbox_supply", commands["website_inbox_supply"])))
        _checkpoint(conn, run, steps, pass_decisions)

    if not pipeline_config.one_campaign_per_lead_per_day:
        # 2026-11-13: leads found by today's passes / inbox step were exported
        # to ONE campaign by the pipeline; this second (free, local) outreach
        # cycle exports their other matches the same day.
        steps.append(asdict(step_runner("outreach_cycle", commands["outreach_cycle"])))
        _checkpoint(conn, run, steps, pass_decisions)

    steps.append(reconcile_costs_step(conn, cost_policy, getattr(args, "reconcile", None)))
    report = build_supply_report(conn, campaigns, pipeline_config, run_started_at=started_at, cost_policy=cost_policy)
    spend = conn.execute(
        "SELECT ROUND(SUM(estimated_cost_usd), 2) AS est, COUNT(*) AS n, "
        "ROUND(SUM(CASE WHEN actual_cost_usd IS NOT NULL THEN actual_cost_usd END), 4) AS actual, "
        "SUM(actual_cost_usd IS NULL) AS unconfirmed FROM apify_paid_budget_calls "
        "WHERE created_at >= ? AND status != 'blocked'", (started_at,),
    ).fetchone()
    summary = {
        "cycle_type": CYCLE_TYPE,
        "steps": steps,
        "sourcing_passes": pass_decisions,
        "campaigns": [asdict(s) for s in report.campaigns],
        "distinct_waiting_leads": report.distinct_waiting_leads,
        "distinct_leads_requiring_verification": report.distinct_leads_requiring_verification,
        "paid_budget_today": report.paid_budget,
        "apify_account3_calls_this_run": int(spend["n"] or 0),
        "apify_account3_estimated_spend_usd_this_run": float(spend["est"] or 0.0),
        "apify_account3_actual_spend_usd_this_run": float(spend["actual"] or 0.0),
        "apify_account3_calls_without_actual_cost_this_run": int(spend["unconfirmed"] or 0),
        "provider_conditions_this_run": provider_conditions(conn, started_at),
        "emails_sent": 0,
        **run_activity(conn, started_at),
    }
    status = classify_run_status(steps, network_errors_since(conn, started_at))
    summary["run_status"] = status
    run = finish_run(conn, run, status=status, counters=RunCounters())
    run.counts = {**(run.counts or {}), **summary, "finalization_completed": True}
    repository.update_run(conn, run)
    return summary


def print_summary(summary: dict) -> None:
    print()
    print("=== Daily lead supply - per campaign (today = UTC day; only CONFIRMED Sheet rows count as exported) ===")
    print(f"{'campaign':9} {'target':>6} {'exported':>8} {'gap':>4} {'waiting':>7} {'shared':>6} "
          f"{'verify':>6} {'not-qual':>8} {'to-source':>9}  status")
    for c in summary["campaigns"]:
        not_q = sum(c["discovered_not_qualified"].values())
        print(f"{c['campaign_id']:9} {c['target_today']:>6} {c['exported_today_confirmed']:>8} "
              f"{c['remaining_target_gap']:>4} {c['waiting_eligible']:>7} {c['waiting_shared_with_other_campaigns']:>6} "
              f"{c['requiring_verification']:>6} {not_q:>8} {c['sourcing_need']:>9}  {c['status']}: {c['detail']}")
        for action in c["next_actions"]:
            print(f"{'':11}next: {action}")
    print()
    print(f"Distinct leads waiting for ANY campaign: {summary['distinct_waiting_leads']} "
          f"(the per-campaign 'waiting' column overlaps where one lead matches several campaigns - see 'shared')")
    print(f"Distinct leads requiring verification: {summary['distinct_leads_requiring_verification']}")
    print()
    for s in summary["steps"]:
        print(f"step {s['name']}: {s.get('returncode', s.get('result'))} {s.get('note', '')}")
    for p in summary["sourcing_passes"]:
        print(f"sourcing pass {p['pass']}: paid_calls={p['real_paid_calls']} discovered={p['discovered']} "
              f"budget_blocked={p['budget_blocked']} -> {'another pass' if p['run_another'] else 'stop'} ({p['reason']})")
    b = summary["paid_budget_today"]
    print(f"Apify account 3: {summary['apify_account3_calls_this_run']} call(s) this run - actual "
          f"${summary.get('apify_account3_actual_spend_usd_this_run', 0.0):.4f} from Apify run records, "
          f"{summary.get('apify_account3_calls_without_actual_cost_this_run', 0)} call(s) still at their estimate "
          f"(estimate total ${summary['apify_account3_estimated_spend_usd_this_run']:.2f}); today "
          f"{b['calls_today']} call(s), ${b['estimated_spend_today_usd']:.2f} counted against the "
          f"${b['daily_cap_usd']} daily cap (actual where known, else estimate)")
    if summary.get("run_status") == INFRA_FAILURE_STATUS:
        print("RUN STATUS: infrastructure_failure (network/DNS errors during the run) - NOT counted as today's "
              "run; the next scheduled start may re-attempt (bounded by --max-daily-attempts).")
    print("Provider conditions today (outages/quotas/refusals - NOT zero-result searches): "
          + (", ".join(f"{k} x{v}" for k, v in list(summary["provider_conditions_this_run"].items())[:8]) or "none"))
    if "exports_this_run_by_campaign" in summary:
        print(f"Exported by this run (confirmed export records): {summary['exports_this_run_total']} "
              + (", ".join(f"{k} {v}" for k, v in summary["exports_this_run_by_campaign"].items()) or "-")
              + f"; export_failed {summary['export_failed_this_run'] or 0}, "
                f"export_blocked {summary['export_blocked_this_run'] or 0}")
        print(f"Discovered this run: {summary['leads_discovered_this_run']} lead(s); "
              f"qualified (lead, campaign) pairs: {summary['pairs_qualified_this_run']}")
    print("Emails sent: 0 (this pipeline never sends email - it only writes Google Sheet rows)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--max-sourcing-passes", type=int, default=3)
    parser.add_argument(
        "--campaigns", type=lambda v: [c.strip() for c in v.split(",") if c.strip()], default=None,
        metavar="camp-01,camp-02",
        help="manual runs only: restrict the SOURCING passes to these campaigns (recovery, re-verification and "
             "the outreach cycle still cover every campaign). The schedule never passes this.",
    )
    parser.add_argument("--skip-website-inbox", action="store_true",
                        help="skip the camp-05..08 website business-inbox step")
    parser.add_argument("--units-per-pass", type=int, default=8)
    parser.add_argument("--locations-per-pass", type=int, default=4)
    parser.add_argument("--recovery-max-leads", type=int, default=50)
    parser.add_argument("--reverify-max-leads", type=int, default=40)
    parser.add_argument("--reverify-since", default="2026-08-01",
                        help="re-verify stuck leads created on/after this ISO date")
    parser.add_argument("--max-daily-attempts", type=int, default=3,
                        help="hard cap on daily-run attempts per UTC day, including outage-failed ones")
    parser.add_argument("--network-wait-attempts", type=int, default=6,
                        help="DNS pre-flight tries before giving up (30 s apart)")
    parser.add_argument("--force-same-day", action="store_true",
                        help="run even though a daily run already completed today (never used by the schedule)")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config
    from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation
    from leadgen.storage.db import connect, init_db

    print(f"=== Daily lead supply run starting {_now()} ===")
    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"], cost_policy=cost_policy)
    except ConfigValidationError as exc:
        print(f"FATAL: configuration invalid - nothing processed: {exc.errors}")
        return 2
    from leadgen.common.run_lock import RunLock, RunLockHeld

    lock = RunLock(LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: another daily lead-supply run is in progress ({exc}) - nothing processed.")
        return 0
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    try:
        if already_ran_today(conn) and not args.force_same_day:
            print("A daily lead-supply run already completed today (UTC) - nothing to do. "
                  "This prevents a catch-up start from running a second outreach cycle the same day.")
            return 0
        if attempts_today(conn) >= args.max_daily_attempts and not args.force_same_day:
            print(f"{attempts_today(conn)} daily-run attempt(s) already made today (limit "
                  f"{args.max_daily_attempts}) - not trying again until tomorrow.")
            return 0
        failed_hosts = wait_for_network(attempts=args.network_wait_attempts)
        if failed_hosts:
            record_infrastructure_failure(conn, pipeline_config, failed_hosts)
            print(f"NETWORK UNAVAILABLE: could not resolve {failed_hosts} - nothing processed. Recorded as "
                  f"{INFRA_FAILURE_STATUS}; the next scheduled start may try again.")
            return 3
        summary = run_daily(conn, campaigns=campaigns, pipeline_config=pipeline_config,
                            cost_policy=cost_policy, args=args)
        print_summary(summary)
        return 3 if summary.get("run_status") == INFRA_FAILURE_STATUS else 0
    finally:
        try:
            conn.close()
        finally:
            lock.release()  # always - even if closing the database fails


if __name__ == "__main__":
    sys.exit(main())
