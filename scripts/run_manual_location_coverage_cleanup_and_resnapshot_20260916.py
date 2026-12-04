"""ONE-TIME MANUAL cleanup — 2026-09-16. The real Coverage tracking sheet
accumulated 148 duplicate/partial rows across 6 overlapping sync batches
(confirmed via a real read: scripts/run_manual_location_coverage_snapshot_20260915.py
was invoked 6 times while a real Sheets rate limit kept interrupting it
mid-write; the OLD per-row export_location_coverage_snapshot() left
whatever rows it had already appended in place on every failure instead of
writing atomically). Now fixed (leadgen/export/location_tracking_sheet.py
+ leadgen/export/google_sheets_gspread.py's new batched append_rows() —
ONE real API call for the whole snapshot instead of ~3 calls per row).

This script:
  1. describe() — confirm current state (title/tab/headers) before touching
     anything.
  2. Clears every DATA row (row 2 onward) via ONE batch_clear() call — the
     header row (row 1) and every other tab are left untouched.
  3. Writes ONE clean snapshot via the now-fixed export_location_coverage_snapshot().
  4. describe() again + a raw row count, to confirm the result.

Run: python scripts/run_manual_location_coverage_cleanup_and_resnapshot_20260916.py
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

    print("=== Location coverage sheet cleanup + clean re-snapshot ===")
    config_dir = REPO_ROOT / "config"
    location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")

    sheet_id = location_config.tracking_google_sheet_id
    tab = location_config.tracking_sheet_tab
    if not sheet_id:
        print("FATAL: tracking_google_sheet_id is not configured.")
        return 2
    campaign_sheet_ids = {c.google_sheet_id for c in campaigns if c.google_sheet_id}
    if sheet_id in campaign_sheet_ids:
        print("FATAL: tracking_google_sheet_id collides with a campaign Sheet ID — refusing.")
        return 2

    credentials_path = leadgen_config.google_sheets_credentials_file()
    writer = GoogleSheetsWriter(credentials_path)

    print("\n=== describe() BEFORE cleanup ===")
    before = writer.describe(sheet_id=sheet_id, tab=tab)
    print(f"  title: {before['title']!r}  tab_exists: {before['tab_exists']}  headers: {before['headers']}")
    if not before["tab_exists"]:
        print("FATAL: tab does not exist.")
        return 2
    if before["headers"] != TRACKING_SHEET_HEADERS:
        print(f"FATAL: header row does not match expected TRACKING_SHEET_HEADERS — refusing to touch data.\n"
              f"  expected: {TRACKING_SHEET_HEADERS}\n  actual:   {before['headers']}")
        return 2

    client = writer._get_client()
    spreadsheet = client.open_by_key(sheet_id)
    worksheet = spreadsheet.worksheet(tab)
    existing_row_count = len(worksheet.get_all_values())
    print(f"  current total rows (incl header): {existing_row_count}")

    if existing_row_count > 1:
        print(f"\n=== Clearing {existing_row_count - 1} duplicate/partial data row(s) (header row kept) ===")
        worksheet.batch_clear([f"A2:O{existing_row_count}"])
        print("  cleared.")
    else:
        print("\nNo data rows to clear.")

    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    try:
        print("\n=== Writing ONE clean snapshot (batched append_rows) ===")
        rows_written = export_location_coverage_snapshot(
            conn, writer, pipeline_config.retry, sheet_id=sheet_id, sheet_tab=tab,
        )
        print(f"  rows written: {rows_written}")
    except SheetWriteError as exc:
        print(f"FATAL: {exc}")
        return 2
    finally:
        conn.close()

    print("\n=== Confirming final state ===")
    final_values = worksheet.get_all_values()
    print(f"  total rows (incl header): {len(final_values)}")
    print(f"  data rows: {len(final_values) - 1}")

    print("\n=== IMPORTANT: no campaign Sheet, SQLite table, or other tab was touched ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
