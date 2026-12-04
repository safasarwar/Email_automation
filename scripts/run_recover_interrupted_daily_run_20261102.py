"""2026-11-02: recover the daily lead-supply run that started 2026-11-02
04:17:34Z (09:17 local, UTC+5) and was killed by an unclean system shutdown
(Windows System log: Kernel-Power 41 / EventLog 6008, reboot 09:40:29 local).

What is wrong: the run row is 'interrupted' with ended_at 04:18:29Z and no
counts - that status/time was written minutes into the run by its OWN
outreach step (run_log.finalize_interrupted_runs, fixed 2026-11-02), and the
end-of-run summary was never written because the process died. The lock file
data/locks/daily_lead_supply.lock (PID 6728) was left behind.

What this does (report only by default; --apply writes):
  * adds a `recovered` block to that run's counts_json, built ONLY from
    records the run's own steps wrote (child run rows, export_records, the
    Apify ledger) plus the observed cause. Status stays 'interrupted' (never
    'completed'/'partial': its final steps are not confirmed), ended_at is left
    as stored and explained - nothing is invented;
  * releases the stale lock through the project's normal recovery
    (RunLock.acquire() reclaims a lock whose PID is gone / older than the age
    ceiling, then release()), after saving its contents to
    data/locks/recovered/. A lock whose PID is running is left alone.
Backs up the database first. Idempotent: a run already carrying `recovered`
is not changed again.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.common.run_lock import RunLock, RunLockHeld, _pid_is_running, _read_lock_info  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
LOCK_PATH = REPO_ROOT / "data" / "locks" / "daily_lead_supply.lock"
RUN_ID = "81fd1c4e952f45dd9d7958a1ca7c4605"
EXPECTED_STARTED = "2026-11-02T04:17:34"
CAUSE = ("process killed by an unclean system shutdown - Windows System log Kernel-Power 41 / EventLog 6008, "
         "reboot at 2026-11-02 09:40:29 local (UTC+5); the end-of-run summary was never written")


def build_recovery(conn) -> dict:
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (RUN_ID,)).fetchone()
    started = run["started_at"]
    nxt = conn.execute("SELECT MIN(started_at) FROM runs WHERE started_at > ? AND counts_json LIKE "
                       "'%\"cycle_type\": \"daily_lead_supply\"%'", (started,)).fetchone()[0]
    window_end = nxt or datetime.now(timezone.utc).isoformat()
    children = []
    for r in conn.execute("SELECT run_id, started_at, ended_at, status, counts_json FROM runs WHERE started_at > ? "
                          "AND started_at < ? AND run_id != ? ORDER BY started_at", (started, window_end, RUN_ID)):
        c = json.loads(r["counts_json"] or "{}")
        children.append({"run_id": r["run_id"], "started_at": r["started_at"], "ended_at": r["ended_at"],
                         "status": r["status"], "cycle_type": c.get("cycle_type", "sourcing/pipeline"),
                         "exported": c.get("exported")})
    exports = {k: v for k, v in conn.execute(
        "SELECT campaign_id, COUNT(*) FROM export_records WHERE status = 'exported' AND exported_at >= ? "
        "AND exported_at < ? GROUP BY 1 ORDER BY 1", (started, window_end))}
    unfinished = conn.execute("SELECT COUNT(*) FROM export_records WHERE status != 'exported' AND run_id IN "
                              "(SELECT run_id FROM runs WHERE started_at >= ? AND started_at < ?)",
                              (started, window_end)).fetchone()[0]
    ledger = conn.execute(
        "SELECT COUNT(*), SUM(status = 'completed'), SUM(status = 'blocked'), ROUND(SUM(actual_cost_usd), 5), "
        "SUM(status != 'blocked' AND actual_cost_usd IS NULL) FROM apify_paid_budget_calls "
        "WHERE created_at >= ? AND created_at < ?", (started, window_end)).fetchone()
    last_child_end = max((c["ended_at"] for c in children if c["ended_at"]), default=None)
    return {
        "recovered_at": datetime.now(timezone.utc).isoformat(),
        "cause": CAUSE,
        "final_status": "interrupted - not reconstructable as completed/partial: the last sourcing pass, the "
                        "final cost reconciliation and the supply report are not confirmed",
        "ended_at_note": (f"stored ended_at {run['ended_at']} was written by this run's own outreach step "
                          "(finalize_interrupted_runs defect, fixed 2026-11-02), not by the end of the run; "
                          f"last recorded activity: a child run ended {last_child_end}"),
        "child_runs": children,
        "exports_confirmed_by_campaign": exports,
        "exports_confirmed_total": sum(exports.values()),
        "exports_note": "each confirmed in its campaign sheet by export_id on 2026-11-02 (1 row each, none missing)",
        "unfinished_export_records": unfinished,
        "apify_ledger_in_window": {"rows": ledger[0], "completed": ledger[1] or 0, "blocked": ledger[2] or 0,
                                   "actual_cost_usd": ledger[3] or 0.0, "without_actual_cost": ledger[4] or 0},
        "unknown": ["campaign-level discovery/qualification totals for the run (no end-of-run report)",
                    "whether the third sourcing pass finished"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    conn = sqlite3.connect(str(PROD_DB) if args.apply else f"file:{PROD_DB}?mode=ro", uri=not args.apply)
    conn.row_factory = sqlite3.Row
    try:
        run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (RUN_ID,)).fetchone()
        if run is None or not run["started_at"].startswith(EXPECTED_STARTED):
            print("STOP: run not found or not the expected one - nothing done.")
            return 2
        counts = json.loads(run["counts_json"] or "{}")
        recovery = counts.get("recovered") or build_recovery(conn)
        print(json.dumps({"run_id": RUN_ID, "status": run["status"], "started_at": run["started_at"],
                          "ended_at": run["ended_at"], "recovered": recovery}, indent=1))

        lock_state = "absent"
        if LOCK_PATH.exists():
            info = _read_lock_info(LOCK_PATH)
            alive = info.pid is not None and _pid_is_running(info.pid)
            lock_state = f"present: pid {info.pid} {'RUNNING - left alone' if alive else 'not running (stale)'}"
        print(f"lock: {lock_state}")
        if not args.apply:
            print("REPORT ONLY - re-run with --apply.")
            return 0

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = sqlite3.connect(str(REPO_ROOT / "data" / f"leadgen_before_run_recovery_{stamp}.db"))
        conn.backup(backup)
        backup.close()
        if "recovered" not in counts:
            counts.update({"cycle_type": "daily_lead_supply", "run_status": "interrupted",
                           "finalization_completed": False, "recovered": recovery})
            with conn:
                conn.execute("UPDATE runs SET counts_json = ? WHERE run_id = ? AND status = 'interrupted'",
                             (json.dumps(counts), RUN_ID))
            print("run record: recovery block written (status unchanged: interrupted)")
        else:
            print("run record: already recovered - unchanged")

        if LOCK_PATH.exists():
            saved = REPO_ROOT / "data" / "locks" / "recovered" / f"daily_lead_supply_{stamp}.lock.txt"
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_text(LOCK_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            lock = RunLock(LOCK_PATH)
            try:
                lock.acquire()  # the normal stale-lock reclaim; raises if the holder is alive
            except RunLockHeld as exc:
                print(f"lock: NOT removed - {exc}")
                return 2
            lock.release()
            print(f"lock: stale lock reclaimed and released (contents saved to {saved.relative_to(REPO_ROOT)})")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
