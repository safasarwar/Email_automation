"""ONE-TIME READ-ONLY validation of the real US Coverage/Sourcing Tracking
Google Sheet (authorized 2026-09-08).

Makes ONLY read-only Google Sheets API calls (open spreadsheet, read title,
check tab existence, read header row) via the new
GoogleSheetsWriter.describe() method — never append_row, never writes
anything, never creates the tab. No Hunter/Abstract/Apollo call, no
campaign Sheet call, of any kind.

This is NOT a reusable entrypoint. It calls GOOGLE_SHEETS_CREDENTIALS_FILE
(already-approved, already-real credentials) against the real tracking
Sheet ID now in config/location_coverage.yaml.

Run: python scripts/run_real_tracking_sheet_validation_20260908.py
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
from leadgen.export.google_sheets import SheetWriteError
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.export.location_tracking_sheet import TRACKING_SHEET_HEADERS


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real tracking Sheet read-only validation ===")
    config_dir = REPO_ROOT / "config"
    location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")

    print(f"tracking_google_sheet_id: {location_config.tracking_google_sheet_id!r}")
    print(f"tracking_sheet_tab:       {location_config.tracking_sheet_tab!r}")
    if not location_config.tracking_google_sheet_id:
        print("FATAL: tracking_google_sheet_id is empty — nothing to validate.")
        return 2

    credentials_path = leadgen_config.google_sheets_credentials_file()
    print(f"GOOGLE_SHEETS_CREDENTIALS_FILE: {credentials_path}")
    writer = GoogleSheetsWriter(credentials_path)

    print()
    print("=== Making the ONE read-only call: describe(sheet_id, tab) ===")
    try:
        result = writer.describe(sheet_id=location_config.tracking_google_sheet_id, tab=location_config.tracking_sheet_tab)
    except SheetWriteError as exc:
        print(f"FATAL: {exc}")
        return 2

    print(f"  spreadsheet title: {result['title']!r}")
    print(f"  tab '{location_config.tracking_sheet_tab}' exists: {result['tab_exists']}")
    print(f"  headers (row 1):   {result['headers']}")

    print()
    print("=== Header validation against leadgen/export/location_tracking_sheet.py's schema ===")
    if result["tab_exists"] and result["headers"]:
        missing = [h for h in TRACKING_SHEET_HEADERS if h not in result["headers"]]
        extra = [h for h in result["headers"] if h not in TRACKING_SHEET_HEADERS]
        print(f"  expected headers: {TRACKING_SHEET_HEADERS}")
        print(f"  missing: {missing or 'none'}")
        print(f"  extra (harmless, ignored by header-based mapping): {extra or 'none'}")
    elif result["tab_exists"] and not result["headers"]:
        print("  tab exists but has NO header row yet — the exporter would write the canonical")
        print("  header row itself on its first real (not made this task) append.")
    else:
        print(f"  tab '{location_config.tracking_sheet_tab}' does not exist yet — the exporter would need it")
        print("  created first (gspread's append_row does not auto-create a missing worksheet).")

    print()
    print("=== Confirming the 8 campaign Sheets remain unaffected (config only, no calls) ===")
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    tracking_id = location_config.tracking_google_sheet_id
    collisions = [c.campaign_id for c in campaigns if c.google_sheet_id == tracking_id]
    print(f"  campaigns whose google_sheet_id collides with the tracking sheet ID: {collisions or 'none'}")

    print()
    print("=== IMPORTANT: this script made NO write call of any kind (no append_row) ===")
    print("=== IMPORTANT: no campaign Sheet, Hunter, or Abstract call was made ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
