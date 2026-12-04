# CLAUDE.md §12A. Runs after dedup, before verification. When a lead has
# multiple email candidates (from different sources/enrichment), picks the
# single final address that will be verified and, if it passes, exported.
# Deterministic source-priority rule, not "last write wins" — must not
# silently discard a better candidate in favor of a worse one.

from __future__ import annotations

import sqlite3

from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import Lead, LeadSource


def select_final_email(
    lead: Lead,
    lead_sources: list[LeadSource],
    source_priority: list[str] | None = None,
) -> str | None:
    """If the lead already has a normalized email (already the product of
    normalization + dedup's merge-priority rule), it wins outright — no
    reason to reconsider it. Otherwise scans raw per-source payloads for an
    email, breaking ties by `source_priority` order (earlier = preferred);
    sources not listed in source_priority sort last, in whatever order
    they were found. No priority list -> first candidate found wins,
    deterministically by insertion order (never random/unordered)."""
    if lead.email:
        return lead.email

    candidates = [
        (source.source, source.raw_payload.get("email"))
        for source in lead_sources
        if source.raw_payload and source.raw_payload.get("email")
    ]
    if not candidates:
        return None

    if source_priority:
        def rank(item: tuple[str, str]) -> int:
            source_name = item[0]
            return source_priority.index(source_name) if source_name in source_priority else len(source_priority)

        candidates.sort(key=rank)

    return candidates[0][1]


def select_and_store_final_email(
    conn: sqlite3.Connection,
    lead: Lead,
    source_priority: list[str] | None = None,
) -> Lead:
    sources = repository.list_lead_sources(conn, lead.lead_id)
    selected = select_final_email(lead, sources, source_priority)
    if selected != lead.email:
        lead.email = selected
        lead.updated_at = now_iso()
        repository.update_lead(conn, lead)
    return lead
