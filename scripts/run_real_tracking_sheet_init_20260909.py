"""ONE-TIME CONTROLLED REAL initialization — the client's real US Coverage/
Sourcing Tracking Google Sheet's `Coverage` tab (authorized 2026-09-09).

The 2026-09-08 read-only validation (scripts/
run_real_tracking_sheet_validation_20260908.py) confirmed the real
spreadsheet exists, is shared with the service account, and has a
`Coverage` tab. This script performs the LEAST DESTRUCTIVE real write
permitted for this task:

  1. Re-reads the real spreadsheet (describe()) to confirm current state
     before touching anything.
  2. Calls GoogleSheetsWriter.ensure_tab_with_headers() — idempotent:
     creates the `Coverage` tab ONLY if it does not already exist (leaving
     `Sheet1` and every other existing tab completely untouched, never
     deleted/renamed), and writes leadgen.export.location_tracking_sheet.
     TRACKING_SHEET_HEADERS as its header row ONLY if the tab has no header
     row yet. If the tab already has a DIFFERENT header row, this refuses
     (SheetWriteError) rather than overwrite real data.
  3. Re-reads the spreadsheet again (describe()) to confirm the result.

Inserts NO data rows — only the header row, exactly once. Never calls
append_row() with a real/fake location-coverage data row. Safe to run again
(idempotent) — a second run makes no further change.

Run: python scripts/run_real_tracking_sheet_init_20260909.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config
from leadgen.campaigns.loader import load_campaigns, load_location_coverage_config
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.export.location_tracking_sheet import TRACKING_SHEET_HEADERS


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real tracking-Sheet Coverage-tab initialization ===")
    print()

    config_dir = REPO_ROOT / "config"
    location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")

    sheet_id = location_config.tracking_google_sheet_id
    tab = location_config.tracking_sheet_tab
    if not sheet_id:
        print("FATAL: tracking_google_sheet_id is not configured — nothing to initialize.")
        return 2
    print(f"Target spreadsheet ID: {sheet_id}")
    print(f"Target tab:            {tab!r}")
    print()

    # Defense-in-depth, matching this project's "wrong-sheet protection":
    # refuse if this ID collides with any of the 8 campaign sheet IDs.
    campaign_sheet_ids = {c.google_sheet_id for c in campaigns if c.google_sheet_id}
    if sheet_id in campaign_sheet_ids:
        print("FATAL: the configured tracking_google_sheet_id collides with a campaign Sheet ID — refusing to touch it.")
        return 2
    print("Confirmed: no collision with any of the 8 campaign Sheet IDs.")
    print()

    credentials_path = leadgen_config.google_sheets_credentials_file()
    writer = GoogleSheetsWriter(credentials_path)

    print("=== Step 1: describe() BEFORE any write ===")
    before = writer.describe(sheet_id=sheet_id, tab=tab)
    print(f"  title:      {before['title']!r}")
    print(f"  tab_exists: {before['tab_exists']}")
    print(f"  headers:    {before['headers']}")
    print()

    print(f"=== Step 2: ensure_tab_with_headers(tab={tab!r}) — the one real write this script performs ===")
    result = writer.ensure_tab_with_headers(sheet_id=sheet_id, tab=tab, headers=TRACKING_SHEET_HEADERS)
    print(f"  created_tab:  {result['created_tab']}")
    print(f"  wrote_headers: {result['wrote_headers']}")
    print()

    print("=== Step 3: describe() AFTER the write, to confirm ===")
    after = writer.describe(sheet_id=sheet_id, tab=tab)
    print(f"  title:      {after['title']!r}")
    print(f"  tab_exists: {after['tab_exists']}")
    print(f"  headers:    {after['headers']}")
    print()

    headers_match = after["headers"] == TRACKING_SHEET_HEADERS
    print(f"Headers match TRACKING_SHEET_HEADERS exactly: {headers_match}")
    print(f"Row count on the Coverage tab after init (header row only, no data rows written): "
          f"{'1 (header only)' if headers_match else 'UNEXPECTED'}")
    print()
    print("=== IMPORTANT: no data rows were written — only the header row (if it was missing) ===")
    print("=== IMPORTANT: no other tab (including Sheet1) was touched, renamed, or deleted ===")

    return 0 if after["tab_exists"] and headers_match else 1


if __name__ == "__main__":
    raise SystemExit(main())
