# Writes one (lead, campaign) assignment's row to that campaign's Google
# Sheet. Resolves google_sheet_id/sheet_tab from campaign config (never
# hardcoded, never accepted from a caller), and writes only to that sheet
# via final_validation.py's gate (verification status + suppression +
# assignment/campaign completeness — enforced here too, not just trusted
# from upstream). A lead with multiple approved assignments is exported
# once per assignment, independently — each call here operates on exactly
# one (lead, campaign) pair, never "the" campaign for a lead.
#
# Idempotent: export_key = campaign_id + lead_id (never a row number) — the
# same idempotency key design already scopes correctly per campaign, so a
# lead approved for campaigns A and C gets two independent, independently-
# idempotent export_records rows, never conflated.
#
# Retries transient Google API failures (leadgen/common/retry.py) with
# bounded exponential backoff; a timeout after a successful write must not
# duplicate the row on the next attempt. Columns mapped via
# export/sheet_schema.py header names, not position.
#
# Write-only — never reads campaign status back from Sheets or ReachInbox.
#
# No real Google API client here yet, deliberately — a GspreadSheetWriter
# that actually talks to Google Sheets is a provider integration, and this
# project is not connecting to the client's real sheets until Docs/campaigns
# arrives and real google_sheet_id values exist. SheetWriter is the
# interface any future adapter implements; InMemorySheetWriter is the
# mocked/local implementation this module is fully tested against today.

from __future__ import annotations

import sqlite3
from typing import Protocol

from leadgen.campaigns.schema import Campaign, RetryConfig
from leadgen.common import errors as errors_module
from leadgen.common.ids import new_id, now_iso
from leadgen.common.retry import RetryExhausted, call_with_retry, is_transient_network_error
from leadgen.export import sheet_schema
from leadgen.export.final_validation import validate_for_export
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment, ExportRecord, Lead, LeadSource


class SheetWriteError(Exception):
    """Raised by a SheetWriter implementation for a PERMANENT,
    non-retryable write failure — invalid/expired credentials, permission
    denied, spreadsheet/tab not found, or a required header genuinely
    absent from the real destination sheet. Distinct from
    ConnectionError/TimeoutError, which mean "transient — retry me" and are
    the only exceptions leadgen/common/retry.py's call_with_retry treats as
    retryable here. A provider-specific adapter (e.g.
    leadgen/export/google_sheets_gspread.py) is responsible for
    classifying its own real exceptions into one of these three types —
    this module stays provider-agnostic and never imports a real API
    client itself (CLAUDE.md §8)."""


class SheetWriter(Protocol):
    def append_row(self, *, sheet_id: str, tab: str, headers: list[str], row: dict) -> str:
        """Returns an informational row reference — never used as a
        permanent identifier (CLAUDE.md §5: "do not use row numbers as
        permanent identifiers"). The idempotency key is export_key, always.
        Must raise only ConnectionError/TimeoutError (transient) or
        SheetWriteError (permanent) — never let a provider-specific
        exception type escape uncaught (CLAUDE.md §7: no silent failures,
        but also no uncaught crash of the whole run over one lead)."""
        ...

    def append_rows(self, *, sheet_id: str, tab: str, headers: list[str], rows: list[dict]) -> int:
        """2026-09-16 addition: appends MANY rows in ONE underlying API
        round-trip, for a caller writing a whole batch at once (leadgen/
        export/location_tracking_sheet.py's coverage snapshot — NOT the
        per-lead campaign exporter above, which correctly stays one row per
        real, independent export event). Returns the number of rows
        written. Same failure-mode contract as append_row: only
        ConnectionError/TimeoutError (transient) or SheetWriteError
        (permanent) ever escape. A real implementation must not leave a
        PARTIAL batch behind on failure — see leadgen/export/
        google_sheets_gspread.py's module docstring for the 2026-09-16 bug
        this fixes (a per-row loop left partial, duplicate-prone snapshots
        behind whenever a mid-batch rate limit was hit)."""
        ...


class InMemorySheetWriter:
    """Mocked/local writer: keeps rows per (sheet_id, tab) in memory. Used
    by tests and dry runs; a real adapter (gspread-backed) is a separate,
    not-yet-implemented class satisfying the same SheetWriter protocol."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], list[dict]] = {}

    def append_row(self, *, sheet_id: str, tab: str, headers: list[str], row: dict) -> str:
        key = (sheet_id, tab)
        stored = {header: row.get(header) for header in headers}
        self.rows.setdefault(key, []).append(stored)
        return f"{sheet_id}:{tab}:{len(self.rows[key])}"

    def append_rows(self, *, sheet_id: str, tab: str, headers: list[str], rows: list[dict]) -> int:
        key = (sheet_id, tab)
        for row in rows:
            self.rows.setdefault(key, []).append({header: row.get(header) for header in headers})
        return len(rows)


def _record_assignment_outcome(
    conn: sqlite3.Connection, assignment: CampaignAssignment, status: str, *, run_id: str | None
) -> CampaignAssignment:
    """Every export outcome (blocked/failed/succeeded) is its own new
    campaign_assignments row, carrying the prep content forward — never a
    lead-level status, since export is scoped to one (lead, campaign)
    pair."""
    new_assignment = CampaignAssignment(
        lead_id=assignment.lead_id,
        campaign_id=assignment.campaign_id,
        assignment_status=status,
        score_breakdown=assignment.score_breakdown,
        personalization=assignment.personalization,
        template_id=assignment.template_id,
        prepared_at=assignment.prepared_at,
        run_id=run_id,
        created_at=now_iso(),
    )
    new_id_ = repository.insert_campaign_assignment(conn, new_assignment)
    new_assignment.id = new_id_
    return new_assignment


def export_lead(
    conn: sqlite3.Connection,
    lead: Lead,
    campaign: Campaign | None,
    assignment: CampaignAssignment | None,
    sheet_writer: SheetWriter,
    retry_config: RetryConfig,
    *,
    sources: list[LeadSource] | None = None,
    run_id: str | None = None,
    allow_local_evidence_export: bool = False,
) -> CampaignAssignment:
    """Exports exactly one (lead, campaign) assignment. Defense-in-depth:
    re-validates via final_validation.py itself rather than trusting that
    lead/campaign/assignment were already checked upstream. A caller
    cannot bypass the gate by constructing a pair that skips earlier
    stages — this function re-derives the decision from the records it's
    given.

    `allow_local_evidence_export` (2026-10-09, default False - see
    leadgen/export/final_validation.py's module docstring) is passed
    straight through to validate_for_export() - this function grants no
    approval of its own, it only forwards the caller's (pipeline_config's)
    explicit, configured choice.

    Idempotent on export_key = campaign_id + lead_id: if a prior call
    already reached status="exported" for this key, returns the current
    assignment immediately without calling sheet_writer again — a retry
    after a crash/timeout cannot produce a second row.

    2026-10-27: an unresolved manual-review entry (CLAUDE.md §28) blocks the
    export for every campaign - looked up here from the database, never
    taken from the caller."""
    ok, reason = validate_for_export(
        lead, campaign, assignment, allow_local_evidence_export=allow_local_evidence_export,
        under_manual_review=repository.has_open_quarantine_entry(conn, lead.lead_id),
    )
    if not ok:
        errors_module.record_error(
            conn,
            stage="export",
            error_type="export_blocked",
            lead_id=lead.lead_id,
            campaign_id=assignment.campaign_id if assignment else None,
            message=reason,
            retryable=False,
            run_id=run_id,
        )
        if assignment is None:
            # Nothing to attach the outcome to — caller passed no current
            # assignment for this campaign at all; nothing further to do.
            raise ValueError(f"cannot export lead {lead.lead_id}: {reason}")
        return _record_assignment_outcome(conn, assignment, "export_blocked", run_id=run_id)

    export_key = f"{campaign.campaign_id}:{lead.lead_id}"
    existing = repository.get_export_record_by_key(conn, export_key)

    if existing and existing.status == "exported":
        return assignment

    # 2026-11-16 (client-authorized) defense in depth, re-derived from the
    # database at the moment of writing - never from the lead object's
    # possibly stale flags: (1) the global suppression list (email, company
    # domain and the email's own domain); (2) the global cross-campaign
    # restriction (leadgen/campaigns/company_claims.py).
    from leadgen.campaigns.company_claims import blocking_contact
    from leadgen.suppression.suppression_list import check_suppression

    late_block = None
    suppressed_now, suppression_reason = check_suppression(conn, email=lead.email, company_domain=lead.company_domain)
    if suppressed_now:
        late_block = f"suppressed:{suppression_reason}"
    else:
        contact = blocking_contact(conn, lead_id=lead.lead_id, email=lead.email, company_domain=lead.company_domain,
                                   campaign_id=campaign.campaign_id)
        if contact is not None:
            late_block = f"already_contacted_by_other_campaign:{contact.campaign_id}:{contact.match}"
    if late_block is None and campaign.require_business_evidence and campaign.icp_rules.industry_in:
        # 2026-11-19 (client-authorized): qualification is rechecked at the
        # moment of export from the LATEST cached website evidence plus any
        # recorded review - only QUALIFIED is ever written (no network call).
        from leadgen.verification.qualification import QUALIFIED, current_decision

        decision = current_decision(conn, lead, campaign)
        if decision.outcome != QUALIFIED:
            late_block = f"not_qualified:{decision.outcome}:{decision.reason}"[:300]
    if late_block is not None:
        errors_module.record_error(
            conn, stage="export", error_type="export_blocked", lead_id=lead.lead_id,
            campaign_id=campaign.campaign_id, message=late_block, retryable=False, run_id=run_id,
        )
        return _record_assignment_outcome(conn, assignment, "export_blocked", run_id=run_id)

    if existing is None:
        record = ExportRecord(
            export_id=new_id(),
            lead_id=lead.lead_id,
            campaign_id=campaign.campaign_id,
            export_key=export_key,
            status="export_pending",
            attempt_count=0,
            run_id=run_id,
        )
        repository.insert_export_record(conn, record)
    else:
        record = existing

    row = sheet_schema.build_row(lead, campaign, assignment, sources, include_evidence_level=allow_local_evidence_export)
    row["export_id"] = record.export_id
    sheet_schema.validate_headers(row)
    headers = sheet_schema.headers_for_row(row)

    record.attempt_count += 1

    try:
        row_ref = call_with_retry(
            lambda: sheet_writer.append_row(
                sheet_id=campaign.google_sheet_id, tab=campaign.sheet_tab, headers=headers, row=row
            ),
            retry_config=retry_config,
            is_retryable=is_transient_network_error,
        )
    except (RetryExhausted, OSError, SheetWriteError) as exc:
        record.status = "export_failed"
        record.last_error = str(exc)
        repository.update_export_record(conn, record)
        errors_module.record_error(
            conn,
            stage="export",
            error_type="sheet_write_failed",
            lead_id=lead.lead_id,
            campaign_id=campaign.campaign_id,
            message=str(exc),
            # A SheetWriteError is permanent (never retried by call_with_retry
            # in the first place - see is_retryable there); RetryExhausted/
            # Connection/TimeoutError mean transient attempts were exhausted
            # and a later run may still succeed.
            retryable=not isinstance(exc, SheetWriteError),
            run_id=run_id,
        )
        return _record_assignment_outcome(conn, assignment, "export_failed", run_id=run_id)

    record.status = "exported"
    record.sheet_row_ref = row_ref
    record.exported_at = now_iso()

    # 2026-10-13 fix: the export_records update and the "exported"
    # campaign_assignments row must land as ONE atomic commit — see
    # repository.finalize_export_success()'s docstring for the confirmed
    # real crash (an interrupted run) this closes. Previously these were
    # two separate self-committing writes (update_export_record() then
    # _record_assignment_outcome()), so a crash between them could leave
    # export_records correctly at "exported" while campaign_assignments
    # stayed stranded at "campaign_prepared" forever.
    new_assignment = CampaignAssignment(
        lead_id=assignment.lead_id,
        campaign_id=assignment.campaign_id,
        assignment_status="exported",
        score_breakdown=assignment.score_breakdown,
        personalization=assignment.personalization,
        template_id=assignment.template_id,
        prepared_at=assignment.prepared_at,
        run_id=run_id,
        created_at=now_iso(),
    )
    new_assignment.id = repository.finalize_export_success(conn, record, new_assignment)
    return new_assignment
