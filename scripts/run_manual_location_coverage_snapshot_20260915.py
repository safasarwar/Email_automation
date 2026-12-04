"""ONE-TIME MANUAL snapshot sync — 2026-09-15, user request: "update the
location coverage sheet".

leadgen/export/location_tracking_sheet.py's export_location_coverage_snapshot()
already exists and is fully tested, but is NOT wired into either scheduled
task (08:00 sourcing cycle / outreach cycle) — it has only ever been run
via one-off scripts (run_real_tracking_sheet_validation_20260908.py,
run_real_tracking_sheet_init_20260909.py, which only initialized the
`Coverage` tab's header row, no data rows yet). This script performs the
first REAL data-row sync: it appends one row per CURRENT SQLite
location_coverage row (SQLite remains the source of truth — this is an
append-only operational VIEW, CLAUDE.md §17) to the real `Coverage` tab.

Safety, matching every other real Sheets write in this project:
  - refuses (before writing anything) if tracking_google_sheet_id is
    unconfigured, or if it collides with any of the 8 campaign Sheet IDs
  - uses the SAME GoogleSheetsWriter + retry/backoff as every other export
  - read-only describe() before and after, to confirm the result
  - does NOT touch any of the 8 campaign Sheets, does NOT touch SQLite

This is a snapshot, not a live-updated view (leadgen/export/
location_tracking_sheet.py's own documented design) — each row is
timestamped `synced_at`; re-running this script later appends a NEW set of
rows (the current state at that time), it does not edit/replace the
previous snapshot's rows.

Run: python scripts/run_manual_location_coverage_snapshot_20260915.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_location_coverage_config, load_pipeline_config  # noqa: E402
from leadgen.export.google_sheets import SheetWriteError  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.export.location_tracking_sheet import TRACKING_SHEET_HEADERS, export_location_coverage_snapshot  # noqa: E402
from leadgen.storage.db import connect  # noqa: E402


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Manual location coverage sheet update ===")
    config_dir = REPO_ROOT / "config"
    location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")

    sheet_id = location_config.tracking_google_sheet_id
    tab = location_config.tracking_sheet_tab
    if not sheet_id:
        print("FATAL: tracking_google_sheet_id is not configured — nothing to update.")
        return 2

    campaign_sheet_ids = {c.google_sheet_id for c in campaigns if c.google_sheet_id}
    if sheet_id in campaign_sheet_ids:
        print("FATAL: the configured tracking_google_sheet_id collides with a campaign Sheet ID — refusing to touch it.")
        return 2

    print(f"Target spreadsheet ID: {sheet_id}")
    print(f"Target tab:            {tab!r}")

    credentials_path = leadgen_config.google_sheets_credentials_file()
    writer = GoogleSheetsWriter(credentials_path)

    print("\n=== describe() BEFORE the write ===")
    before = writer.describe(sheet_id=sheet_id, tab=tab)
    print(f"  title:      {before['title']!r}")
    print(f"  tab_exists: {before['tab_exists']}")
    print(f"  headers:    {before['headers']}")
    if before["tab_exists"] and before["headers"] and before["headers"] != TRACKING_SHEET_HEADERS:
        print("FATAL: existing header row does not match TRACKING_SHEET_HEADERS — refusing to append (would misalign columns).")
        return 2

    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    try:
        print(f"\n=== Appending one row per current location_coverage row ===")
        rows_written = export_location_coverage_snapshot(
            conn, writer, pipeline_config.retry, sheet_id=sheet_id, sheet_tab=tab,
        )
        print(f"  rows written: {rows_written}")
    except SheetWriteError as exc:
        print(f"FATAL: {exc}")
        return 2
    finally:
        conn.close()

    print("\n=== describe() AFTER the write, to confirm ===")
    after = writer.describe(sheet_id=sheet_id, tab=tab)
    print(f"  title:      {after['title']!r}")
    print(f"  tab_exists: {after['tab_exists']}")
    print(f"  headers:    {after['headers']}")

    print("\n=== IMPORTANT: no campaign Sheet, SQLite table, or other data was touched ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
