# US Coverage/Sourcing Tracking Google Sheet (2026-09-02 client
# requirement) — a SEPARATE Sheet from the 8 campaign lead sheets
# (leadgen/export/sheet_schema.py / google_sheets.py), for a different
# purpose entirely: an operational VIEW of geographic sourcing coverage
# (leadgen.storage.models.LocationCoverage), never a destination for
# lead/contact data itself.
#
# SQLite's location_coverage table remains the source of truth (CLAUDE.md
# §17: "Google Sheets is an export destination only, do not treat it as
# the primary database" — this applies here exactly as it does to the 8
# campaign sheets). This module never reads the tracking sheet back.
#
# Same safety rules as the existing Sheets integration:
#   - reuses the SAME SheetWriter protocol (leadgen/export/google_sheets.py)
#     — no new provider-specific code; InMemorySheetWriter for tests,
#     GoogleSheetsWriter (leadgen/export/google_sheets_gspread.py) for real
#     use, unchanged.
#   - reuses the SAME retry/backoff (leadgen/common/retry.py) and the SAME
#     ConnectionError/TimeoutError (transient) vs SheetWriteError
#     (permanent) classification.
#   - refuses (raises SheetWriteError, never guesses a destination) when
#     tracking_google_sheet_id is unconfigured — same pattern
#     leadgen/export/final_validation.py's missing_google_sheet_id check
#     already uses for a campaign sheet.
#
# Append-only snapshot, not a live-updated view: leadgen/export/
# google_sheets.py's SheetWriter protocol only supports appending a row —
# every other Sheet export in this project (campaign_assignments/runs
# tables too) is already append-only for the same structural reason, so
# this follows that same convention rather than inventing an update-
# in-place mechanism. Each call appends one row per currently-tracked
# location, timestamped with when the snapshot was taken — the operator
# reads the sheet's latest rows per (country, state, city_or_area) as the
# current picture, exactly as they would read the latest campaign_
# assignments row for a (lead, campaign) pair as that pair's current state.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import RetryConfig
from leadgen.common.ids import now_iso
from leadgen.common.retry import call_with_retry, is_transient_network_error
from leadgen.export.google_sheets import SheetWriteError, SheetWriter
from leadgen.storage import repository
from leadgen.storage.models import LocationCoverage

TRACKING_SHEET_HEADERS = [
    "country",
    "state",
    "city_or_area",
    "coverage_status",
    "first_processed_at",
    "last_processed_at",
    "businesses_discovered",
    "canonical_leads_created",
    "duplicates",
    "suppressed",
    "unmatched",
    "exportable",
    "last_run_id",
    "notes",
    "synced_at",
]


def build_location_tracking_row(location: LocationCoverage, *, synced_at: str | None = None) -> dict:
    """One row per location. A state-level row (city_or_area is None) is
    written with an empty city_or_area — Sheets has no null concept, and
    an empty string reads unambiguously as "this row is the state
    itself", distinct from any real city/area name."""
    return {
        "country": location.country,
        "state": location.state,
        "city_or_area": location.city_or_area or "",
        "coverage_status": location.coverage_status,
        "first_processed_at": location.first_processed_at,
        "last_processed_at": location.last_processed_at,
        "businesses_discovered": location.businesses_discovered,
        "canonical_leads_created": location.canonical_leads_created,
        "duplicates": location.duplicates,
        "suppressed": location.suppressed,
        "unmatched": location.unmatched,
        "exportable": location.exportable,
        "last_run_id": location.last_run_id,
        "notes": location.notes,
        "synced_at": synced_at or now_iso(),
    }


def export_location_coverage_snapshot(
    conn: sqlite3.Connection,
    sheet_writer: SheetWriter,
    retry_config: RetryConfig,
    *,
    sheet_id: str,
    sheet_tab: str = "Coverage",
    country: str | None = None,
) -> int:
    """Appends one row per CURRENT location_coverage row (state-level and
    city-level) to the tracking sheet, in ONE batched write (SheetWriter.
    append_rows — 2026-09-16 fix). Returns the number of rows written.
    Raises SheetWriteError immediately, before writing anything, if
    sheet_id is empty — never invents/guesses a destination.

    2026-09-16 bug fix: this used to call append_row() once PER location in
    a Python loop — for a real ~55-location snapshot, ~165 real Sheets API
    calls (each append_row() call redoes open_by_key + header read from
    scratch), which reliably exceeded the real "Read requests per minute
    per user" quota (60/min) before finishing and left a PARTIAL batch of
    rows behind on every failure — a later retry then appended another
    overlapping partial batch on top, compounding into duplicate-looking
    data (confirmed real production incident: 6 partial batches, 148 rows,
    for what should have been ONE clean ~55-row snapshot). A single batched
    append_rows() call is 3 real API calls total regardless of row count,
    and either writes the whole batch or writes nothing — no partial state
    possible from one call."""
    if not sheet_id:
        raise SheetWriteError("tracking_google_sheet_id is not configured — nothing written")

    locations = repository.list_all_location_coverage(conn, country)
    synced_at = now_iso()
    rows = [build_location_tracking_row(location, synced_at=synced_at) for location in locations]

    if not rows:
        return 0

    call_with_retry(
        lambda: sheet_writer.append_rows(
            sheet_id=sheet_id, tab=sheet_tab, headers=TRACKING_SHEET_HEADERS, rows=rows
        ),
        retry_config=retry_config,
        is_retryable=is_transient_network_error,
    )

    return len(rows)
