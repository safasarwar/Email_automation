# 2026-10-11 "Implement Explicit Approval and a One-Lead Local-Evidence
# Export Pilot" — the explicit human-approval step between a review-only
# assignment (leadgen/campaigns/router.py's
# create_local_evidence_review_assignment(), assignment_status =
# "assigned_local_evidence_pending_review") and the isolated export pilot
# (leadgen/export/final_validation.py / google_sheets.py's existing
# export_lead(), unmodified except for the one narrowly-scoped
# double-gated addition documented there).
#
# Reuses every existing pattern rather than inventing a parallel system:
# - the SAME append-only campaign_assignments convention every other
#   routing/export stage already uses (latest row per (lead, campaign) pair
#   is current state — leadgen/storage/repository.py
#   get_current_assignment()/list_current_assignments()).
# - the SAME score_breakdown_json free-form audit column router.py and
#   outreach_selection.py already use to carry an explainable decision
#   record forward (CLAUDE.md §14) — no schema migration, no new table.
# - the SAME suppression/duplicate/eligibility checks
#   create_local_evidence_review_assignment() enforces, re-derived here
#   independently rather than trusted from the caller (defense-in-depth,
#   matching leadgen/export/final_validation.py's own philosophy).
#
# "Explicit approval" is enforced by requiring the caller to construct and
# pass an exact confirmation phrase naming THIS lead and THIS campaign
# (required_confirmation_phrase() below) — never inferred from a
# configuration flag, a lead being merely selected/displayed, or any other
# implicit signal. A human-facing CLI only needs to print that phrase and
# require it be re-entered/re-confirmed before calling this function; the
# function itself refuses outright if the phrase does not match exactly.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.router import LOCAL_EVIDENCE_ASSIGNMENT_STATUS
from leadgen.campaigns.schema import Campaign
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment, Lead

# Deliberately distinct from every OTHER assignment_status in the project
# (LOCAL_EVIDENCE_ASSIGNMENT_STATUS included) so it is never swept up by any
# existing consumer's allowlist by accident:
#   - leadgen/campaigns/outreach_selection.py _ELIGIBLE_FOR_SELECTION
#   - leadgen/pipeline.py run_outreach_cycle()'s hardcoded discovery query
#   - leadgen/campaign_prep/sequence.py's approved-status whitelist
# The ONE deliberate exception is leadgen/export/final_validation.py, which
# accepts this status ONLY when the caller also explicitly passes
# allow_local_evidence_export=True for that specific call (double-gated —
# see that module's own comment for the exact mechanism). See
# tests/test_local_evidence_approval.py for regression tests proving all
# of the above, not just asserting the constant's intent.
LOCAL_EVIDENCE_APPROVED_STATUS = "export_approved_local_evidence"

_LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL = "locally_plausible"


def required_confirmation_phrase(lead_id: str, campaign_id: str) -> str:
    """The exact phrase approve_local_evidence_assignment() requires for
    THIS (lead, campaign) pair — naming both explicitly so approving one
    pair can never be mistaken for approving a different one. A caller
    (CLI, script) prints this phrase as part of the preflight summary and
    must obtain it back, verbatim, as a deliberate operator action before
    calling approve_local_evidence_assignment() — never inferred from a
    config flag or from the lead merely having been selected/displayed."""
    return f"APPROVE LOCAL-EVIDENCE EXPORT {lead_id} / {campaign_id}"


def approve_local_evidence_assignment(
    conn: sqlite3.Connection,
    lead: Lead,
    campaign_id: str,
    campaigns_by_id: dict[str, Campaign],
    *,
    confirmation_phrase: str,
    approved_by: str,
    run_id: str | None = None,
    max_existing_approvals: int = 1,
) -> CampaignAssignment:
    """Promotes an existing review-only assignment
    (LOCAL_EVIDENCE_ASSIGNMENT_STATUS) to the explicitly-approved,
    export-eligible status (LOCAL_EVIDENCE_APPROVED_STATUS) for ONE
    specific (lead, campaign) pair. Never computes campaign fit itself —
    the review-only assignment this promotes already recorded that
    (router.py's preview_local_evidence_routing()); this function's only
    job is recording an explicit human decision on top of an
    already-eligible candidate.

    Deliberately does NOT touch the lead record: no
    repository.update_lead() call, no change to lead.status,
    lead.email_verification_status, or lead.email_local_evidence_level —
    exactly like create_local_evidence_review_assignment(), for the same
    reason (this must never look like, or risk becoming, an authoritative
    verification outcome at the lead level).

    Every precondition below raises ValueError with a specific, diagnostic
    reason (CLAUDE.md §7 — no silent failures, no guessing):

      - lead.email_local_evidence_level must be exactly "locally_plausible"
        — re-checked here independently, never trusted from the caller or
        from the existing assignment row alone (defense-in-depth, matching
        leadgen/export/final_validation.py's own philosophy of re-deriving
        every precondition from current records).
      - lead.suppressed, lead.status == "duplicate", or
        lead.duplicate_of_lead_id set all refuse — global suppression and
        terminal-duplicate status always win, at every stage, approval
        included.
      - `confirmation_phrase` must equal required_confirmation_phrase(lead.
        lead_id, campaign_id) EXACTLY — merely calling this function with
        no phrase, a stale phrase, or a phrase for a different lead/
        campaign is refused; there is no way to approve "by default".
      - The (lead_id, campaign_id) pair's CURRENT assignment must already
        be LOCAL_EVIDENCE_ASSIGNMENT_STATUS (i.e. already went through
        create_local_evidence_review_assignment() first) — this function
        never creates the review-only assignment itself, only promotes an
        existing one, and refuses to promote anything else (a plain
        "assigned"/"rejected"/"exported" row from a real route_lead() run,
        or no current assignment at all).
      - `max_existing_approvals` (default 1, this pilot's own explicit
        scope — "support only one explicitly approved lead") refuses a NEW
        approval once that many OTHER (lead, campaign) pairs already carry
        LOCAL_EVIDENCE_APPROVED_STATUS as their current state. Re-approving
        the SAME pair that is already approved is always allowed
        (idempotent no-op below) and never counts against this limit.

    Idempotent: if this exact pair is already LOCAL_EVIDENCE_APPROVED_STATUS,
    returns the existing row unchanged — a repeated call (even with a
    freshly re-confirmed phrase) creates no second row and generates no
    duplicate approval record."""
    if lead.email_local_evidence_level != _LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL:
        raise ValueError(
            f"lead {lead.lead_id} is not eligible for local-evidence approval: "
            f"email_local_evidence_level={lead.email_local_evidence_level!r} (must be "
            f"{_LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL!r})"
        )
    if lead.suppressed:
        raise ValueError(f"lead {lead.lead_id} is suppressed - cannot be approved for export")
    if lead.status == "duplicate" or lead.duplicate_of_lead_id is not None:
        raise ValueError(f"lead {lead.lead_id} is a terminal duplicate - cannot be approved for export")

    expected_phrase = required_confirmation_phrase(lead.lead_id, campaign_id)
    if confirmation_phrase != expected_phrase:
        raise ValueError(
            f"explicit approval was not provided or did not match exactly for lead {lead.lead_id} / "
            f"campaign {campaign_id}: this lead/campaign pair's approval cannot be inferred or defaulted"
        )

    current = repository.get_current_assignment(conn, lead.lead_id, campaign_id)
    if current is not None and current.assignment_status == LOCAL_EVIDENCE_APPROVED_STATUS:
        return current  # idempotent - a repeated approval creates no second row

    if current is None or current.assignment_status != LOCAL_EVIDENCE_ASSIGNMENT_STATUS:
        raise ValueError(
            f"lead {lead.lead_id} / campaign {campaign_id} has no current review-only assignment to "
            f"approve (current status={current.assignment_status if current else None!r}) - "
            "create_local_evidence_review_assignment() must run first"
        )

    existing_approvals = repository.list_lead_ids_with_current_assignment_status(
        conn, [LOCAL_EVIDENCE_APPROVED_STATUS]
    )
    if existing_approvals and lead.lead_id not in existing_approvals and len(existing_approvals) >= max_existing_approvals:
        raise ValueError(
            f"refusing to approve lead {lead.lead_id} / campaign {campaign_id}: "
            f"{len(existing_approvals)} other lead(s) already carry {LOCAL_EVIDENCE_APPROVED_STATUS!r} "
            f"(max_existing_approvals={max_existing_approvals}) - this pilot supports only one "
            "explicitly approved lead at a time"
        )

    approval_record = {
        **(current.score_breakdown or {}),
        "local_evidence_approval": {
            "approved": True,
            "approved_at": now_iso(),
            "approved_by": approved_by,
            "lead_id": lead.lead_id,
            "campaign_id": campaign_id,
            "promoted_from_assignment_id": current.id,
            "promoted_from_status": current.assignment_status,
        },
    }
    new_assignment = CampaignAssignment(
        lead_id=lead.lead_id,
        campaign_id=campaign_id,
        assignment_status=LOCAL_EVIDENCE_APPROVED_STATUS,
        score_breakdown=approval_record,
        run_id=run_id,
        created_at=now_iso(),
    )
    new_assignment.id = repository.insert_campaign_assignment(conn, new_assignment)
    return new_assignment
