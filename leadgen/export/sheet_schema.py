# CLAUDE.md §16. Canonical column list shared by all 8 campaign sheets,
# audited so every field has a documented downstream purpose:
#
#   lead_id, campaign_id, campaign_name, company_name, company_domain,
#   industry, company_size, country, first_name, last_name, job_title,
#   email, email_status, verification_provider, verified_at,
#   verification_reason, source, source_record_id, icp_score, segment,
#   personalization fields, sequence/template_id, prepared_at, exported_at,
#   export_id, pipeline_version
#
# company_website and city are deliberately NOT in this default list — see
# CLAUDE.md §16 "Removed from the default schema". Either may appear only
# as a documented campaign-specific extra column (config/data_policy.yaml
# optional_fields), never fetched via enrichment for the purpose.
#
# verification_provider/verified_at/verification_reason are required per
# §12A's "Google Sheet audit fields" and were missing from an earlier draft
# of this schema — added here to close that gap.
#
# The exporter maps by these header names, never by column position; a
# documented campaign-specific extra field is allowed, a missing required
# header is not — that fails the write clearly instead of writing into the
# wrong column.

from __future__ import annotations

from leadgen.campaigns.schema import Campaign
from leadgen.storage.models import CampaignAssignment, Lead, LeadSource

REQUIRED_HEADERS = [
    "lead_id",
    "campaign_id",
    "campaign_name",
    "company_name",
    "company_domain",
    "industry",
    "company_size",
    "country",
    "first_name",
    "last_name",
    "job_title",
    "email",
    "email_status",
    "verification_provider",
    "verified_at",
    "verification_reason",
    "source",
    "source_record_id",
    "icp_score",
    "segment",
    "sequence_template_id",
    "prepared_at",
    "exported_at",
    "export_id",
    "pipeline_version",
]


class MissingRequiredHeaderError(Exception):
    """A required header key is absent from a row dict entirely — a
    structural bug (e.g. a renamed field), not a lead simply having no
    value for that column. Per CLAUDE.md §16, fail clearly rather than
    silently writing into the wrong column."""


def _evidence_level(lead: Lead) -> str:
    """2026-10-09 - honest, lead-state-derived label distinguishing a real
    external verification verdict from the opt-in local-evidence pilot
    policy (leadgen/export/final_validation.py). Computed purely from the
    lead's own persisted fields - never from which policy happened to let
    this specific row through - so it stays accurate even if the policy
    setting changes later. "none" should not occur for a row that actually
    passed export validation, but is reported explicitly rather than
    guessed if it somehow does (CLAUDE.md §7)."""
    if lead.email_verification_status == "verified":
        return "externally_verified"
    if lead.email_local_evidence_level == "locally_plausible":
        return "locally_plausible"
    return "none"


def build_row(
    lead: Lead,
    campaign: Campaign,
    assignment: CampaignAssignment,
    sources: list[LeadSource] | None = None,
    *,
    include_evidence_level: bool = False,
) -> dict:
    """One row = one (lead, campaign) assignment — a lead approved for
    multiple campaigns produces one independently-built row per campaign,
    each with that campaign's own score/personalization/template_id, never
    a lead-level value shared across sheets.

    `segment` defaults to the assigned campaign's name — no distinct
    sub-segmentation concept exists yet (that's the kind of thing
    Docs/campaigns may define later); this is a placeholder that reuses
    already-known data rather than inventing a new one. Personalization
    fields (subject/body/etc., whatever a real template produced) are
    merged in as additional columns beyond REQUIRED_HEADERS.

    `include_evidence_level` (2026-10-09, default False): adds the extra
    "email_evidence_level" column (see _evidence_level below) ONLY when
    True. Defaulting to False is deliberate and load-bearing, not just a
    style choice: leadgen/export/google_sheets_gspread.py's real writer
    requires every header a row declares to already exist in the real
    destination sheet's own header row (CLAUDE.md §16 "fail clearly rather
    than silently writing into the wrong column") - unconditionally adding
    a brand-new column would break every real export against all 8
    existing client sheets, which don't have this column, regardless of
    whether the local-evidence policy is even enabled. The caller
    (leadgen/export/google_sheets.py export_lead()) passes True only when
    config/pipeline.yaml's allow_local_evidence_export is itself True -
    i.e. this column only appears in the real output once a human has
    actually opted into the policy (and, as part of that, added the
    matching column to the real sheet - see the pilot activation steps)."""
    primary_source = sources[0] if sources else None
    score = (assignment.score_breakdown or {}).get("score") if assignment.score_breakdown else None

    row: dict = {
        "lead_id": lead.lead_id,
        "campaign_id": assignment.campaign_id,
        "campaign_name": campaign.campaign_name,
        "company_name": lead.company_name,
        "company_domain": lead.company_domain,
        "industry": lead.industry,
        "company_size": lead.company_size,
        "country": lead.country,
        "first_name": lead.first_name,
        "last_name": lead.last_name,
        "job_title": lead.job_title,
        "email": lead.email,
        "email_status": lead.email_verification_status,
        "verification_provider": lead.email_verification_provider,
        "verified_at": lead.email_verified_at,
        "verification_reason": lead.email_verification_reason,
        "source": primary_source.source if primary_source else None,
        "source_record_id": primary_source.source_record_id if primary_source else None,
        "icp_score": score,
        "segment": campaign.campaign_name,
        "sequence_template_id": assignment.template_id,
        "prepared_at": assignment.prepared_at,
        "exported_at": None,
        "export_id": None,
        "pipeline_version": lead.pipeline_version,
    }
    # 2026-10-09 "opt-in local-evidence export policy" - see
    # include_evidence_level's own docstring above for why this is
    # conditional, not unconditional. Not a REQUIRED_HEADERS entry - an
    # additive extra column, same mechanism assignment.personalization
    # already uses below, so no existing header-validation or CLAUDE.md §16
    # schema change is needed. Lets a human reviewing (or filtering) the
    # sheet instantly tell externally-verified rows apart from
    # locally-assessed ones, rather than cross-referencing email_status/
    # verification_provider by hand.
    if include_evidence_level:
        row["email_evidence_level"] = _evidence_level(lead)
    if assignment.personalization:
        row.update(assignment.personalization)
    return row


def headers_for_row(row: dict) -> list[str]:
    return REQUIRED_HEADERS + [key for key in row if key not in REQUIRED_HEADERS]


def validate_headers(row: dict) -> None:
    missing = [header for header in REQUIRED_HEADERS if header not in row]
    if missing:
        raise MissingRequiredHeaderError(f"row is missing required header(s): {missing}")
