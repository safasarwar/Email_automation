"""Production entrypoint for the AUTOMATIC outreach-reuse cycle
(leadgen.pipeline.run_outreach_cycle()) — the batch-level mechanism that
picks up EVERY lead's currently RETAINED valid campaign match and exports
the next one, reusing already-persisted lead/company/contact/verification
data. It never re-sources, re-enriches, or re-verifies anything, and it
never needs a lead_id — it discovers every eligible lead itself.

This script answers ONLY "process whatever is eligible for outreach RIGHT
NOW". It decides nothing about *when* that should happen — scheduling
(how often to run this) lives entirely OUTSIDE this script, in Windows
Task Scheduler (see Docs/ops/outreach_cycle_scheduling.md for the full
setup). A scheduled-task trigger is configuration, not business logic, and
can be changed there without touching this file — nothing here hardcodes
an interval or cooldown.

CRITICAL DISTINCTION (do not blur this — see leadgen/pipeline.py's
run_outreach_cycle() docstring for the same point): this script and the
pipeline only ever know "this run wrote lead X's row to campaign Y's
Google Sheet" (assignment_status="exported"). Neither this script nor the
pipeline integrates with ReachInbox and neither receives any signal about
whether ReachInbox actually finished SENDING that sequence. A completed
cycle is not delivery confirmation — do not read it as one.

Uses the same real, checked-in config (config/campaigns.yaml,
config/pipeline.yaml), the same production SQLite database
(data/leadgen.db), and the same real GoogleSheetsWriter adapter as
scripts/run_pipeline.py — this is deliberately the reuse half of that same
production wiring, not a separate system. Startup validation (CLAUDE.md
§20) runs first and refuses to process anything if configuration is
incomplete/inconsistent, exactly like scripts/run_pipeline.py.

No sourcing/enrichment/verification provider is ever constructed or
called by this script — leadgen.pipeline.run_outreach_cycle()'s own
signature has no such parameter, so a paid provider cannot be silently
invoked from this path even by accident (CLAUDE.md §12B).

Run: python scripts/run_outreach_cycle.py [--dry-run | --live]

Exit codes: 0 = completed cleanly (including a cycle with nothing
eligible — that is a normal, successful outcome, not an error); 1 = the
cycle ran but at least one export permanently failed (export_failed > 0 —
investigate via processing_errors, do not just rerun blindly); 2 =
refused to start at all (bad configuration, missing credentials, or
another fatal setup problem) — nothing was processed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import leadgen.campaigns.target_tracking as target_tracking
from leadgen import config as leadgen_config
from leadgen.campaigns.loader import load_campaigns, load_pipeline_config
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation
from leadgen.common import keep_awake
from leadgen.common.ids import now_iso
from leadgen.common.run_lock import RunLock, RunLockHeld
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.observability.run_log import finalize_interrupted_runs
from leadgen.pipeline import run_outreach_cycle
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

# 2026-09-20 "finish production automation wiring" task, item 22: only one
# outreach-reuse run at a time. Its OWN lock, separate from the sourcing
# cycle's (CLAUDE.md: the two cycles must never be mixed/block each other).
_LOCK_PATH = REPO_ROOT / "data" / "locks" / "outreach_cycle.lock"


class _EmptyContentStore:
    """No real campaign_prep template/sequence content exists yet
    (leadgen/campaign_prep/templates.py: an unconfigured template_id
    resolves to None, never fabricated text) — identical stand-in to the
    one scripts/run_pipeline.py already uses."""

    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _resolve_credentials_path(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    path = Path(raw_path)
    return path if path.is_absolute() else (REPO_ROOT / path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="select/prepare but never write to Google Sheets")
    mode.add_argument("--live", action="store_true", help="force a real run (writes to Google Sheets) regardless of the config default")
    parser.add_argument(
        "--db", metavar="PATH", default=None,
        help="override the SQLite database path (default: data/leadgen.db). "
             "Intended for manual/staging verification against a scratch "
             "copy — never point this at anything but a throwaway file "
             "when also using --live, since a real Sheets write is real "
             "regardless of which database drove it.",
    )
    parser.add_argument(
        "--exclude-leads-exported-since", metavar="ISO_TIMESTAMP", default=None,
        help="2026-10-23 (used by scripts/run_daily_lead_supply.py): skip every lead that already had ANY "
             "campaign export confirmed at/after this timestamp - i.e. earlier in the same daily run - so "
             "no lead is exported to two campaigns in one day.",
    )
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== Outreach cycle starting: {now_iso()} ===")

    # --- configuration: fail safely and clearly, before touching anything else ---
    config_dir = REPO_ROOT / "config"
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    except Exception as exc:  # ConfigLoadError or any unexpected parse failure
        print(f"FATAL: could not load configuration: {exc}")
        print("Nothing was processed.")
        return 2

    required_env_vars = ["GOOGLE_SHEETS_CREDENTIALS_FILE"]

    print("=== Startup validation (CLAUDE.md §20) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, required_env_vars)
        print("valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s) — refusing to run:")
        for error in exc.errors:
            print(f"  - {error}")
        print("Nothing was processed.")
        return 2

    lock = RunLock(_LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: another outreach cycle run is already in progress ({exc}) — skipping this trigger cleanly.")
        print("Nothing was processed. The next scheduled trigger will try again.")
        return 0

    # 2026-09-10 "prevent power/sleep from silently destroying production
    # runs" fix (leadgen.common.keep_awake — see its own module docstring
    # for the real 2026-09-09 incident this addresses). Requests only —
    # never blocks/fails the run if unavailable.
    keep_awake.prevent_system_sleep()
    try:
        return _main_locked(args, campaigns, pipeline_config)
    finally:
        keep_awake.allow_system_sleep()
        lock.release()


def _main_locked(args, campaigns, pipeline_config) -> int:
    credentials_path = _resolve_credentials_path(leadgen_config.google_sheets_credentials_file())
    if credentials_path is None:
        print("FATAL: GOOGLE_SHEETS_CREDENTIALS_FILE is not set in .env")
        print("Nothing was processed.")
        return 2
    if not credentials_path.exists():
        print(f"FATAL: Google Sheets credentials file not found: {credentials_path}")
        print("Nothing was processed.")
        return 2

    # --- database: connect + ensure schema exists (safe no-op if it already does) ---
    db_path = Path(args.db) if args.db else (REPO_ROOT / "data" / "leadgen.db")
    print(f"Database: {db_path}")
    try:
        conn = connect(db_path)
        init_db(conn)
        repository.sync_campaigns(conn, campaigns)
    except Exception as exc:
        print(f"FATAL: could not open/prepare the database at {db_path}: {exc}")
        print("Nothing was processed.")
        return 2

    # 2026-09-21 "interrupted production run" recovery (see
    # leadgen/observability/run_log.py's finalize_interrupted_runs() module
    # comment): safe here specifically because the run lock (above) is
    # already held - any `runs` row still status="running" at this point
    # can only belong to a PAST process, never the current one.
    interrupted = finalize_interrupted_runs(conn)
    if interrupted:
        print(f"Finalized {len(interrupted)} previously-interrupted run(s) as status='interrupted': {interrupted}")

    dry_run = True if args.dry_run else (False if args.live else pipeline_config.dry_run_default)
    print(f"Mode: {'DRY RUN — no Google Sheets writes will occur' if dry_run else 'LIVE'}")

    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    sheet_writer = GoogleSheetsWriter(str(credentials_path))

    # 2026-09-22 "campaign fulfillment must be deficit-driven" fix: print
    # every active campaign's real, current daily deficit BEFORE this cycle
    # runs, so it is always auditable which campaigns this run was actually
    # trying to help - not inferred after the fact from which Sheets
    # happened to change.
    print()
    print("=== Campaign daily deficits before this cycle ===")
    deficits_before = target_tracking.compute_all_campaign_target_statuses(conn, campaigns, pipeline_config)
    for campaign_id in sorted(deficits_before):
        status = deficits_before[campaign_id]
        print(f"  {campaign_id}: target={status.target.daily_target} exported_today={status.daily_exported} "
              f"remaining={status.daily_remaining}")

    try:
        exclude_lead_ids = None
        if args.exclude_leads_exported_since:
            exclude_lead_ids = {
                row[0] for row in conn.execute(
                    "SELECT DISTINCT lead_id FROM export_records WHERE status = 'exported' AND exported_at >= ?",
                    (args.exclude_leads_exported_since,),
                )
            }
            print(f"Excluding {len(exclude_lead_ids)} lead(s) already exported since "
                  f"{args.exclude_leads_exported_since} (one campaign per lead per daily run)")
        result = run_outreach_cycle(
            conn, campaigns_by_id, _EmptyContentStore(), sheet_writer, pipeline_config.retry,
            pipeline_version=pipeline_config.pipeline_version, dry_run=dry_run,
            pipeline_config=pipeline_config, exclude_lead_ids=exclude_lead_ids,
        )
    except Exception as exc:
        # No stage inside run_outreach_cycle()/run_outreach_cycle_for_lead()
        # is expected to raise (every per-lead failure is caught and
        # recorded as export_blocked/export_failed) — a genuine exception
        # here means something outside that contract (e.g. the DB
        # connection itself failing mid-run). Fail loudly rather than
        # report a false "completed" summary.
        print(f"FATAL: outreach cycle crashed unexpectedly: {exc}")
        conn.close()
        return 2

    print()
    print("=== Outreach cycle summary ===")
    print(f"run_id:            {result.run_id}")
    print(f"leads_considered:  {result.leads_considered}")
    print(f"selected:          {result.selected}")
    print(f"exported:          {result.exported}")
    print(f"export_blocked:    {result.export_blocked}")
    print(f"export_failed:     {result.export_failed}")
    print(f"no_eligible_match: {result.no_eligible_match}")
    print(f"stranded exports retried: {result.stranded_retried} "
          f"(exported now: {result.stranded_exported}, still failing: {result.stranded_still_failed})")
    print()
    print("NOTE: 'exported' means this run wrote that lead's row to that")
    print("campaign's Google Sheet. It is NOT confirmation that ReachInbox")
    print("has sent, or finished sending, that sequence — this pipeline has")
    print("no integration with ReachInbox and receives no completion status")
    print("from it. See this file's module docstring.")

    print()
    print("=== Campaign daily deficits after this cycle (demonstrates every campaign was evaluated) ===")
    deficits_after = target_tracking.compute_all_campaign_target_statuses(conn, campaigns, pipeline_config)
    for campaign_id in sorted(deficits_after):
        status = deficits_after[campaign_id]
        note = "target met" if status.daily_remaining <= 0 else f"shortfall={status.daily_remaining}"
        print(f"  {campaign_id}: target={status.target.daily_target} exported_today={status.daily_exported} ({note})")
        if status.daily_remaining > 0 and status.shortfall_reasons:
            print(f"    reasons: {status.shortfall_reasons}")

    conn.close()

    if result.export_failed + result.stranded_still_failed > 0:
        print()
        print(f"WARNING: {result.export_failed + result.stranded_still_failed} export(s) failed this cycle.")
        print("Check processing_errors (stage='export') before the next scheduled run.")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
