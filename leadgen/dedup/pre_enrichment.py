# CLAUDE.md §12, Pass 1. Runs immediately after normalization, before any
# enrichment provider is called. Cheap/local matching only: exact
# normalized email, exact source/provider record ID, exact company domain +
# exact contact identity, conservative exact contact-name/domain match.
#
# Must never make an external call to decide whether a duplicate exists —
# that defeats its purpose, which is to stop an obvious duplicate from
# reaching (and burning quota on) the enrichment stage at all.

from __future__ import annotations

import sqlite3

from leadgen.common import errors as errors_module
from leadgen.common.ids import now_iso
from leadgen.dedup.rules import email_conflict, find_duplicate, industry_conflict, merge_into_canonical
from leadgen.storage import repository
from leadgen.storage.models import Lead


def process(
    conn: sqlite3.Connection,
    lead: Lead,
    *,
    source: str | None = None,
    source_record_id: str | None = None,
) -> tuple[Lead, bool]:
    """`lead` must already be persisted (has a lead_id and exists in the
    leads table). Returns (canonical_lead, was_duplicate). On a duplicate,
    the incoming `lead` row is finalized as terminal (status="duplicate",
    duplicate_of_lead_id set) and never processed independently again
    (CLAUDE.md §12); the pre-existing canonical record is merged and
    returned instead. On no match, `lead` itself is returned unchanged —
    this stage does not advance its status; that's the caller's job."""
    existing = find_duplicate(conn, lead, source=source, source_record_id=source_record_id)

    if existing is None:
        return lead, False

    if email_conflict(existing, lead):
        errors_module.record_error(
            conn, stage="dedup_pre_enrichment", error_type="conflicting_email_kept_existing",
            lead_id=existing.lead_id, retryable=False,
            message=(
                f"incoming duplicate (matched by domain+name) had email {lead.email!r}; "
                f"kept the canonical's existing email {existing.email!r} per CLAUDE.md §29 "
                "- never silently overwritten"
            ),
        )

    if industry_conflict(existing, lead):
        errors_module.record_error(
            conn, stage="dedup_pre_enrichment", error_type="conflicting_industry_kept_existing",
            lead_id=existing.lead_id, retryable=False,
            message=(
                f"incoming duplicate was discovered under industry scope {lead.industry!r}; "
                f"kept the canonical's existing industry {existing.industry!r} - the campaign "
                "assignments/exports already made for this lead rest on it (CLAUDE.md §29)"
            ),
        )

    merged = merge_into_canonical(existing, lead)
    merged.updated_at = now_iso()
    repository.update_lead(conn, merged)

    lead.status = "duplicate"
    lead.duplicate_of_lead_id = merged.lead_id
    lead.updated_at = now_iso()
    repository.update_lead(conn, lead)

    return merged, True
