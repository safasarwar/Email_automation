# CLAUDE.md §18. Every pipeline execution gets a unique run_id. Records
# start/end time, pipeline_version, config_version, and per-stage counts
# (discovered, valid, duplicates, suppressed, enriched, assigned per
# campaign, unmatched, ambiguous, prepared, exported, export_failures,
# provider quota/errors). Produces the end-of-run summary.

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field

from leadgen.common.ids import new_id, now_iso
from leadgen.storage import repository
from leadgen.storage.models import Run


@dataclass
class RunCounters:
    discovered: int = 0
    duplicates: int = 0
    suppressed: int = 0
    enriched: int = 0
    unmatched: int = 0
    ambiguous: int = 0
    assigned: dict = field(default_factory=dict)  # campaign_id -> count
    prepared: int = 0
    exported: int = 0
    export_blocked: int = 0
    export_failed: int = 0
    provider_errors: int = 0

    def record_assignment(self, campaign_id: str | None) -> None:
        if campaign_id is None:
            return
        self.assigned[campaign_id] = self.assigned.get(campaign_id, 0) + 1

    def as_dict(self) -> dict:
        return asdict(self)


def start_run(
    conn: sqlite3.Connection,
    *,
    pipeline_version: int | None,
    config_version: int | None,
    dry_run: bool,
) -> Run:
    run = Run(
        run_id=new_id(),
        started_at=now_iso(),
        dry_run=dry_run,
        pipeline_version=pipeline_version,
        config_version=config_version,
        status="running",
    )
    repository.insert_run(conn, run)
    return run


def finish_run(conn: sqlite3.Connection, run: Run, *, status: str, counters: RunCounters) -> Run:
    run.ended_at = now_iso()
    run.status = status
    run.counts = counters.as_dict()
    repository.update_run(conn, run)
    return run


# 2026-09-21 "interrupted production run" fix: a real bounded geographic-
# sourcing run crashed (an uncaught provider exception - since fixed, see
# leadgen/common/retry.py's is_transient_network_error()) while inside
# leadgen.pipeline.run_pipeline()'s own per-adapter loop, after start_run()
# had already inserted a `runs` row but before anything ever called
# finish_run() on it - leaving that row's status stuck at "running"
# forever, indistinguishable from a run that is still genuinely in
# progress. Two independent, non-redundant fixes (CLAUDE.md: use the
# existing run-lock/state architecture, not a second one):
#
#   1. run_pipeline() itself now wraps its per-adapter loop in a
#      try/except that calls finish_run(status="interrupted") with
#      whatever counters accumulated before the failure, then RE-RAISES -
#      so a caller (e.g. run_bounded_location_sourcing_cycle()) still sees
#      the failure and correctly leaves the affected location-industry
#      unit pending, while the run record itself is immediately, properly
#      finalized instead of stuck. This covers every case where the
#      Python process is still alive to run an except block (a network
#      exception, cost-policy misconfiguration, an unexpected bug, etc.)
#      - exactly what actually happened in the real observed crash.
#   2. finalize_interrupted_runs() below is the second, independent
#      safety net for the one case (1) cannot cover: the process was
#      killed outright (Ctrl+C, OOM-kill, power loss) with no chance to
#      run ANY Python exception handler, so even (1)'s except block never
#      fires. Called once at the START of each real entrypoint script,
#      right after leadgen/common/run_lock.py's RunLock is acquired for
#      that cycle - holding that lock already guarantees no OTHER process
#      for the SAME cycle is concurrently running, so any "running" row
#      found at that point can only belong to a PAST process that is
#      definitely no longer alive, never the current one.
#
# Neither fix invents a second run/state table - both operate on the
# SAME `runs` table and its existing status column, just with one new
# terminal value ("interrupted", alongside the existing "completed").
# Preserves every other field untouched (started_at, counts_json if any
# partial value was captured, pipeline_version, etc.) - CLAUDE.md §17:
# never delete historical processing information. Marking units complete
# is a COMPLETELY SEPARATE mechanism (leadgen/storage/repository.py's
# location_industry_units table, written only by leadgen.pipeline.
# run_bounded_location_sourcing_cycle() after a unit's run_pipeline() call
# actually returns) - finalizing a stuck `runs` row here never touches
# that table and can never falsely mark a unit complete.
def _owner_still_running(counts_json: str | None, started_at: str | None) -> bool:
    import json
    from datetime import datetime, timezone

    from leadgen.common.run_lock import DEFAULT_MAX_AGE_SECONDS, _pid_is_running

    try:
        owner = (json.loads(counts_json) if counts_json else {}).get("owner_pid")
        started = datetime.fromisoformat(started_at) if started_at else None
    except (ValueError, TypeError, AttributeError):
        return False
    if not owner or started is None:
        return False
    if (datetime.now(timezone.utc) - started).total_seconds() > DEFAULT_MAX_AGE_SECONDS:
        return False
    return _pid_is_running(int(owner))


def finalize_interrupted_runs(conn: sqlite3.Connection) -> list[str]:
    """Finds every `runs` row still status="running" and finalizes it as
    status="interrupted" (ended_at set to now if not already set) -
    idempotent (a row already "interrupted"/"completed" is left alone) and
    safe to call on every script startup. Returns the run_ids finalized,
    for the caller to print/log - an empty list means there was nothing to
    clean up.

    2026-11-02 real defect: the daily job's own run row is 'running' while its
    child steps run, and the outreach step calls this at startup - so the
    parent was marked 'interrupted' minutes into a healthy run. A row that
    records its owner (counts_json "owner_pid") is skipped while that process
    is alive and the row is younger than the run-lock age ceiling; a dead or
    unknown owner, or an older row, is finalized exactly as before."""
    rows = conn.execute("SELECT run_id, started_at, counts_json FROM runs WHERE status = 'running'").fetchall()
    run_ids = [row["run_id"] for row in rows if not _owner_still_running(row["counts_json"], row["started_at"])]
    if run_ids:
        now = now_iso()
        with conn:
            conn.executemany(
                "UPDATE runs SET status = 'interrupted', ended_at = COALESCE(ended_at, ?) "
                "WHERE run_id = ? AND status = 'running'",
                [(now, run_id) for run_id in run_ids],
            )
    return run_ids


def find_duplicate_exports_for_run(conn: sqlite3.Connection, run_id: str) -> dict[str, list[str]]:
    """Diagnostic helper (2026-09-11) for real-provider smoke-test scripts:
    which leads were exported to MORE THAN ONE campaign DURING this specific
    run_id. Returns {lead_id: [campaign_id, ...]} for only the leads that
    had 2+ "exported" assignment rows written in this run — an empty dict
    means no multi-campaign export happened in this run.

    CRITICAL: scoped strictly to `run_id` via
    leadgen.storage.repository.list_campaign_assignments_for_run() — never
    to the whole `leads`/`campaign_assignments` tables. A prior smoke-test
    script (scripts/run_real_hunter_smoke_test_20260911.py) queried
    repository.list_leads(conn) (every lead ever recorded, across every
    past run) for this same purpose and consequently reported unrelated
    historical multi-campaign exports from earlier real tests as if they
    were findings from that run — a genuine reporting defect. This function
    exists specifically so no future script can repeat that mistake; see
    tests/test_run_log.py's regression test."""
    exported_by_lead: dict[str, list[str]] = {}
    for assignment in repository.list_campaign_assignments_for_run(conn, run_id):
        if assignment.assignment_status != "exported" or assignment.campaign_id is None:
            continue
        exported_by_lead.setdefault(assignment.lead_id, []).append(assignment.campaign_id)
    return {lead_id: campaign_ids for lead_id, campaign_ids in exported_by_lead.items() if len(campaign_ids) > 1}


def format_summary(run: Run) -> str:
    counts = run.counts or {}
    lines = [
        f"Run: {run.run_id}",
        f"Started: {run.started_at}",
        f"Ended: {run.ended_at}",
        f"Dry run: {run.dry_run}",
        f"Status: {run.status}",
    ]
    for key, value in counts.items():
        if key == "assigned":
            lines.append("Assigned:")
            for campaign_id, count in value.items():
                lines.append(f"  {campaign_id}: {count}")
        else:
            lines.append(f"{key.replace('_', ' ').capitalize()}: {value}")
    return "\n".join(lines)
