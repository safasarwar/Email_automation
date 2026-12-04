"""2026-10-28 one-off correction of FOUR paid-call ledger rows
(apify_paid_budget_calls) from the 2026-10-27 phrase-mode experiment, group 1.

Each was reconciled seconds after its run and recorded at the start fee
($0.00001) before Apify had settled the per-lead charges (the defect fixed
in leadgen/common/apify_cost_reconciliation.py the same day). The write-once
rule means the normal reconciler can never replace those values, so this
script does - for these four rows only, each guarded on:
  * the exact ledger id, workflow run id, task and matched Apify run id;
  * its CURRENT actual cost still being the early $0.00001;
  * Apify's own run detail (free GET) being SETTLED (settlement_problem) and
    equal to the verified final amount below.
Any mismatch -> nothing is written. Report-only unless --apply. Touches no
other ledger row, lead, assignment, export, sheet or review entry.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

from leadgen.common.apify_cost_reconciliation import ACTUAL_COST_SOURCE, settlement_problem  # noqa: E402
from leadgen.storage.db import connect  # noqa: E402

WORKFLOW_RUN_ID = "phrase_exp_20261027_g1_17fbe7ca"
TASK = "phrase_mode_experiment"
EARLY_VALUE = 0.00001
# ledger id -> (Apify run id, verified settled cost in USD)
CORRECTIONS = {
    1272: ("dawYv2W2PrkcmOX7X", 0.03001),
    1273: ("c8xk4NvlNQT7kq15p", 0.03001),
    1274: ("ySarwZX5vmdnSEbZZ", 0.03001),
    1275: ("SXWh58Kmh5Y9Q0fGi", 0.02801),
}


def check(conn, get_detail, now) -> list[str]:
    """-> problems (empty = every row may be corrected)."""
    problems = []
    for ledger_id, (run_id, expected) in CORRECTIONS.items():
        row = conn.execute("SELECT * FROM apify_paid_budget_calls WHERE id = ?", (ledger_id,)).fetchone()
        if row is None:
            problems.append(f"{ledger_id}: row not found")
            continue
        if (row["run_id"], row["task"], row["apify_run_id"], row["status"]) != (WORKFLOW_RUN_ID, TASK, run_id, "completed"):
            problems.append(f"{ledger_id}: not the expected experiment row ({row['run_id']}, {row['task']}, "
                            f"{row['apify_run_id']}, {row['status']})")
        if row["actual_cost_usd"] != EARLY_VALUE or row["actual_cost_source"] != ACTUAL_COST_SOURCE:
            problems.append(f"{ledger_id}: current actual {row['actual_cost_usd']} - not the early value; refusing")
        detail = get_detail(run_id)
        problem = settlement_problem(detail, now=now)
        if problem:
            problems.append(f"{ledger_id}: run {run_id} not settled ({problem})")
        elif round(float(detail["usageTotalUsd"]), 6) != expected:
            problems.append(f"{ledger_id}: run {run_id} settled at {detail['usageTotalUsd']}, expected {expected}")
    return problems


def apply(conn) -> int:
    changed = 0
    with conn:
        for ledger_id, (run_id, expected) in CORRECTIONS.items():
            changed += conn.execute(
                "UPDATE apify_paid_budget_calls SET actual_cost_usd = ? WHERE id = ? AND run_id = ? AND task = ? "
                "AND apify_run_id = ? AND actual_cost_usd = ?",
                (expected, ledger_id, WORKFLOW_RUN_ID, TASK, run_id, EARLY_VALUE)).rowcount
        if changed != len(CORRECTIONS):
            raise RuntimeError(f"expected {len(CORRECTIONS)} rows, updated {changed} - rolled back")
    return changed


def main() -> int:
    import os

    from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    load_dotenv(REPO_ROOT / ".env")
    client = ApifyClient(os.environ["APIFY_API_TOKEN_3"], RequestsHttpTransport(timeout_seconds=30))

    def get_detail(run_id):
        response = client.get_actor_run(run_id)  # free, read-only
        return (response.json_body or {}).get("data") if response.status_code == 200 else None

    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    try:
        problems = check(conn, get_detail, datetime.now(timezone.utc))
        for ledger_id, (run_id, expected) in CORRECTIONS.items():
            print(f"  ledger {ledger_id}: run {run_id} -> ${expected:.5f}")
        if problems:
            for p in problems:
                print(f"  REFUSED: {p}")
            return 2
        print(f"  verified: all {len(CORRECTIONS)} rows hold ${EARLY_VALUE} and their runs settled at the amounts above")
        if not args.apply:
            print("(report only - re-run with --apply to correct these four rows)")
            return 0
        print(f"  corrected {apply(conn)} row(s)")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
