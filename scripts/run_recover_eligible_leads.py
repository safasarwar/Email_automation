"""Bounded recovery of EXISTING eligible leads (2026-10-20) - no discovery,
no paid call, no email. See leadgen.pipeline.recover_existing_eligible_leads():
  1. free re-verification of stale leads stranded by past dry runs;
  2. route + export verified leads that were never routed;
  3. the normal outreach cycle (one campaign per lead per cycle).

FREE by construction (same as scripts/run_reverify_stuck_leads.py): the paid
Apify BounceVerify leg is removed and de-authorized in memory; config files
are never modified. Holds BOTH the outreach and the sourcing run locks, so
it can never overlap a scheduled cycle. Dry run unless --live (a dry run
still makes the real FREE verification calls and saves their results).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.pipeline import recover_existing_eligible_leads  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_{name}", REPO_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--max-leads", type=int, default=50, help="cap per recovery step (default 50)")
    parser.add_argument("--live", action="store_true", help="really export to Google Sheets (default: dry run)")
    parser.add_argument("--no-outreach", action="store_true", help=(
        "skip step 3 (the outreach cycle) - scripts/run_daily_lead_supply.py runs exactly one outreach "
        "cycle itself after recovery and re-verification"))
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    reverify = _load("run_reverify_stuck_leads")
    cost_policy = reverify._free_only_policy(load_cost_policy(config_dir / "cost_policy.yaml"))
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"], cost_policy=cost_policy)
    except ConfigValidationError as exc:
        print(f"FATAL: configuration invalid - nothing processed: {exc.errors}")
        return 2

    cycle = _load("run_location_sourcing_cycle")
    outreach = _load("run_outreach_cycle")
    locks = [RunLock(outreach._LOCK_PATH), RunLock(cycle._LOCK_PATH)]
    held = []
    try:
        for lock in locks:
            lock.acquire()
            held.append(lock)
    except RunLockHeld as exc:
        print(f"NOTE: a scheduled cycle is running ({exc}) - try again later. Nothing processed.")
        for lock in held:
            lock.release()
        return 0
    try:
        conn = connect(REPO_ROOT / "data" / "leadgen.db")
        init_db(conn)
        name, provider, mapping = cycle._build_verification_provider(conn, cost_policy, pipeline_config.verification_mode)
        if hasattr(provider, "bounceverify_provider"):
            provider.bounceverify_provider = None  # free verifiers only
        started = datetime.now(timezone.utc).isoformat()
        print(f"=== Existing-lead recovery ({'LIVE' if args.live else 'DRY RUN'}; no discovery, free verifiers only) ===")
        report = recover_existing_eligible_leads(
            conn, campaigns=campaigns, pipeline_config=pipeline_config, cost_policy=cost_policy,
            verification_provider_name=name, verification_provider=provider, verification_status_mapping=mapping,
            content_store=cycle._EmptyContentStore(), sheet_writer=cycle.GoogleSheetsWriter(
                leadgen_config.google_sheets_credentials_file()),
            dry_run=not args.live, max_leads=args.max_leads, run_outreach=not args.no_outreach,
        )
        print(json.dumps(report, indent=1, default=str))
        exports = conn.execute(
            "SELECT campaign_id, COUNT(*), SUM(sheet_row_ref IS NOT NULL AND sheet_row_ref != '') FROM export_records "
            "WHERE status='exported' AND exported_at >= ? GROUP BY 1", (started,)).fetchall()
        print(f"exported this run (campaign, rows, Sheets-confirmed): {[tuple(r) for r in exports] or 'none'}")
        conn.close()
        return 0
    finally:
        for lock in held:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())
