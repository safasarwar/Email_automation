"""Reconcile the paid Apify account's local budget ledger against Apify's own
run records (2026-10-26) - see leadgen/common/apify_cost_reconciliation.py.

Free and read-only towards Apify (GET /v2/actor-runs and GET
/v2/users/me/limits only - no Actor is started). Report-only unless --apply,
which writes each UNAMBIGUOUSLY matched row's real cost (once). Never
changes a budget cap.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import load_cost_policy  # noqa: E402
from leadgen.common.apify_cost_reconciliation import reconcile_paid_account  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402


def run(conn, *, apply: bool, client=None):
    cost_policy = load_cost_policy(REPO_ROOT / "config" / "cost_policy.yaml")
    return reconcile_paid_account(conn, cost_policy, apply=apply, client=client)


def print_report(report) -> None:
    print(f"account {report.account_label}:")
    print(f"  ledger rows matched to a real Apify run this time: {len(report.matched)} "
          f"(actual ${sum(m[2] for m in report.matched):.4f})")
    print(f"  rows already carrying an actual cost before this run: {report.already_actual}")
    pending = getattr(report, "pending", {}) or {}
    print(f"  rows whose run cost is NOT SETTLED yet (nothing written, still at estimate): {len(pending)}"
          f"{' - timed out waiting' if getattr(report, 'timed_out', False) else ''}")
    for ledger_id, reason in sorted(pending.items()):
        print(f"      ledger {ledger_id}: {reason}")
    print(f"  rows left at their ESTIMATE (not confirmed spend): {len(report.unmatched_rows)}")
    reasons: dict[str, int] = {}
    for reason in report.unmatched_rows.values():
        reasons[reason] = reasons.get(reason, 0) + 1
    for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        print(f"      {n} x {reason}")
    print(f"  ledger total at estimates: ${report.ledger_estimate_usd:.4f}")
    print(f"  ledger: actual-recorded ${report.ledger_actual_usd:.4f} + still-estimated "
          f"${report.ledger_estimate_only_usd:.4f}")
    print(f"  Apify run records in the period: ${report.run_records_usd:.4f} "
          f"({len(report.unattributed_runs)} run(s) not attributed to any ledger row)")
    if report.meter_usd is not None:
        print(f"  account-wide meter (separate, never split per run): ${report.meter_usd:.2f} "
              f"observed {report.meter_observed_at}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write matched actual costs (default: report only)")
    args = parser.parse_args()
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    try:
        report, problem = run(conn, apply=args.apply)
        if problem:
            print(f"NOTE: {problem} - nothing reconciled.")
            return 0
        print_report(report)
        print("(report only - re-run with --apply to record the matched actual costs)" if not args.apply else "applied.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
