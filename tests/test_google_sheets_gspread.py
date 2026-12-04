"""Real tests for leadgen/export/google_sheets_gspread.py's GoogleSheetsWriter
- the real Google Sheets adapter. Every gspread object here is a fake
implementing exactly the methods the adapter calls; no real network call
anywhere in this file (see the separate, deliberately-excluded live smoke
test for that)."""

from __future__ import annotations

import gspread
import pytest

from leadgen.export.google_sheets import SheetWriteError
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.export.sheet_schema import REQUIRED_HEADERS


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
        self.header = header  # None = no header row written yet
        self.data_rows: list[list] = []
        self.append_calls = 0
        self.append_rows_calls = 0
        self.raise_on_append = None
        self.raise_on_append_rows = None
        self.raise_on_row_values = None
        self.raise_on_col_values = None
        self.raise_on_update_cell = None
        self.update_cell_calls: list[tuple[int, int, object]] = []

    def row_values(self, row_number):
        if self.raise_on_row_values:
            raise self.raise_on_row_values
        if row_number == 1:
            return list(self.header) if self.header else []
        idx = row_number - 2
        return list(self.data_rows[idx]) if 0 <= idx < len(self.data_rows) else []

    def col_values(self, col_index):
        if self.raise_on_col_values:
            raise self.raise_on_col_values
        values = []
        if self.header:
            values.append(self.header[col_index - 1] if col_index - 1 < len(self.header) else "")
        for r in self.data_rows:
            values.append(r[col_index - 1] if col_index - 1 < len(r) else "")
        return values

    def append_row(self, values, value_input_option=None):
        self.append_calls += 1
        if self.raise_on_append:
            exc, self.raise_on_append = self.raise_on_append, None
            raise exc
        if self.header is None:
            self.header = list(values)
            row_number = 1
        else:
            self.data_rows.append(list(values))
            row_number = 1 + len(self.data_rows)
        return {"updates": {"updatedRange": f"Leads!A{row_number}"}}

    def update_cell(self, row, col, value):
        self.update_cell_calls.append((row, col, value))
        if self.raise_on_update_cell:
            raise self.raise_on_update_cell
        if row == 1:
            header = list(self.header) if self.header else []
            while len(header) < col:
                header.append("")
            header[col - 1] = value
            self.header = header
        else:
            idx = row - 2
            data_row = list(self.data_rows[idx])
            while len(data_row) < col:
                data_row.append("")
            data_row[col - 1] = value
            self.data_rows[idx] = data_row

    def append_rows(self, values, value_input_option=None):
        self.append_rows_calls += 1
        if self.raise_on_append_rows:
            exc, self.raise_on_append_rows = self.raise_on_append_rows, None
            raise exc
        for row in values:
            self.data_rows.append(list(row))
        return {"updates": {"updatedRange": f"Leads!A2:Z{1 + len(self.data_rows)}"}}


class _FakeSpreadsheet:
    def __init__(self, worksheets: dict, *, title: str = "Untitled"):
        self._worksheets = worksheets
        self.raise_on_worksheet = None
        self.raise_on_add_worksheet = None
        self.title = title
        self.add_worksheet_calls: list[dict] = []

    def worksheet(self, title):
        if self.raise_on_worksheet:
            raise self.raise_on_worksheet
        if title not in self._worksheets:
            raise gspread.exceptions.WorksheetNotFound(title)
        return self._worksheets[title]

    def add_worksheet(self, *, title, rows, cols):
        self.add_worksheet_calls.append({"title": title, "rows": rows, "cols": cols})
        if self.raise_on_add_worksheet:
            raise self.raise_on_add_worksheet
        new_sheet = _FakeWorksheet()
        self._worksheets[title] = new_sheet
        return new_sheet


class _FakeClient:
    def __init__(self, spreadsheets: dict):
        self._spreadsheets = spreadsheets
        self.raise_on_open = None
        self.open_calls = 0

    def open_by_key(self, key):
        self.open_calls += 1
        if self.raise_on_open:
            raise self.raise_on_open
        if key not in self._spreadsheets:
            raise gspread.exceptions.SpreadsheetNotFound(key)
        return self._spreadsheets[key]


def _row(**overrides):
    base = {h: f"value_{h}" for h in REQUIRED_HEADERS}
    base["export_id"] = "exp-1"
    base.update(overrides)
    return base


def _writer(client):
    return GoogleSheetsWriter(None, client_factory=lambda: client)


# --- happy path -----------------------------------------------------------


def test_append_row_with_matching_header_order():
    worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS) + ["export_id"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    ref = writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())

    assert worksheet.append_calls == 1
    assert worksheet.data_rows[0][0] == "value_lead_id"  # first header column
    assert ref.startswith("sheet-1:Leads:")


def test_append_row_aligns_by_header_name_when_real_sheet_order_differs():
    """The real sheet's header order need not match REQUIRED_HEADERS - only
    that every required header is present somewhere in it (CLAUDE.md
    §16: map by name, never position)."""
    shuffled = ["export_id", "email"] + [h for h in REQUIRED_HEADERS if h not in ("email", "export_id")] + ["custom_col"]
    worksheet = _FakeWorksheet(header=shuffled)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    row = _row(email="ada@example.com", custom_col="extra")
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=row)

    written = worksheet.data_rows[0]
    assert written[shuffled.index("email")] == "ada@example.com"
    assert written[shuffled.index("export_id")] == "exp-1"
    assert written[shuffled.index("custom_col")] == "extra"


def test_empty_sheet_gets_canonical_header_row_written_first():
    worksheet = _FakeWorksheet(header=None)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())

    assert worksheet.append_calls == 2  # header, then the data row
    assert worksheet.header == REQUIRED_HEADERS
    assert len(worksheet.data_rows) == 1


# --- header-based schema validation ----------------------------------------


def test_missing_required_header_in_real_sheet_raises_and_never_appends():
    header_missing_email = [h for h in REQUIRED_HEADERS if h != "email"]
    worksheet = _FakeWorksheet(header=header_missing_email)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    with pytest.raises(SheetWriteError, match="missing required header"):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())

    assert worksheet.append_calls == 0


def test_a_non_campaign_schema_validates_against_its_own_headers_not_required_headers():
    """2026-09-15 real bug found running leadgen/export/location_tracking_sheet.py
    against the real Coverage tracking sheet for the first time: this
    method used to check the caller's real sheet against the campaign-lead
    REQUIRED_HEADERS unconditionally, regardless of what schema the CALLER
    actually declared via the `headers` parameter - every prior real call
    happened to be a campaign export (headers == REQUIRED_HEADERS), so this
    never surfaced until a genuinely different schema (e.g. country/state/
    city_or_area/...) was used for the first time and failed outright with
    a nonsensical "missing lead_id, campaign_id, ..." error. A real sheet
    whose header row satisfies ITS OWN declared headers must succeed, even
    though none of those headers overlap with REQUIRED_HEADERS at all."""
    tracking_headers = ["country", "state", "city_or_area", "coverage_status", "synced_at"]
    worksheet = _FakeWorksheet(header=list(tracking_headers))
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet})})
    writer = _writer(client)

    ref = writer.append_row(
        sheet_id="sheet-1", tab="Coverage", headers=tracking_headers,
        row={"country": "United States", "state": "CA", "city_or_area": "Los Angeles",
             "coverage_status": "completed", "synced_at": "2026-09-15T00:00:00Z"},
    )

    assert worksheet.append_calls == 1
    assert ref == "sheet-1:Coverage:Leads!A2"


def test_a_non_campaign_schema_still_fails_clearly_when_its_own_header_is_missing():
    """Symmetric to the happy-path test above - validation is against the
    CALLER's declared headers, so a genuinely missing tracking-sheet header
    (not a REQUIRED_HEADERS one) must still raise, never silently pass."""
    tracking_headers = ["country", "state", "city_or_area", "coverage_status", "synced_at"]
    header_missing_synced_at = [h for h in tracking_headers if h != "synced_at"]
    worksheet = _FakeWorksheet(header=header_missing_synced_at)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet})})
    writer = _writer(client)

    with pytest.raises(SheetWriteError, match="missing required header"):
        writer.append_row(
            sheet_id="sheet-1", tab="Coverage", headers=tracking_headers,
            row={"country": "United States", "state": "CA", "city_or_area": "Los Angeles",
                 "coverage_status": "completed", "synced_at": "2026-09-15T00:00:00Z"},
        )

    assert worksheet.append_calls == 0


# --- append_rows (batch write, 2026-09-16) ----------------------------------


def test_append_rows_writes_every_row_in_one_underlying_call():
    """2026-09-16 real production bug fix: append_row() in a per-row loop
    (leadgen/export/location_tracking_sheet.py) reliably exceeded the real
    per-minute Sheets quota partway through a ~55-row snapshot and left
    partial, duplicate-prone batches behind (confirmed real incident: 6
    partial batches, 148 rows for what should have been ~55). append_rows()
    must write the whole batch via exactly ONE worksheet.append_rows()
    call, never a loop of individual append_row() calls."""
    tracking_headers = ["country", "state", "city_or_area", "synced_at"]
    worksheet = _FakeWorksheet(header=list(tracking_headers))
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet})})
    writer = _writer(client)

    rows = [
        {"country": "United States", "state": "CA", "city_or_area": "Los Angeles", "synced_at": "t1"},
        {"country": "United States", "state": "CA", "city_or_area": "San Diego", "synced_at": "t1"},
        {"country": "United States", "state": "TX", "city_or_area": "", "synced_at": "t1"},
    ]

    count = writer.append_rows(sheet_id="sheet-1", tab="Coverage", headers=tracking_headers, rows=rows)

    assert count == 3
    assert worksheet.append_rows_calls == 1
    assert worksheet.append_calls == 0
    assert worksheet.data_rows == [
        ["United States", "CA", "Los Angeles", "t1"],
        ["United States", "CA", "San Diego", "t1"],
        ["United States", "TX", "", "t1"],
    ]


def test_append_rows_with_empty_list_makes_no_write_call():
    worksheet = _FakeWorksheet(header=["country", "state"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet})})
    writer = _writer(client)

    count = writer.append_rows(sheet_id="sheet-1", tab="Coverage", headers=["country", "state"], rows=[])

    assert count == 0
    assert worksheet.append_rows_calls == 0


def test_append_rows_validates_headers_before_writing_same_as_append_row():
    tracking_headers = ["country", "state", "synced_at"]
    header_missing_synced_at = ["country", "state"]
    worksheet = _FakeWorksheet(header=header_missing_synced_at)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet})})
    writer = _writer(client)

    with pytest.raises(SheetWriteError, match="missing required header"):
        writer.append_rows(
            sheet_id="sheet-1", tab="Coverage", headers=tracking_headers,
            rows=[{"country": "US", "state": "CA", "synced_at": "t1"}],
        )

    assert worksheet.append_rows_calls == 0


def test_append_rows_writes_canonical_headers_first_on_an_empty_tab():
    tracking_headers = ["country", "state"]
    worksheet = _FakeWorksheet(header=None)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet})})
    writer = _writer(client)

    count = writer.append_rows(
        sheet_id="sheet-1", tab="Coverage", headers=tracking_headers,
        rows=[{"country": "US", "state": "CA"}],
    )

    assert count == 1
    assert worksheet.header == tracking_headers
    assert worksheet.data_rows == [["US", "CA"]]


def test_append_rows_api_error_is_classified_transient_or_permanent_same_as_append_row():
    worksheet = _FakeWorksheet(header=["country", "state"])
    worksheet.raise_on_append_rows = _api_error(429)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet})})
    writer = _writer(client)

    with pytest.raises(ConnectionError):
        writer.append_rows(
            sheet_id="sheet-1", tab="Coverage", headers=["country", "state"],
            rows=[{"country": "US", "state": "CA"}],
        )


# --- idempotency (defense-in-depth) ----------------------------------------


def test_existing_export_id_prevents_a_second_append():
    worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
    worksheet.data_rows.append([f"value_{h}" if h != "export_id" else "exp-1" for h in REQUIRED_HEADERS])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    ref = writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row(export_id="exp-1"))

    assert worksheet.append_calls == 0  # never appended again
    assert "row" in ref


def test_new_export_id_does_append():
    worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
    worksheet.data_rows.append([f"value_{h}" if h != "export_id" else "exp-OLD" for h in REQUIRED_HEADERS])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row(export_id="exp-NEW"))

    assert worksheet.append_calls == 1
    assert len(worksheet.data_rows) == 2


# --- not found ---------------------------------------------------------


def test_spreadsheet_not_found_raises_sheet_write_error():
    client = _FakeClient({})
    writer = _writer(client)
    with pytest.raises(SheetWriteError, match="spreadsheet not found"):
        writer.append_row(sheet_id="nonexistent", tab="Leads", headers=REQUIRED_HEADERS, row=_row())


def test_worksheet_tab_not_found_raises_sheet_write_error():
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({})})
    writer = _writer(client)
    with pytest.raises(SheetWriteError, match="not found"):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())


# --- error classification: transient vs permanent --------------------------


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_transient_api_errors_raised_as_connection_error(code):
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": _FakeWorksheet()})})
    client.raise_on_open = _api_error(code)
    writer = _writer(client)
    with pytest.raises(ConnectionError):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_permanent_api_errors_raised_as_sheet_write_error(code):
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": _FakeWorksheet()})})
    client.raise_on_open = _api_error(code)
    writer = _writer(client)
    with pytest.raises(SheetWriteError):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())


def test_api_error_during_append_itself_is_classified_too():
    worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
    worksheet.raise_on_append = _api_error(503)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)
    with pytest.raises(ConnectionError):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())


# --- auth / client lifecycle -------------------------------------------


def test_missing_credentials_path_and_no_factory_raises_clearly():
    writer = GoogleSheetsWriter(None)
    with pytest.raises(SheetWriteError, match="not configured"):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())


def test_client_is_created_once_and_reused_across_calls():
    worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    factory_calls = {"n": 0}

    def factory():
        factory_calls["n"] += 1
        return client

    writer = GoogleSheetsWriter(None, client_factory=factory)
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row(export_id="exp-1"))
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row(export_id="exp-2"))

    assert factory_calls["n"] == 1


# --- describe() : READ-ONLY validation (2026-09-08 tracking-sheet need) --


def test_describe_reads_title_tab_and_headers():
    worksheet = _FakeWorksheet(header=["country", "state", "city_or_area"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet}, title="My Tracking Sheet")})
    writer = _writer(client)

    result = writer.describe(sheet_id="sheet-1", tab="Coverage")

    assert result == {"title": "My Tracking Sheet", "tab_exists": True, "headers": ["country", "state", "city_or_area"]}


def test_describe_reports_a_missing_tab_without_raising():
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Sheet1": _FakeWorksheet()}, title="My Tracking Sheet")})
    writer = _writer(client)

    result = writer.describe(sheet_id="sheet-1", tab="Coverage")

    assert result == {"title": "My Tracking Sheet", "tab_exists": False, "headers": []}


def test_describe_reports_an_existing_but_headerless_tab():
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": _FakeWorksheet(header=None)}, title="T")})
    writer = _writer(client)

    result = writer.describe(sheet_id="sheet-1", tab="Coverage")

    assert result == {"title": "T", "tab_exists": True, "headers": []}


def test_describe_never_calls_append_row():
    """Structural guarantee: describe() is genuinely read-only."""
    worksheet = _FakeWorksheet(header=["a"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": worksheet}, title="T")})
    writer = _writer(client)

    writer.describe(sheet_id="sheet-1", tab="Coverage")

    assert worksheet.append_calls == 0


def test_describe_raises_clearly_when_spreadsheet_not_found():
    client = _FakeClient({})
    writer = _writer(client)
    with pytest.raises(SheetWriteError, match="not found"):
        writer.describe(sheet_id="does-not-exist", tab="Coverage")


def test_describe_classifies_transient_api_errors_as_connection_error():
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Coverage": _FakeWorksheet()}, title="T")})
    client.raise_on_open = _api_error(503)
    writer = _writer(client)
    with pytest.raises(ConnectionError):
        writer.describe(sheet_id="sheet-1", tab="Coverage")


# =========================================================================
# ensure_tab_with_headers (2026-09-09) — idempotent Coverage-tab init
# =========================================================================

_HEADERS = ["country", "state", "city_or_area"]


def test_creates_missing_tab_and_writes_headers_leaving_other_tabs_untouched():
    sheet1 = _FakeWorksheet(header=["A", "B"])  # pre-existing, unrelated, must stay untouched
    spreadsheet = _FakeSpreadsheet({"Sheet1": sheet1}, title="Location Coverage Tracking Update")
    client = _FakeClient({"sheet-1": spreadsheet})
    writer = _writer(client)

    result = writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Coverage", headers=_HEADERS)

    assert result == {"created_tab": True, "wrote_headers": True, "tab_exists": True}
    assert spreadsheet.add_worksheet_calls == [{"title": "Coverage", "rows": 1003, "cols": 3}]
    new_ws = spreadsheet._worksheets["Coverage"]
    assert new_ws.row_values(1) == _HEADERS
    # Sheet1 completely untouched.
    assert sheet1.header == ["A", "B"]
    assert sheet1.append_calls == 0


def test_second_call_is_idempotent_no_duplicate_tab_no_duplicate_header_row():
    sheet1 = _FakeWorksheet(header=["A", "B"])
    spreadsheet = _FakeSpreadsheet({"Sheet1": sheet1}, title="T")
    client = _FakeClient({"sheet-1": spreadsheet})
    writer = _writer(client)

    first = writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Coverage", headers=_HEADERS)
    second = writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Coverage", headers=_HEADERS)

    assert first == {"created_tab": True, "wrote_headers": True, "tab_exists": True}
    assert second == {"created_tab": False, "wrote_headers": False, "tab_exists": True}
    assert len(spreadsheet.add_worksheet_calls) == 1  # never created twice
    assert spreadsheet._worksheets["Coverage"].append_calls == 1  # header row written exactly once


def test_existing_empty_tab_gets_headers_written_without_recreating_it():
    coverage = _FakeWorksheet()  # tab already exists, no headers yet
    spreadsheet = _FakeSpreadsheet({"Coverage": coverage}, title="T")
    client = _FakeClient({"sheet-1": spreadsheet})
    writer = _writer(client)

    result = writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Coverage", headers=_HEADERS)

    assert result == {"created_tab": False, "wrote_headers": True, "tab_exists": True}
    assert spreadsheet.add_worksheet_calls == []
    assert coverage.row_values(1) == _HEADERS


def test_existing_matching_headers_are_a_safe_no_op():
    coverage = _FakeWorksheet(header=list(_HEADERS))
    spreadsheet = _FakeSpreadsheet({"Coverage": coverage}, title="T")
    client = _FakeClient({"sheet-1": spreadsheet})
    writer = _writer(client)

    result = writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Coverage", headers=_HEADERS)

    assert result == {"created_tab": False, "wrote_headers": False, "tab_exists": True}
    assert coverage.append_calls == 0


def test_existing_different_headers_are_never_overwritten():
    coverage = _FakeWorksheet(header=["totally", "different", "columns"])
    spreadsheet = _FakeSpreadsheet({"Coverage": coverage}, title="T")
    client = _FakeClient({"sheet-1": spreadsheet})
    writer = _writer(client)

    with pytest.raises(SheetWriteError, match="DIFFERENT header row"):
        writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Coverage", headers=_HEADERS)

    assert coverage.header == ["totally", "different", "columns"]  # never touched
    assert coverage.append_calls == 0


def test_ensure_tab_raises_clearly_when_spreadsheet_not_found():
    client = _FakeClient({})
    writer = _writer(client)
    with pytest.raises(SheetWriteError, match="not found"):
        writer.ensure_tab_with_headers(sheet_id="does-not-exist", tab="Coverage", headers=_HEADERS)


def test_ensure_tab_classifies_transient_add_worksheet_errors_as_connection_error():
    spreadsheet = _FakeSpreadsheet({}, title="T")
    spreadsheet.raise_on_add_worksheet = _api_error(503)
    client = _FakeClient({"sheet-1": spreadsheet})
    writer = _writer(client)
    with pytest.raises(ConnectionError):
        writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Coverage", headers=_HEADERS)


# --- 2026-09-21: auth/transport failures must never crash a run -------------
# Real production incident: a network drop during service-account token
# refresh raised google.auth.exceptions.TransportError (NOT an OSError), which
# escaped the exporter and aborted the whole scheduled outreach cycle.


class _ExplodingClient:
    def __init__(self, exc):
        self._exc = exc

    def open_by_key(self, key):
        raise self._exc


def _transport_error():
    import requests
    from google.auth import exceptions as gae

    return gae.TransportError(requests.exceptions.ConnectionError(("Connection aborted.", "RemoteDisconnected")))


@pytest.mark.parametrize("method,kwargs", [
    ("append_row", {"headers": ["a"], "row": {"a": 1}}),
    ("append_rows", {"headers": ["a"], "rows": [{"a": 1}]}),
    ("describe", {}),
    ("ensure_tab_with_headers", {"headers": ["a"]}),
])
def test_google_auth_transport_error_becomes_a_retryable_connection_error(method, kwargs):
    writer = _writer(_ExplodingClient(_transport_error()))
    with pytest.raises(ConnectionError):
        getattr(writer, method)(sheet_id="sheet-1", tab="Leads", **kwargs)


def test_requests_level_connection_error_becomes_a_retryable_connection_error():
    import requests

    writer = _writer(_ExplodingClient(requests.exceptions.ReadTimeout("slow")))
    with pytest.raises(ConnectionError):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=["a"], row={"a": 1})


def test_a_transport_failure_is_classified_transient_so_it_is_retried_not_fatal():
    from leadgen.campaigns.schema import RetryConfig
    from leadgen.common.retry import RetryExhausted, call_with_retry, is_transient_network_error

    writer = _writer(_ExplodingClient(_transport_error()))
    calls = {"n": 0}

    def op():
        calls["n"] += 1
        return writer.append_row(sheet_id="sheet-1", tab="Leads", headers=["a"], row={"a": 1})

    with pytest.raises(RetryExhausted):
        call_with_retry(op, retry_config=RetryConfig(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0),
                        is_retryable=is_transient_network_error)
    assert calls["n"] == 3


def test_a_non_retryable_credentials_refresh_failure_is_a_permanent_sheet_write_error():
    from google.auth import exceptions as gae

    writer = _writer(_ExplodingClient(gae.RefreshError("invalid_grant: bad JWT")))
    with pytest.raises(SheetWriteError, match="could not be refreshed"):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=["a"], row={"a": 1})


def test_a_retryable_credentials_refresh_failure_is_transient():
    from google.auth import exceptions as gae

    writer = _writer(_ExplodingClient(gae.RefreshError("token endpoint 503", retryable=True)))
    with pytest.raises(ConnectionError):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=["a"], row={"a": 1})


# --- 2026-09-21: worksheet/header cache (cuts Sheets read calls per row) ------
# Real production cause of the recurring HTTP 429s: every append re-opened the
# spreadsheet and re-read the header row (3 reads per exported row against
# Google's 60 reads/min/user limit).


def _leads_setup():
    worksheet = _FakeWorksheet(header=list(REQUIRED_HEADERS))
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    return worksheet, client, _writer(client)


def test_many_appends_to_one_tab_open_the_spreadsheet_only_once():
    worksheet, client, writer = _leads_setup()
    for i in range(5):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row(export_id=f"exp-{i}"))
    assert client.open_calls == 1
    assert worksheet.append_calls == 5


def test_batch_and_single_appends_share_the_same_cached_worksheet():
    worksheet, client, writer = _leads_setup()
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())
    writer.append_rows(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, rows=[_row(export_id="exp-2")])
    assert client.open_calls == 1


def test_the_cache_is_dropped_after_a_failure_so_the_next_call_re_resolves():
    worksheet, client, writer = _leads_setup()
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())
    worksheet.raise_on_append = _api_error(429)
    with pytest.raises(ConnectionError):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row(export_id="exp-2"))
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row(export_id="exp-3"))
    assert client.open_calls == 2  # once at first, once again after the failure


def test_a_header_the_cached_row_lacks_forces_a_fresh_validation_not_a_silent_write():
    worksheet, client, writer = _leads_setup()
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())
    with pytest.raises(SheetWriteError, match="missing required header"):
        writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS + ["brand_new_col"], row=_row())
    assert worksheet.append_calls == 1


def test_different_tabs_are_cached_independently():
    a, b = _FakeWorksheet(header=list(REQUIRED_HEADERS)), _FakeWorksheet(header=list(REQUIRED_HEADERS))
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"A": a, "B": b})})
    writer = _writer(client)
    writer.append_row(sheet_id="sheet-1", tab="A", headers=REQUIRED_HEADERS, row=_row())
    writer.append_row(sheet_id="sheet-1", tab="B", headers=REQUIRED_HEADERS, row=_row(export_id="exp-2"))
    assert (a.append_calls, b.append_calls) == (1, 1)
    assert client.open_calls == 2


def test_ensure_tab_with_headers_drops_any_cached_entry_for_that_tab():
    worksheet, client, writer = _leads_setup()
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())
    assert ("sheet-1", "Leads") in writer._worksheet_cache
    writer.ensure_tab_with_headers(sheet_id="sheet-1", tab="Leads", headers=list(REQUIRED_HEADERS))
    assert ("sheet-1", "Leads") not in writer._worksheet_cache


# =========================================================================
# append_header_column (2026-10-10) — local-evidence pilot prep: append
# ONE new column name to an existing, already-populated header row.
# =========================================================================


def test_appends_new_header_as_a_single_trailing_cell_write():
    worksheet = _FakeWorksheet(header=["lead_id", "campaign_id", "email"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    result = writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")

    assert result == {
        "already_present": False,
        "new_column_index": 4,
        "headers_before": ["lead_id", "campaign_id", "email"],
        "headers_after": ["lead_id", "campaign_id", "email", "email_evidence_level"],
    }
    assert worksheet.update_cell_calls == [(1, 4, "email_evidence_level")]
    # existing headers themselves were never rewritten, only the new cell
    assert worksheet.header == ["lead_id", "campaign_id", "email", "email_evidence_level"]


def test_does_not_touch_existing_data_rows():
    worksheet = _FakeWorksheet(header=["lead_id", "email"])
    worksheet.data_rows.append(["lead-1", "a@example.com"])
    worksheet.data_rows.append(["lead-2", "b@example.com"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")

    assert worksheet.data_rows == [["lead-1", "a@example.com"], ["lead-2", "b@example.com"]]
    assert worksheet.append_calls == 0
    assert worksheet.append_rows_calls == 0


def test_already_present_header_is_a_safe_no_op():
    worksheet = _FakeWorksheet(header=["lead_id", "email", "email_evidence_level"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    result = writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")

    assert result == {
        "already_present": True,
        "new_column_index": 3,
        "headers_before": ["lead_id", "email", "email_evidence_level"],
        "headers_after": ["lead_id", "email", "email_evidence_level"],
    }
    assert worksheet.update_cell_calls == []  # no write at all


def test_calling_twice_only_writes_once():
    worksheet = _FakeWorksheet(header=["lead_id", "email"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")
    second = writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")

    assert second["already_present"] is True
    assert len(worksheet.update_cell_calls) == 1


def test_missing_header_row_refuses_rather_than_guess():
    worksheet = _FakeWorksheet(header=None)  # tab exists but has no header row yet
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    with pytest.raises(SheetWriteError, match="no header row yet"):
        writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")

    assert worksheet.update_cell_calls == []


def test_missing_tab_raises_clearly():
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({})})
    writer = _writer(client)

    with pytest.raises(SheetWriteError, match="not found"):
        writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")


def test_missing_spreadsheet_raises_clearly():
    client = _FakeClient({})
    writer = _writer(client)

    with pytest.raises(SheetWriteError, match="spreadsheet not found"):
        writer.append_header_column(sheet_id="does-not-exist", tab="Leads", header="email_evidence_level")


def test_read_back_mismatch_after_write_raises_rather_than_trusting_the_write_blind():
    worksheet = _FakeWorksheet(header=["lead_id", "email"])
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    # Simulate a concurrent external edit landing between the write and the
    # read-back: row_values(1) no longer matches what we just wrote.
    real_update_cell = worksheet.update_cell

    def flaky_update_cell(row, col, value):
        real_update_cell(row, col, value)
        worksheet.header = ["lead_id", "email", "something_else"]

    worksheet.update_cell = flaky_update_cell

    with pytest.raises(SheetWriteError, match="header verification failed"):
        writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")


def test_transient_api_error_on_update_cell_is_retried_not_fatal():
    worksheet = _FakeWorksheet(header=["lead_id", "email"])
    worksheet.raise_on_update_cell = _api_error(503)
    client = _FakeClient({"sheet-1": _FakeSpreadsheet({"Leads": worksheet})})
    writer = _writer(client)

    with pytest.raises(ConnectionError):
        writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")


def test_drops_worksheet_cache_for_that_tab():
    worksheet, client, writer = _leads_setup()
    writer.append_row(sheet_id="sheet-1", tab="Leads", headers=REQUIRED_HEADERS, row=_row())
    assert ("sheet-1", "Leads") in writer._worksheet_cache
    writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")
    assert ("sheet-1", "Leads") not in writer._worksheet_cache


def test_other_tabs_in_the_same_spreadsheet_are_never_touched():
    leads = _FakeWorksheet(header=["lead_id", "email"])
    other = _FakeWorksheet(header=["country", "state"])
    spreadsheet = _FakeSpreadsheet({"Leads": leads, "Coverage": other})
    client = _FakeClient({"sheet-1": spreadsheet})
    writer = _writer(client)

    writer.append_header_column(sheet_id="sheet-1", tab="Leads", header="email_evidence_level")

    assert other.header == ["country", "state"]
    assert other.update_cell_calls == []
