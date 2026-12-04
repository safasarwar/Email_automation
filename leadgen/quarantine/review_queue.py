# CLAUDE.md §28. Holds leads that must not be silently processed further:
# genuinely ambiguous/uncertain campaign assignment, suspicious data,
# conflicting enrichment, invalid critical fields, configuration
# mismatches, uncertain dedup matches, provider anomalies.
#
# NOTE: matching multiple campaigns is NOT by itself a reason to
# quarantine — leadgen/campaigns/router.py retains every valid match as a
# separate assignment (CLAUDE.md §3 "CONFIRMED: multi-campaign
# eligibility"). "ambiguous_assignment" remains available here for a
# genuinely uncertain case (e.g. conflicting/contradictory data), not for
# the ordinary case of a lead legitimately matching several campaigns.
#
# Visible and recoverable, never silently discarded.

from __future__ import annotations

import sqlite3

from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import Lead, QuarantineEntry

REASON_CATEGORIES = frozenset(
    {
        "ambiguous_assignment",
        "suspicious_data",
        "conflicting_enrichment",
        "invalid_critical_field",
        "configuration_mismatch",
        "uncertain_deduplication",
        "provider_anomaly",
    }
)


def quarantine_lead(
    conn: sqlite3.Connection,
    lead: Lead,
    *,
    reason_category: str,
    details: str | None = None,
) -> QuarantineEntry:
    if reason_category not in REASON_CATEGORIES:
        raise ValueError(f"unrecognized quarantine reason_category: {reason_category!r}")

    lead.status = "blocked"
    lead.updated_at = now_iso()
    repository.update_lead(conn, lead)

    entry_id = repository.insert_quarantine_entry(
        conn,
        QuarantineEntry(
            lead_id=lead.lead_id,
            reason_category=reason_category,
            details=details,
            created_at=now_iso(),
        ),
    )
    return QuarantineEntry(
        id=entry_id,
        lead_id=lead.lead_id,
        reason_category=reason_category,
        details=details,
        created_at=now_iso(),
    )


def list_open(conn: sqlite3.Connection) -> list[QuarantineEntry]:
    return repository.list_quarantine_entries(conn, resolved=False)


def resolve(conn: sqlite3.Connection, entry_id: int, *, note: str | None = None) -> None:
    repository.resolve_quarantine_entry(conn, entry_id, note)
