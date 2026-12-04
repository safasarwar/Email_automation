# Real Google Sheets adapter (CLAUDE.md §8: provider-specific code
# isolated behind its own adapter — leadgen/export/google_sheets.py stays
# fully provider-agnostic and imports nothing from gspread/google-auth;
# this is the only module in the project that does).
#
# Auth: a service-account JSON key FILE PATH (GOOGLE_SHEETS_CREDENTIALS_FILE
# in .env, read via leadgen/config.py) — never the key's contents in code,
# config, or logs (CLAUDE.md §22). The service account must already be
# shared as Editor on each target spreadsheet; that sharing step is a human
# action in the Google Sheets/Cloud console, not something this adapter can
# grant itself.
#
# Header-based mapping (CLAUDE.md §16): reads the REAL destination tab's
# current header row (row 1) and writes values aligned to THAT order —
# never assumes it matches leadgen/export/sheet_schema.py's internal
# REQUIRED_HEADERS order, only that every required header is PRESENT
# somewhere in it. A completely empty tab (no header row yet) gets our
# canonical header row written once, first. A required header genuinely
# missing from an already-headered real sheet fails clearly
# (SheetWriteError) rather than writing a value into the wrong column.
#
# Idempotency, defense-in-depth (CLAUDE.md §5): leadgen/export/google_sheets.py's
# export_records-based check is the PRIMARY idempotency mechanism (skips
# calling this adapter at all on a normal retry). This adapter adds a
# second layer for the one gap that check can't cover — a network timeout
# on OUR side after Google already committed the row: before appending, it
# scans the tab's export_id column for this row's export_id; if already
# present, it returns that row's reference without appending again.
#
# Error classification: this is the ONLY place gspread/Google exceptions
# are seen. A transient-shaped failure (HTTP 429, 5xx, or an actual
# network/timeout error from the underlying `requests` call) is raised as
# ConnectionError/TimeoutError, which leadgen/export/google_sheets.py's
# caller retries with bounded backoff (leadgen/common/retry.py). Anything
# else — bad/expired credentials, permission denied, a spreadsheet/tab
# that doesn't exist, a missing required header — is raised as
# leadgen.export.google_sheets.SheetWriteError, which is never retried
# and fails that export cleanly (never silently, never crashing the run).

from __future__ import annotations

import functools
from typing import Callable

import gspread
import requests
from google.auth import exceptions as google_auth_exceptions
from google.oauth2.service_account import Credentials

from leadgen.export.google_sheets import SheetWriteError

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# HTTP-status-shaped codes gspread's APIError.code carries straight from
# Google's own JSON error body (CLAUDE.md §8: 429/5xx are the documented
# transient cases every provider integration must retry).
_TRANSIENT_CODES = {429, 500, 502, 503, 504}


def _classify_auth_and_transport_errors(method):
    """2026-09-21 real production fix: on a network drop at 08:16 the
    scheduled outreach cycle crashed outright with `FATAL: outreach cycle
    crashed unexpectedly: ('Connection aborted.', RemoteDisconnected(...))`
    and exported nothing all day. google-auth wraps a transport failure
    during service-account TOKEN REFRESH in
    `google.auth.exceptions.TransportError`, which - unlike
    requests.exceptions.RequestException - is NOT an OSError, so it slipped
    past every `except (RetryExhausted, OSError, SheetWriteError)` in the
    exporter and aborted the whole run (CLAUDE.md §7/§8: a connection error
    must be retried/recorded, never crash the run). This decorator is the
    ONE place those are classified for every public method: a transport
    failure -> ConnectionError (transient, retried with bounded backoff by
    leadgen/common/retry.py); a credentials refresh failure -> transient
    only if google-auth itself marks it retryable, else SheetWriteError
    (permanent, recorded, never retried, never a crash)."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except google_auth_exceptions.RefreshError as exc:
            self._worksheet_cache.clear()
            if getattr(exc, "retryable", False):
                raise ConnectionError(f"{type(exc).__name__}: {exc}") from exc
            raise SheetWriteError(f"Google credentials could not be refreshed: {exc}") from exc
        except (google_auth_exceptions.TransportError, requests.exceptions.RequestException) as exc:
            self._worksheet_cache.clear()
            raise ConnectionError(f"{type(exc).__name__}: {exc}") from exc
        except Exception:
            # Any other failure may mean the cached worksheet/header view is
            # stale (see _resolve_worksheet) - re-resolve fresh next call.
            self._worksheet_cache.clear()
            raise

    return wrapper


class GoogleSheetsWriter:
    """Real leadgen/export/google_sheets.py SheetWriter implementation,
    backed by gspread. `client_factory`, if given, is called instead of
    real service-account auth — the test seam every fake/mocked test in
    this project uses instead of a real network call."""

    def __init__(self, credentials_path: str | None, *, client_factory: Callable[[], object] | None = None):
        self.credentials_path = credentials_path
        self._client_factory = client_factory
        self._client = None
        # (sheet_id, tab) -> (worksheet, existing_headers), filled by
        # _resolve_worksheet. 2026-09-21: every append used to re-open the
        # spreadsheet and re-read the header row (2 real read requests per
        # row + the export_id scan = 3), so a normal ~60-row cycle blew past
        # Google's real 60 reads/minute/user limit and dozens of verified
        # leads ended up export_failed on HTTP 429. Within one run the tab and
        # its header row do not change, so they are resolved once per tab.
        # Cleared on any failure and by ensure_tab_with_headers.
        self._worksheet_cache: dict[tuple[str, str], tuple[object, list[str]]] = {}

    def _get_client(self):
        if self._client is not None:
            return self._client
        if self._client_factory is not None:
            self._client = self._client_factory()
            return self._client
        if not self.credentials_path:
            raise SheetWriteError("GOOGLE_SHEETS_CREDENTIALS_FILE is not configured")
        try:
            credentials = Credentials.from_service_account_file(self.credentials_path, scopes=_SCOPES)
            self._client = gspread.authorize(credentials)
        except FileNotFoundError as exc:
            raise SheetWriteError(f"service-account credentials file not found: {self.credentials_path}") from exc
        except (ValueError, KeyError) as exc:
            # Malformed/incomplete JSON key file - a permanent configuration
            # problem, not a transient one.
            raise SheetWriteError(f"invalid service-account credentials file: {exc}") from exc
        return self._client

    @_classify_auth_and_transport_errors
    def describe(self, *, sheet_id: str, tab: str) -> dict:
        """READ-ONLY (2026-09-08 tracking-sheet validation need): opens the
        spreadsheet and reads its title, whether `tab` exists, and — if it
        does — its current header row. Makes no write call of any kind
        (never append_row, never creates the tab) — used to validate real
        Sheet access/shape (title, tab presence, headers) before any real
        export is ever attempted against it. Returns
        {"title": str, "tab_exists": bool, "headers": list[str]}."""
        client = self._get_client()

        try:
            spreadsheet = client.open_by_key(sheet_id)
        except gspread.exceptions.SpreadsheetNotFound as exc:
            raise SheetWriteError(f"spreadsheet not found or not shared with the service account: {sheet_id}") from exc
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        title = spreadsheet.title

        try:
            worksheet = spreadsheet.worksheet(tab)
        except gspread.exceptions.WorksheetNotFound:
            return {"title": title, "tab_exists": False, "headers": []}
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        try:
            headers = worksheet.row_values(1)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        return {"title": title, "tab_exists": True, "headers": headers}

    @_classify_auth_and_transport_errors
    def ensure_tab_with_headers(self, *, sheet_id: str, tab: str, headers: list[str]) -> dict:
        """Idempotent tab initialization (2026-09-09 tracking-Sheet
        `Coverage`-tab requirement). Creates `tab` ONLY if it doesn't
        already exist — every other tab in the spreadsheet (Sheet1
        included) is never touched, never renamed, never deleted. If the
        tab exists but has no header row yet, writes `headers` as its
        first row, exactly once. If the tab already has a DIFFERENT header
        row, refuses (SheetWriteError) rather than overwrite real data — an
        already-matching header row is a safe no-op (repeat calls are
        idempotent). Returns
        {"created_tab": bool, "wrote_headers": bool, "tab_exists": True}."""
        client = self._get_client()
        self._worksheet_cache.pop((sheet_id, tab), None)  # this call may change the header row

        try:
            spreadsheet = client.open_by_key(sheet_id)
        except gspread.exceptions.SpreadsheetNotFound as exc:
            raise SheetWriteError(f"spreadsheet not found or not shared with the service account: {sheet_id}") from exc
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        created_tab = False
        try:
            worksheet = spreadsheet.worksheet(tab)
        except gspread.exceptions.WorksheetNotFound:
            try:
                worksheet = spreadsheet.add_worksheet(title=tab, rows=max(len(headers), 1) + 1000, cols=max(len(headers), 1))
            except gspread.exceptions.APIError as exc:
                raise _classify(exc) from exc
            created_tab = True
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        try:
            existing_headers = worksheet.row_values(1)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        wrote_headers = False
        if not existing_headers:
            try:
                worksheet.append_row(headers, value_input_option=gspread.utils.ValueInputOption.raw)
            except gspread.exceptions.APIError as exc:
                raise _classify(exc) from exc
            wrote_headers = True
        elif existing_headers != headers:
            raise SheetWriteError(
                f"tab '{tab}' (spreadsheet {sheet_id}) already has a DIFFERENT header row than "
                f"expected - refusing to overwrite real data. existing={existing_headers!r} "
                f"expected={headers!r}"
            )

        return {"created_tab": created_tab, "wrote_headers": wrote_headers, "tab_exists": True}

    @_classify_auth_and_transport_errors
    def append_header_column(self, *, sheet_id: str, tab: str, header: str) -> dict:
        """2026-10-10 local-evidence pilot prep: appends exactly ONE new
        column name to the END of an existing, already-populated header
        row — never reorders, renames, or clears an existing header, and
        never touches row 2+ (real lead data). Writes a single cell
        (row 1, the next free column) via update_cell, nothing else.
        Idempotent: if `header` is already present anywhere in the header
        row, this is a safe no-op. Refuses (SheetWriteError) rather than
        guess when the tab doesn't exist or has no header row yet
        (CLAUDE.md §16) — initializing a brand-new header row is
        ensure_tab_with_headers()'s job, not this one's. Reads the header
        row back after writing and raises if anything other than the one
        new trailing cell changed, rather than trusting the write blind.
        Returns {"already_present": bool, "new_column_index": int,
        "headers_before": list[str], "headers_after": list[str]}."""
        client = self._get_client()
        self._worksheet_cache.pop((sheet_id, tab), None)  # this call may change the header row

        try:
            spreadsheet = client.open_by_key(sheet_id)
        except gspread.exceptions.SpreadsheetNotFound as exc:
            raise SheetWriteError(f"spreadsheet not found or not shared with the service account: {sheet_id}") from exc
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        try:
            worksheet = spreadsheet.worksheet(tab)
        except gspread.exceptions.WorksheetNotFound as exc:
            raise SheetWriteError(f"worksheet/tab '{tab}' not found in spreadsheet {sheet_id}") from exc
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        try:
            existing_headers = worksheet.row_values(1)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        if not existing_headers:
            raise SheetWriteError(
                f"tab '{tab}' (spreadsheet {sheet_id}) has no header row yet — use "
                "ensure_tab_with_headers() to initialize it, not append_header_column()"
            )

        if header in existing_headers:
            return {
                "already_present": True,
                "new_column_index": existing_headers.index(header) + 1,
                "headers_before": existing_headers,
                "headers_after": existing_headers,
            }

        new_col_index = len(existing_headers) + 1
        try:
            worksheet.update_cell(1, new_col_index, header)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        try:
            headers_after = worksheet.row_values(1)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        expected = existing_headers + [header]
        if headers_after != expected:
            raise SheetWriteError(
                f"header verification failed after update for tab '{tab}' (spreadsheet {sheet_id}): "
                f"expected {expected!r}, read back {headers_after!r} — existing data was not touched by "
                "this call (a single-cell write), but the real header row no longer matches what was "
                "intended and must be checked manually"
            )

        return {
            "already_present": False,
            "new_column_index": new_col_index,
            "headers_before": existing_headers,
            "headers_after": headers_after,
        }

    def _resolve_worksheet(self, client, *, sheet_id: str, tab: str, headers: list[str]):
        """Shared by append_row/append_rows: opens the spreadsheet+tab,
        writes the header row if the tab is empty, and validates an
        already-headered tab has every header THIS caller declared
        (2026-09-15 bug fix — see append_row's own historical note below).
        Returns (worksheet, existing_headers). Cached per (sheet_id, tab)
        for the life of this writer once a resolve has fully succeeded and
        validated `headers` (a later call declaring a header the cached row
        lacks re-resolves instead of trusting the cache)."""
        cached = self._worksheet_cache.get((sheet_id, tab))
        if cached is not None and all(h in cached[1] for h in headers):
            return cached
        try:
            spreadsheet = client.open_by_key(sheet_id)
        except gspread.exceptions.SpreadsheetNotFound as exc:
            raise SheetWriteError(f"spreadsheet not found or not shared with the service account: {sheet_id}") from exc
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        try:
            worksheet = spreadsheet.worksheet(tab)
        except gspread.exceptions.WorksheetNotFound as exc:
            raise SheetWriteError(f"worksheet/tab '{tab}' not found in spreadsheet {sheet_id}") from exc
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        try:
            existing_headers = worksheet.row_values(1)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        if not existing_headers:
            try:
                worksheet.append_row(headers, value_input_option=gspread.utils.ValueInputOption.raw)
            except gspread.exceptions.APIError as exc:
                raise _classify(exc) from exc
            existing_headers = headers
        else:
            # 2026-09-15 bug fix: this used to check the module-level
            # campaign-lead REQUIRED_HEADERS unconditionally, regardless of
            # what schema THIS call actually needs (e.g. leadgen/export/
            # location_tracking_sheet.py's separate TRACKING_SHEET_HEADERS)
            # - every real campaign export happened to pass headers that are
            # a superset of REQUIRED_HEADERS, so this never surfaced until
            # the first real, non-campaign-schema call (the Coverage
            # tracking sheet) failed outright. `headers` (the caller's own
            # declared schema) is the correct thing to require present -
            # matches this module's own docstring ("never assumes it
            # matches... REQUIRED_HEADERS order, only that every required
            # header is present").
            missing = [h for h in headers if h not in existing_headers]
            if missing:
                raise SheetWriteError(
                    f"sheet '{tab}' (spreadsheet {sheet_id}) is missing required header(s): {missing} "
                    "- fix the real sheet's header row rather than writing into the wrong column"
                )

        self._worksheet_cache[(sheet_id, tab)] = (worksheet, existing_headers)
        return worksheet, existing_headers

    @_classify_auth_and_transport_errors
    def append_row(self, *, sheet_id: str, tab: str, headers: list[str], row: dict) -> str:
        client = self._get_client()
        worksheet, existing_headers = self._resolve_worksheet(client, sheet_id=sheet_id, tab=tab, headers=headers)

        export_id = row.get("export_id")
        if export_id and "export_id" in existing_headers:
            try:
                col_index = existing_headers.index("export_id") + 1
                col_values = worksheet.col_values(col_index)
            except gspread.exceptions.APIError as exc:
                raise _classify(exc) from exc
            if export_id in col_values:
                row_number = col_values.index(export_id) + 1
                return f"{sheet_id}:{tab}:row{row_number}"

        row_values = [_cell_value(row.get(header)) for header in existing_headers]
        try:
            result = worksheet.append_row(row_values, value_input_option=gspread.utils.ValueInputOption.raw)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        updated_range = (result or {}).get("updates", {}).get("updatedRange")
        return f"{sheet_id}:{tab}:{updated_range}" if updated_range else f"{sheet_id}:{tab}:appended"

    @_classify_auth_and_transport_errors
    def append_rows(self, *, sheet_id: str, tab: str, headers: list[str], rows: list[dict]) -> int:
        """2026-09-16 addition — see leadgen/export/google_sheets.py's
        SheetWriter.append_rows docstring for the contract and the real bug
        this fixes: leadgen/export/location_tracking_sheet.py used to call
        append_row() once PER LOCATION in a Python loop, each call redoing
        open_by_key + row_values from scratch — for a real ~55-row snapshot
        that is ~165 real Sheets API calls, which repeatedly blew through
        the real "Read requests per minute per user" quota (60/min) well
        before finishing, and left WHATEVER rows had already been appended
        in place when it failed partway through - a later retry then
        appended an overlapping second (third, fourth...) partial batch on
        top, since this snapshot has no per-row idempotency key (it isn't
        meant to need one - see that module's docstring; it assumes ONE
        clean call writes ONE clean batch).

        This method opens the spreadsheet/tab and validates headers exactly
        once, then writes every row in ONE real `worksheet.append_rows()`
        call - 3 real API calls total regardless of how many rows, and if
        that one call fails, nothing was written (no partial batch)."""
        if not rows:
            return 0
        client = self._get_client()
        worksheet, existing_headers = self._resolve_worksheet(client, sheet_id=sheet_id, tab=tab, headers=headers)

        values = [[_cell_value(row.get(header)) for header in existing_headers] for row in rows]
        try:
            worksheet.append_rows(values, value_input_option=gspread.utils.ValueInputOption.raw)
        except gspread.exceptions.APIError as exc:
            raise _classify(exc) from exc

        return len(rows)


def _cell_value(value):
    return "" if value is None else value


def _classify(exc: "gspread.exceptions.APIError") -> Exception:
    code = getattr(exc, "code", None)
    if code in _TRANSIENT_CODES:
        return ConnectionError(str(exc))
    return SheetWriteError(str(exc))
