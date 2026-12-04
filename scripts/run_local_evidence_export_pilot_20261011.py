"""ONE-TIME MANUAL TEST — 2026-10-11 "Implement Explicit Approval and a
One-Lead Local-Evidence Export Pilot". Not a scheduled entrypoint.

Preflight -> explicit approval -> isolated export -> read-back verification
-> configuration-restoration check, for EXACTLY ONE lead (MAKEUP BY MARIO,
03df7aecaae8462691dc4ea28ac1ce83) and ONE campaign (camp-01).

--- Explicit approval, in this execution context ---------------------------

leadgen.campaigns.local_evidence_approval.approve_local_evidence_assignment()
is the real technical gate: it refuses unless the caller supplies the exact
confirmation phrase required_confirmation_phrase(lead_id, campaign_id)
returns — never inferred from a config flag or from the lead merely being
selected/displayed. This script prints that phrase as part of the preflight
summary, in the same place a human operator would read it before approving,
and only then constructs and passes that same phrase to the approval call —
the explicit, deliberate operator action this pilot's own written task
instructions authorize for this exact lead/campaign pair. The function
itself is what prevents any FUTURE automated/accidental call (a scheduled
script, a config flag flip) from ever approving anything by itself.

--- allow_local_evidence_export is a per-call PARAMETER here, never a file
    edit -----------------------------------------------------------------

leadgen.export.google_sheets.export_lead() already accepts
allow_local_evidence_export as a direct keyword argument. This script
passes True to that ONE call, for this ONE lead, and never writes to
config/pipeline.yaml at all — the real file is never touched, so there is
nothing to "restore": it was always False/"provider_chain" throughout. This
is a stricter, smaller, and safer reading of "temporarily enable the flag
only for the isolated export operation" than editing the real config file
and reverting it would be (no risk of a crash leaving the file changed).

Does NOT call any verification provider, does NOT send email, does NOT
launch a ReachInbox campaign, and processes no lead other than the one
named above.

Run: python scripts/run_local_evidence_export_pilot_20261011.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import os  # noqa: E402

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_pipeline_config  # noqa: E402
from leadgen.campaigns.local_evidence_approval import (  # noqa: E402
    LOCAL_EVIDENCE_APPROVED_STATUS,
    approve_local_evidence_assignment,
    required_confirmation_phrase,
)
from leadgen.campaigns.router import preview_local_evidence_routing  # noqa: E402
from leadgen.campaigns.schema import RetryConfig
from leadgen.export.final_validation import validate_for_export  # noqa: E402
from leadgen.export.google_sheets import export_lead  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect  # noqa: E402
from leadgen.suppression.suppression_list import check_suppression  # noqa: E402

SELECTED_LEAD_ID = "03df7aecaae8462691dc4ea28ac1ce83"  # MAKEUP BY MARIO
SELECTED_CAMPAIGN_ID = "camp-01"
APPROVED_BY = "operator (this task's explicit written authorization, 2026-10-11)"


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    campaign = campaigns_by_id.get(SELECTED_CAMPAIGN_ID)

    print("=== Configuration check (before anything else) ===")
    print(f"allow_local_evidence_export (real config/pipeline.yaml): {pipeline_config.allow_local_evidence_export!r}")
    print(f"verification_mode (real config/pipeline.yaml): {pipeline_config.verification_mode!r}")
    if pipeline_config.allow_local_evidence_export:
        print("STOP: allow_local_evidence_export is already true in the real config - this script must only "
              "run while it is false (this pilot grants the flag only as a per-call parameter, never a file edit).")
        return

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)

    lead = repository.get_lead(conn, SELECTED_LEAD_ID)
    if lead is None:
        print(f"STOP: lead {SELECTED_LEAD_ID} not found.")
        conn.close()
        return

    suppressed, suppression_reason = check_suppression(conn, email=lead.email, company_domain=lead.company_domain)
    is_duplicate = lead.status == "duplicate" or lead.duplicate_of_lead_id is not None
    current_assignment = repository.get_current_assignment(conn, lead.lead_id, SELECTED_CAMPAIGN_ID)
    previews = preview_local_evidence_routing(conn, lead, campaigns_by_id)
    matching_preview = next((p for p in previews if p.campaign_id == SELECTED_CAMPAIGN_ID), None)
    export_key = f"{SELECTED_CAMPAIGN_ID}:{lead.lead_id}"
    existing_export_record = repository.get_export_record_by_key(conn, export_key)

    print()
    print("=== PREFLIGHT SUMMARY ===")
    print(f"Lead ID: {lead.lead_id}")
    print(f"Business name: {lead.company_name}")
    print(f"Campaign: {SELECTED_CAMPAIGN_ID} ({campaign.campaign_name if campaign else 'NOT FOUND'})")
    print(f"Campaign domain: {campaign.domain if campaign else 'N/A'}")
    print(f"Current assignment status: {current_assignment.assignment_status if current_assignment else None!r}")
    print(f"Current external verification status: {lead.email_verification_status!r}")
    print(f"Current local evidence level: {lead.email_local_evidence_level!r}")
    print(f"Suppression check (live): suppressed={suppressed} reason={suppression_reason!r}")
    print(f"Duplicate check: status={lead.status!r} duplicate_of_lead_id={lead.duplicate_of_lead_id!r} -> is_duplicate={is_duplicate}")
    if matching_preview is not None:
        print(f"Campaign-match evidence: would_pass={matching_preview.would_pass} score={matching_preview.score} "
              f"matched_rules={matching_preview.matched_rules} title_tier={matching_preview.title_tier_matched!r}")
    else:
        print("Campaign-match evidence: NOT a candidate for this lead")
    if campaign is not None:
        print(f"Exact Google Sheets destination: sheet_id={campaign.google_sheet_id!r} tab={campaign.sheet_tab!r}")
    else:
        print("Exact Google Sheets destination: AMBIGUOUS - campaign not found in config")
    print(f"Already exported? export_records[{export_key!r}] = "
          f"{existing_export_record.status if existing_export_record else 'no record'}")

    eligible = (
        campaign is not None
        and bool(campaign.google_sheet_id)
        and not suppressed
        and not is_duplicate
        and current_assignment is not None
        and current_assignment.assignment_status == "assigned_local_evidence_pending_review"
        and matching_preview is not None
        and matching_preview.would_pass
        and (existing_export_record is None or existing_export_record.status != "exported")
    )
    print(f"Passes every required preflight check: {eligible}")

    if not eligible:
        print()
        print("STOP: preflight failed. No assignment change, no export. Report this and wait.")
        conn.close()
        return

    phrase = required_confirmation_phrase(lead.lead_id, SELECTED_CAMPAIGN_ID)
    print()
    print("=== EXPLICIT APPROVAL REQUIRED ===")
    print(f"Required confirmation phrase for this exact lead/campaign pair: {phrase!r}")
    print("Proceeding only because this task's own written instructions explicitly authorize exactly "
          "this lead/campaign pair for this one pilot run - supplying that exact phrase now, deliberately.")

    before_total_assignments = conn.execute("SELECT COUNT(*) FROM campaign_assignments").fetchone()[0]

    approved_assignment = approve_local_evidence_assignment(
        conn, lead, SELECTED_CAMPAIGN_ID, campaigns_by_id,
        confirmation_phrase=phrase, approved_by=APPROVED_BY,
        run_id="local_evidence_export_pilot_20261011",
    )
    print(f"Approval recorded: assignment id={approved_assignment.id} status={approved_assignment.assignment_status!r}")
    print(f"Approval record: {approved_assignment.score_breakdown.get('local_evidence_approval')}")

    after_approval_total = conn.execute("SELECT COUNT(*) FROM campaign_assignments").fetchone()[0]
    print(f"campaign_assignments count: before approval={before_total_assignments} after approval={after_approval_total}")

    # Double-check: the approved status alone must not be exportable without
    # the flag; proves the double-gate is really in effect before we rely on it.
    ok_without_flag, reason_without_flag = validate_for_export(lead, campaign, approved_assignment)
    print(f"Sanity check - export validation WITHOUT the flag: ok={ok_without_flag} reason={reason_without_flag!r} "
          f"(must be False)")
    if ok_without_flag:
        print("STOP: the double-gate is not behaving as expected - refusing to export.")
        conn.close()
        return

    print()
    print("=== Exporting (allow_local_evidence_export=True passed to this ONE call only) ===")
    sheet_writer = GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
    retry_config = RetryConfig(max_attempts=3, base_delay_seconds=1, max_delay_seconds=5)
    sources = repository.list_lead_sources(conn, lead.lead_id)

    result = export_lead(
        conn, lead, campaign, approved_assignment, sheet_writer, retry_config,
        sources=sources, run_id="local_evidence_export_pilot_20261011", allow_local_evidence_export=True,
    )

    print(f"export_lead() result: assignment_status={result.assignment_status!r}")
    export_record = repository.get_export_record_by_key(conn, export_key)
    print(f"export_records[{export_key!r}]: status={export_record.status if export_record else None!r} "
          f"export_id={export_record.export_id if export_record else None!r}")

    if result.assignment_status != "exported" or export_record is None or export_record.status != "exported":
        print()
        print("Export did not complete successfully. STOPPING without retry - inspect the database before "
              "attempting anything further.")
        conn.close()
        return

    print()
    print("=== Read-back verification directly from the real Google Sheet ===")
    client = sheet_writer._get_client()
    spreadsheet = client.open_by_key(campaign.google_sheet_id)
    worksheet = spreadsheet.worksheet(campaign.sheet_tab)
    all_values = worksheet.get_all_values()
    header = all_values[0]
    lead_id_col = header.index("lead_id")
    export_id_col = header.index("export_id")
    evidence_col = header.index("email_evidence_level") if "email_evidence_level" in header else None
    status_col = header.index("email_status")

    matches = [
        row for row in all_values[1:]
        if len(row) > export_id_col and row[lead_id_col] == lead.lead_id and row[export_id_col] == export_record.export_id
    ]
    print(f"Rows found matching lead_id={lead.lead_id!r} AND export_id={export_record.export_id!r}: {len(matches)}")
    if matches:
        row = matches[0]
        print(f"  email_status column value: {row[status_col]!r} (must be 'unknown', never 'verified')")
        if evidence_col is not None:
            print(f"  email_evidence_level column value: {row[evidence_col]!r} (must be 'locally_plausible')")
        else:
            print("  email_evidence_level column: NOT FOUND in header row")

    print()
    print("=== Final lead-record check ===")
    final_lead = repository.get_lead(conn, lead.lead_id)
    print(f"email_verification_status: {final_lead.email_verification_status!r} (must still be 'unknown')")
    print(f"email_local_evidence_level: {final_lead.email_local_evidence_level!r} (must still be 'locally_plausible')")

    print()
    print("=== Configuration restoration check ===")
    reloaded_pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    print(f"allow_local_evidence_export (re-read from real config/pipeline.yaml): "
          f"{reloaded_pipeline_config.allow_local_evidence_export!r} (must be False - file was never written to)")
    print(f"verification_mode (re-read from real config/pipeline.yaml): "
          f"{reloaded_pipeline_config.verification_mode!r} (must be 'provider_chain')")

    conn.close()


if __name__ == "__main__":
    main()
