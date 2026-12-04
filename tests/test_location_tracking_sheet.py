"""Real tests for leadgen/export/location_tracking_sheet.py — the
SEPARATE US Coverage/Sourcing Tracking Google Sheet (2026-09-02), never
the 8 campaign sheets. InMemorySheetWriter only; no real Google API call
anywhere in this file. SQLite remains the source of truth throughout —
this module is never read back by the pipeline.
"""

from __future__ import annotations

from leadgen.campaigns.schema import RetryConfig
from leadgen.export.google_sheets import InMemorySheetWriter, SheetWriteError
from leadgen.export.location_tracking_sheet import (
    TRACKING_SHEET_HEADERS,
    build_location_tracking_row,
    export_location_coverage_snapshot,
)
from leadgen.storage.models import LocationCoverage


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0)


def _state_row(**overrides) -> LocationCoverage:
    defaults = dict(
        id=1, country="United States", state="TX", city_or_area=None, coverage_status="in_progress",
        sequence_index=0, created_at="t", updated_at="t",
    )
    defaults.update(overrides)
    return LocationCoverage(**defaults)


def _city_row(**overrides) -> LocationCoverage:
    defaults = dict(
        id=2, country="United States", state="TX", city_or_area="Austin", coverage_status="completed",
        sequence_index=0, created_at="t", updated_at="t", businesses_discovered=5,
        canonical_leads_created=4, duplicates=1, suppressed=0, unmatched=1, exportable=3,
        last_run_id="run-1",
    )
    defaults.update(overrides)
    return LocationCoverage(**defaults)


def test_build_location_tracking_row_state_level_uses_empty_city():
    row = build_location_tracking_row(_state_row(), synced_at="2026-09-02T00:00:00Z")
    assert row["city_or_area"] == ""
    assert row["state"] == "TX"
    assert row["synced_at"] == "2026-09-02T00:00:00Z"


def test_build_location_tracking_row_city_level_carries_full_stats():
    row = build_location_tracking_row(_city_row(), synced_at="2026-09-02T00:00:00Z")
    assert row["city_or_area"] == "Austin"
    assert row["businesses_discovered"] == 5
    assert row["canonical_leads_created"] == 4
    assert row["duplicates"] == 1
    assert row["exportable"] == 3
    assert row["last_run_id"] == "run-1"


def test_row_has_every_header_present():
    row = build_location_tracking_row(_city_row())
    assert set(TRACKING_SHEET_HEADERS) == set(row.keys())


def test_export_snapshot_refuses_when_sheet_id_not_configured(tmp_path):
    from leadgen.storage.db import connect, init_db

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        import pytest
        with pytest.raises(SheetWriteError, match="not configured"):
            export_location_coverage_snapshot(conn, InMemorySheetWriter(), _retry_config(), sheet_id="")
    finally:
        conn.close()


def test_export_snapshot_writes_one_row_per_tracked_location(tmp_path):
    from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig
    from leadgen.sourcing.location_coverage import select_next_sourcing_location
    from leadgen.storage.db import connect, init_db

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        config = LocationCoverageConfig(
            country="United States", starting_state="TX",
            states=[StateCoverageConfig(state="TX", cities=["Austin", "Dallas"])],
        )
        select_next_sourcing_location(conn, config)  # seeds + activates TX, selects Austin

        writer = InMemorySheetWriter()
        count = export_location_coverage_snapshot(
            conn, writer, _retry_config(), sheet_id="TRACKING_SHEET_ID", sheet_tab="Coverage",
        )

        # 1 state-level row (TX) + 2 city-level rows (Austin, Dallas) = 3.
        assert count == 3
        rows = writer.rows[("TRACKING_SHEET_ID", "Coverage")]
        assert len(rows) == 3
        cities_written = {r["city_or_area"] for r in rows}
        assert cities_written == {"", "Austin", "Dallas"}
        states_written = {r["state"] for r in rows}
        assert states_written == {"TX"}
    finally:
        conn.close()


def test_export_snapshot_via_real_writer_fails_safely_when_the_configured_tab_does_not_exist(tmp_path):
    """This task's §12 real-world finding: the client's real tracking
    spreadsheet does not yet have a "Coverage" tab (only a blank default
    "Sheet1"). Proves, end-to-end through THIS module (not just the
    generic GoogleSheetsWriter test file), that the real writer refuses
    cleanly (SheetWriteError) rather than silently creating a tab,
    silently falling back to a different tab/sheet, or writing anywhere
    at all - the same "fail safely, never guess a destination" contract
    every campaign sheet export already has."""
    import gspread

    from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
    from leadgen.storage.db import connect, init_db

    class _FakeSpreadsheetNoCoverageTab:
        title = "Location Coverage Tracking Update"

        def worksheet(self, title):
            raise gspread.exceptions.WorksheetNotFound(title)  # only "Sheet1" really exists

    class _FakeClient:
        def open_by_key(self, key):
            assert key == "1ECNpi5T3P__eXkFA3zs1Bg6uFzSprCekuEkYEunQyIg"
            return _FakeSpreadsheetNoCoverageTab()

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig
        from leadgen.sourcing.location_coverage import select_next_sourcing_location

        config = LocationCoverageConfig(
            country="United States", starting_state="CA",
            states=[StateCoverageConfig(state="CA", cities=["Los Angeles"])],
        )
        select_next_sourcing_location(conn, config)

        writer = GoogleSheetsWriter(None, client_factory=lambda: _FakeClient())
        import pytest
        with pytest.raises(SheetWriteError, match="Coverage"):
            export_location_coverage_snapshot(
                conn, writer, _retry_config(),
                sheet_id="1ECNpi5T3P__eXkFA3zs1Bg6uFzSprCekuEkYEunQyIg", sheet_tab="Coverage",
            )
    finally:
        conn.close()


def test_export_snapshot_writes_in_one_batched_call_not_one_call_per_location(tmp_path):
    """2026-09-16 real production bug fix: a per-row append_row() loop
    (~3 real API calls per row) reliably exceeded the real Sheets
    "Read requests per minute per user" quota partway through a ~55-row
    snapshot, leaving a partial batch behind - a later retry then appended
    ANOTHER overlapping partial batch on top (confirmed real incident: 6
    partial batches, 148 rows, for what should have been one ~55-row
    snapshot). append_row() must never be called by this function again;
    exactly one append_rows() call must carry the whole batch."""
    from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig
    from leadgen.sourcing.location_coverage import select_next_sourcing_location
    from leadgen.storage.db import connect, init_db

    class _CountingWriter:
        def __init__(self):
            self.append_row_calls = 0
            self.append_rows_calls = 0
            self.last_rows = None

        def append_row(self, **kwargs):
            self.append_row_calls += 1
            return "should-not-be-called"

        def append_rows(self, *, sheet_id, tab, headers, rows):
            self.append_rows_calls += 1
            self.last_rows = rows
            return len(rows)

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        config = LocationCoverageConfig(
            country="United States", starting_state="TX",
            states=[StateCoverageConfig(state="TX", cities=["Austin", "Dallas"])],
        )
        select_next_sourcing_location(conn, config)

        writer = _CountingWriter()
        count = export_location_coverage_snapshot(
            conn, writer, _retry_config(), sheet_id="TRACKING_SHEET_ID", sheet_tab="Coverage",
        )

        assert writer.append_row_calls == 0
        assert writer.append_rows_calls == 1
        assert count == 3
        assert len(writer.last_rows) == 3
    finally:
        conn.close()


def test_export_snapshot_with_no_locations_writes_nothing_and_makes_no_call(tmp_path):
    """An empty location_coverage table must not even attempt a call - a
    real Sheets append_rows([]) is either a no-op or an API error
    depending on the library, so this short-circuits before ever reaching
    the writer."""
    from leadgen.storage.db import connect, init_db

    class _RaisesIfCalled:
        def append_rows(self, **kwargs):
            raise AssertionError("must not be called when there are zero locations")

        def append_row(self, **kwargs):
            raise AssertionError("must not be called when there are zero locations")

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        count = export_location_coverage_snapshot(
            conn, _RaisesIfCalled(), _retry_config(), sheet_id="TRACKING_SHEET_ID", sheet_tab="Coverage",
        )
        assert count == 0
    finally:
        conn.close()


def test_export_snapshot_never_touches_the_real_google_api():
    """Structural proof: this module has no actual import of gspread or
    leadgen.export.google_sheets_gspread (the only module in the project
    permitted to import gspread/google-auth) — checked against real
    import statements, not comment text, since the module's own
    docstring legitimately mentions both by name."""
    import inspect

    import leadgen.export.location_tracking_sheet as module

    import_lines = [
        line.strip() for line in inspect.getsource(module).splitlines()
        if line.strip().startswith(("import ", "from "))
    ]
    assert not any("gspread" in line for line in import_lines)
    assert not any("google_sheets_gspread" in line for line in import_lines)
