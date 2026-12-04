"""Integration tests combining the REAL leadgen/export/google_sheets_gspread.py
GoogleSheetsWriter with the REAL leadgen/export/google_sheets.py export_lead()
- closing the gap between "the adapter is unit-tested in isolation"
(tests/test_google_sheets_gspread.py) and "export_lead() is tested against
InMemorySheetWriter/synthetic flaky writers" (tests/test_export.py). Every
gspread object here is a fake implementing exactly the methods the real
adapter calls; no real network call anywhere in this file.
"""

from __future__ import annotations

import gspread
import pytest

from leadgen.campaigns.schema import Campaign, ICPRules, RetryConfig, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import export_lead
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.export.sheet_schema import REQUIRED_HEADERS
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


class _FakeResponse:
    def __init__(self, code, message="error"):
        self._code = code
        self._message = message

    def json(self):
        return {"error": {"code": self._code, "message": self._message, "status": "ERROR"}}

    @property
    def text(self):
        return self._message


def _api_error(code):
    return gspread.exceptions.APIError(_FakeResponse(code))


class _FakeWorksheet:
    def __init__(self, header=None):
        self.header = header
        self.data_rows: list[list] = []
        self.append_calls = 0
        self.raise_on_append_once = None

    def row_values(self, row_number):
        if row_number == 1:
            return list(self.header) if self.header else []
        idx = row_number - 2
        return list(self.data_rows[idx]) if 0 <= idx < len(self.data_rows) else []

    def col_values(self, col_index):
        values = []
        if self.header:
            values.append(self.header[col_index - 1] if col_index - 1 < len(self.header) else "")
        for r in self.data_rows:
            values.append(r[col_index - 1] if col_index - 1 < len(r) else "")
        return values

    def append_row(self, values, value_input_option=None):
        self.append_calls += 1
        if self.raise_on_append_once:
            exc, self.raise_on_append_once = self.raise_on_append_once, None
            raise exc
        if self.header is None:
            self.header = list(values)
            row_number = 1
        else:
            self.data_rows.append(list(values))
            row_number = 1 + len(self.data_rows)
        return {"updates": {"updatedRange": f"Leads!A{row_number}"}}


class _FakeSpreadsheet:
    def __init__(self, worksheets: dict):
        self._worksheets = worksheets

    def worksheet(self, title):
        if title not in self._worksheets:
            raise gspread.exceptions.WorksheetNotFound(title)
        return self._worksheets[title]


class _FakeClient:
    def __init__(self, spreadsheets: dict):
        self._spreadsheets = spreadsheets
        self.open_calls = 0

    def open_by_key(self, key):
        self.open_calls += 1
        if key not in self._spreadsheets:
            raise gspread.exceptions.SpreadsheetNotFound(key)
        return self._spreadsheets[key]


def _campaign(campaign_id="camp-01", *, google_sheet_id="sheet-1") -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=f"Campaign {campaign_id}", domain="example.com",
        google_sheet_id=google_sheet_id, sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@example.com"], icp_rules=ICPRules(), minimum_score=60, exclusions=[],
        template_ids=TemplateIds(),
    )


def _verified_lead(**overrides) -> Lead:
    defaults = dict(
        lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
        email="a@example.com", verified_email="a@example.com", email_verification_status="verified",
    )
    defaults.update(overrides)
    return Lead(**defaults)


def _assignment(**overrides) -> CampaignAssignment:
    defaults = dict(lead_id="l1", campaign_id="camp-01", assignment_status="assigned",
                     score_breakdown={"score": 100}, created_at=now_iso())
    defaults.update(overrides)
    return CampaignAssignment(**defaults)


def _retry_config(max_attempts=3) -> RetryConfig:
    return RetryConfig(max_attempts=max_attempts, base_delay_seconds=0, max_delay_seconds=0)


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _seed(conn, lead, campaign, assignment):
    repository.sync_campaigns(conn, [campaign])
    repository.insert_lead(conn, lead)
    assignment.id = repository.insert_campaign_assignment(conn, assignment)
    return assignment


def test_real_writer_transient_error_retries_then_succeeds_no_duplicate(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
        worksheet.raise_on_append_once = _api_error(503)  # one transient failure, then succeeds
        client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
        writer = GoogleSheetsWriter(None, client_factory=lambda: client)

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert result.assignment_status == "exported"
        assert worksheet.append_calls == 2  # one failed attempt + one real success
        assert len(worksheet.data_rows) == 1  # never duplicated
        record = repository.get_export_record_by_key(conn, "camp-01:l1")
        assert record.status == "exported"
        assert record.attempt_count == 1  # export_lead()'s own attempt counter - one export_lead() call
    finally:
        conn.close()


def test_real_writer_permanent_error_fails_immediately_not_retried(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
        worksheet.raise_on_append_once = _api_error(403)  # permanent - must not be retried
        client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
        writer = GoogleSheetsWriter(None, client_factory=lambda: client)

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config(max_attempts=5))

        assert result.assignment_status == "export_failed"
        assert worksheet.append_calls == 1  # never retried
        assert worksheet.data_rows == []
        record = repository.get_export_record_by_key(conn, "camp-01:l1")
        assert record.status == "export_failed"
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.error_type == "sheet_write_failed"]
        assert matching and matching[0].retryable is False
    finally:
        conn.close()


def test_real_writer_repeated_export_lead_call_never_reaches_the_writer_again(tmp_path):
    """Primary idempotency mechanism: export_records already says
    "exported" -> export_lead() returns immediately without calling the
    writer at all (not even a lookup)."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
        client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
        writer = GoogleSheetsWriter(None, client_factory=lambda: client)

        export_lead(conn, lead, campaign, assignment, writer, _retry_config())
        export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert worksheet.append_calls == 1  # second export_lead() call never touched the writer
        assert len(worksheet.data_rows) == 1
    finally:
        conn.close()


def test_real_writer_export_id_column_catches_a_write_our_own_records_missed(tmp_path):
    """Defense-in-depth (CLAUDE.md §5): simulates OUR process believing a
    write failed (export_records still says "export_pending"/"export_failed")
    even though Google's side had already committed the row - e.g. a
    network timeout after a successful append. A retry must not create a
    second row; leadgen/export/google_sheets_gspread.py's own export_id
    column scan is what catches this, independently of export_lead()'s
    export_records check."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
        client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
        writer = GoogleSheetsWriter(None, client_factory=lambda: client)

        # First export_lead() call succeeds for real (row lands in the
        # fake sheet with a real export_id) but we simulate our own
        # bookkeeping never learning about it - the export_records row is
        # forced back to "export_failed" afterwards, as if the response
        # never reached us.
        export_lead(conn, lead, campaign, assignment, writer, _retry_config())
        assert worksheet.append_calls == 1
        record = repository.get_export_record_by_key(conn, "camp-01:l1")
        record.status = "export_failed"
        repository.update_export_record(conn, record)

        # Retry: export_lead() does NOT know it already succeeded (its own
        # record says export_failed, which is retryable) - but the real
        # writer's export_id scan finds the row already there.
        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert result.assignment_status == "exported"
        assert worksheet.append_calls == 1  # still just the ONE real append - never duplicated
        assert len(worksheet.data_rows) == 1
    finally:
        conn.close()


def test_real_writer_missing_sheet_id_never_constructs_or_calls_the_writer(tmp_path):
    """Stronger than 'no rows recorded': the writer is never even
    authenticated/called at all when a campaign has no configured Sheet -
    validate_for_export() blocks before leadgen/export/google_sheets.py
    ever reaches the writer."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign(google_sheet_id="")
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        def _must_not_be_called():
            raise AssertionError("writer must never be constructed for a campaign with no google_sheet_id")

        writer = GoogleSheetsWriter(None, client_factory=_must_not_be_called)

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert result.assignment_status == "export_blocked"
    finally:
        conn.close()


def test_real_writer_export_record_fields_fully_populated_after_success(tmp_path):
    """CLAUDE.md §17: enough must be stored in SQLite to reconstruct what
    happened - every export_records field, not just status."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
        client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
        writer = GoogleSheetsWriter(None, client_factory=lambda: client)

        export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        record = repository.get_export_record_by_key(conn, "camp-01:l1")
        assert record.lead_id == "l1"
        assert record.campaign_id == "camp-01"
        assert record.export_key == "camp-01:l1"
        assert record.status == "exported"
        assert record.attempt_count == 1
        assert record.exported_at is not None
        assert record.sheet_row_ref is not None
        assert record.sheet_row_ref.startswith("sheet-1:Leads:")
        assert record.last_error is None
    finally:
        conn.close()
