# CLAUDE.md §12, Pass 2. Runs after enrichment, using the richer
# domain/identity fields enrichment produced. Catches duplicates that
# pre_enrichment.py's cheaper pass could not see — two records that only
# turn out to be the same person/company once enrichment fills in the
# missing link. Same deterministic-only matching rules as Pass 1; still no
# aggressive fuzzy matching.
#
# Both passes are required — this one does not replace pre_enrichment.py,
# it catches what that pass structurally cannot.
#
# On a match, merges per CLAUDE.md §11's rule (new value if valid/non-empty,
# otherwise existing) into one canonical row; the losing record's status
# becomes `duplicate` with duplicate_of_lead_id set to the canonical
# lead_id, and it is never processed independently again (CLAUDE.md §12
# "Post-merge consistency"). Immediately after any merge, re-runs
# leadgen/campaigns/eligibility.py against the canonical record's merged
# fields before the pipeline proceeds to email selection/verification/
# authoritative routing — those stages must never see a stale pre-merge
# candidate set or stale pre-merge field values from either input record.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.eligibility import compute_and_store_candidates
from leadgen.campaigns.schema import Campaign
from leadgen.common import errors as errors_module
from leadgen.common.ids import now_iso
from leadgen.dedup.rules import email_conflict, find_duplicate, industry_conflict, merge_into_canonical
from leadgen.storage import repository
from leadgen.storage.models import Lead


def process(
    conn: sqlite3.Connection,
    lead: Lead,
    campaigns: list[Campaign],
    *,
    source: str | None = None,
    source_record_id: str | None = None,
    run_id: str | None = None,
) -> tuple[Lead, bool]:
    """Same matching rules as pre_enrichment.process(), run again now that
    enrichment has filled in richer fields. On a duplicate found here (missed
    by pass 1), merges into the canonical record and — because the merge may
    have changed fields eligibility.py's Phase 1 depended on — immediately
    recomputes and persists the canonical record's candidate_campaign_ids
    (CLAUDE.md §12 "Post-merge consistency"). This recompute always runs on
    a merge; it is cheap/local (same as Phase 1 itself), so there's no cost
    reason to skip it, and skipping it risks scoring/routing the canonical
    record against a stale pre-merge candidate set."""
    existing = find_duplicate(conn, lead, source=source, source_record_id=source_record_id)

    if existing is None:
        return lead, False

    if email_conflict(existing, lead):
        errors_module.record_error(
            conn, stage="dedup_post_enrichment", error_type="conflicting_email_kept_existing",
            lead_id=existing.lead_id, run_id=run_id, retryable=False,
            message=(
                f"incoming duplicate (matched by domain+name) had email {lead.email!r}; "
                f"kept the canonical's existing email {existing.email!r} per CLAUDE.md §29 "
                "- never silently overwritten"
            ),
        )

    if industry_conflict(existing, lead):
        errors_module.record_error(
            conn, stage="dedup_post_enrichment", error_type="conflicting_industry_kept_existing",
            lead_id=existing.lead_id, run_id=run_id, retryable=False,
            message=(
                f"incoming duplicate was discovered under industry scope {lead.industry!r}; "
                f"kept the canonical's existing industry {existing.industry!r} - the campaign "
                "assignments/exports already made for this lead rest on it (CLAUDE.md §29)"
            ),
        )

    merged = merge_into_canonical(existing, lead)
    merged = compute_and_store_candidates(conn, merged, campaigns, run_id=run_id)

    lead.status = "duplicate"
    lead.duplicate_of_lead_id = merged.lead_id
    lead.updated_at = now_iso()
    repository.update_lead(conn, lead)

    return merged, True

