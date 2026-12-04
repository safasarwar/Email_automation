# CLAUDE.md §12A "final export validation" — the last checkpoint before
# Google Sheets, independent of whatever earlier stages already decided.
# Re-confirms: lead has an approved verification status, is not suppressed,
# and the SPECIFIC (lead, campaign) assignment given is currently approved
# for an active campaign with a non-empty google_sheet_id. A caller must
# not bypass this by supplying a campaign ID, sheet ID, or status
# directly — the check is enforced here regardless of caller intent.
#
# Takes the specific CampaignAssignment being considered, not a lead-level
# campaign_id (multi-campaign eligibility: a lead may have several current
# assignments: each is validated for export independently).
#
# 2026-10-09 "opt-in local-evidence export policy" (client-approved,
# explicit, temporary pilot - config/pipeline.yaml
# allow_local_evidence_export, PipelineConfig field of the same name):
# `allow_local_evidence_export` defaults to False, which reproduces the
# EXACT prior behavior for every existing caller that omits it - only a
# genuinely `verified` email passes. When explicitly True, ONE additional,
# narrowly-scoped acceptance path opens at the verification-status check
# specifically: a lead whose email_local_evidence_level column (schema
# migration 9) is literally "locally_plausible" - set ONLY by
# leadgen/verification/email_verify.py from the STRUCTURED
# email_verification_chain log (leadgen/verification/
# local_fallback_verify.py local_evidence_level_from_chain_detail()), never
# inferred here from free text or re-derived from a fresh DNS lookup. Every
# OTHER check below (suppression, email-staleness, assignment/campaign
# validity) is completely unaffected by this flag - it only ever widens
# which VERIFICATION outcome is accepted, nothing else. This never sets
# email_verification_status to "verified" anywhere in the codebase.

from __future__ import annotations

from leadgen.campaigns.local_evidence_approval import LOCAL_EVIDENCE_APPROVED_STATUS
from leadgen.campaigns.schema import Campaign
from leadgen.storage.models import CampaignAssignment, Lead
from leadgen.verification.status import is_approved_for_export

_LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL = "locally_plausible"

# Assignment states that may still proceed to (or retry) export.
# "export_failed" is included deliberately — a prior transient failure
# (e.g. a network timeout) should be retried on the next run, not
# permanently blocked. "rejected"/"unmatched"/"export_blocked" are not
# retried here — export_blocked means a hard gate failed and needs new
# information (a fresh routing run), not a bare retry.
_EXPORTABLE_ASSIGNMENT_STATUSES = frozenset({"assigned", "campaign_prepared", "exported", "export_failed"})

# 2026-10-11 "Implement Explicit Approval and a One-Lead Local-Evidence
# Export Pilot": LOCAL_EVIDENCE_APPROVED_STATUS (leadgen/campaigns/
# local_evidence_approval.py) is accepted here ONLY as an ADDITIONAL member
# of the exportable-statuses set, and ONLY when the caller also explicitly
# passes allow_local_evidence_export=True for this specific call — doubly
# gated, never unconditionally added to _EXPORTABLE_ASSIGNMENT_STATUSES
# itself. An ordinary caller that omits the flag (every existing caller,
# the default) still sees exactly the original 4-status set; the new
# status is invisible to it. This is the narrowly-scoped change Step 5 of
# that task anticipated — review-only/approved local-evidence assignments
# must never become exportable "for free" merely by existing; they still
# require the SAME explicit, human-configured opt-in every other
# locally_plausible lead already requires via this same flag.
_LOCAL_EVIDENCE_EXPORTABLE_ASSIGNMENT_STATUSES = _EXPORTABLE_ASSIGNMENT_STATUSES | {LOCAL_EVIDENCE_APPROVED_STATUS}


def validate_for_export(
    lead: Lead, campaign: Campaign | None, assignment: CampaignAssignment | None,
    *, allow_local_evidence_export: bool = False, under_manual_review: bool = False,
) -> tuple[bool, str | None]:
    """Re-derives every export precondition from the lead/campaign/
    assignment records themselves — never trusts a caller-supplied
    campaign_id/status. Returns (True, None) only when every check
    passes.

    `allow_local_evidence_export` (2026-10-09, default False - see module
    docstring): when True, a lead with email_local_evidence_level ==
    "locally_plausible" also satisfies the verification check below, in
    addition to a genuine `verified` status. Every other check is
    unaffected.

    `under_manual_review` (2026-10-27): True while the lead has an
    unresolved review entry (repository.has_open_quarantine_entry()) -
    rejected for every campaign. This function has no database access, so
    export_lead() looks the queue up itself and passes it in; no caller can
    supply it."""
    if lead.suppressed:
        return False, "suppressed"

    if under_manual_review:
        return False, "under_manual_review"

    verification_ok = is_approved_for_export(lead.email_verification_status or "")
    locally_plausible = (
        allow_local_evidence_export
        and lead.email_local_evidence_level == _LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL
    )
    if not verification_ok and not locally_plausible:
        return False, f"verification_status_not_approved:{lead.email_verification_status}"

    if lead.verified_email != lead.email:
        return False, "email_changed_since_verification"

    if assignment is None:
        return False, "no_current_assignment"

    if assignment.lead_id != lead.lead_id:
        return False, "assignment_lead_mismatch"

    exportable_statuses = (
        _LOCAL_EVIDENCE_EXPORTABLE_ASSIGNMENT_STATUSES if allow_local_evidence_export else _EXPORTABLE_ASSIGNMENT_STATUSES
    )
    if assignment.assignment_status not in exportable_statuses:
        return False, f"assignment_not_approved:{assignment.assignment_status}"

    if campaign is None:
        return False, "campaign_not_found"

    if assignment.campaign_id != campaign.campaign_id:
        return False, "campaign_mismatch"

    if not campaign.active:
        return False, "campaign_inactive"

    if not campaign.google_sheet_id:
        return False, "missing_google_sheet_id"

    return True, None
