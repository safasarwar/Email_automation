"""Shared deterministic matching + merge logic used by both dedup passes
(CLAUDE.md §12 "Matching rules (both passes)"). Kept in one place so pass 1
and pass 2 can never silently diverge on what counts as a duplicate.
"""

from __future__ import annotations

import sqlite3

from leadgen.normalization.normalize import merge_field
from leadgen.storage import repository
from leadgen.storage.models import Lead

# Fields eligible for the "new value if valid/non-empty, otherwise existing"
# merge rule (CLAUDE.md §11). Deliberately excludes identity/status/
# bookkeeping fields (lead_id, status, duplicate_of_lead_id, timestamps,
# verification/campaign state) — those are owned by the specific stage that
# sets them, not by a generic field-by-field merge.
_MERGEABLE_FIELDS = (
    "first_name",
    "last_name",
    "email",
    "company_name",
    "company_domain",
    "industry",
    "company_size",
    "country",
    "job_title",
)

# Fields where a later duplicate must NEVER overwrite an existing non-empty
# value, only fill an empty one — because downstream state was already
# derived from the canonical's value and silently rewriting it would destroy
# the provenance that state rests on (`email` anchors verification/export
# identity; `industry` anchors campaign assignment). See
# merge_into_canonical()'s docstring for the two real defects behind this.
_PROVENANCE_PROTECTED_FIELDS = frozenset({"email", "industry"})


def find_duplicate(
    conn: sqlite3.Connection,
    lead: Lead,
    *,
    source: str | None = None,
    source_record_id: str | None = None,
) -> Lead | None:
    """Tries each deterministic rule in order of reliability. Returns the
    existing canonical lead it matches, or None. Never matches a lead
    against itself (relevant once `lead` is already persisted)."""
    if source and source_record_id:
        found = repository.find_lead_by_source_record(conn, source, source_record_id)
        if found and found.lead_id != lead.lead_id:
            return found

    if lead.email:
        found = repository.find_lead_by_email(conn, lead.email)
        if found and found.lead_id != lead.lead_id:
            return found

    if lead.company_domain and lead.first_name and lead.last_name:
        found = repository.find_lead_by_domain_and_name(
            conn, lead.company_domain, lead.first_name, lead.last_name
        )
        if found and found.lead_id != lead.lead_id:
            return found

    return None


def merge_into_canonical(canonical: Lead, incoming: Lead) -> Lead:
    """Applies CLAUDE.md §11's merge rule field-by-field: the incoming
    record's value wins only where it's valid/non-empty and the canonical
    doesn't already have a better one preserved. Mutates and returns
    `canonical`; does not touch `incoming`.

    `industry` is protected the same way `email` is, and for the same
    reason (2026-09-03, found while adding industry-scoped sourcing): once
    sourcing runs one Discover call per canonical industry, the SAME
    company can legitimately be discovered under more than one industry
    scope. Under the generic "newest non-empty wins" rule, the second
    discovery would silently rewrite the canonical's industry — the very
    attribute that produced its existing campaign assignments and exports —
    to whichever scope happened to run last. That is arbitrary (search
    order, not evidence) and destroys the provenance those assignments were
    made on. The canonical's existing non-empty industry is therefore always
    kept; only an EMPTY one is filled in. Multi-campaign qualification is
    unaffected: one canonical industry value still matches every campaign
    whose industry_in contains it, and the losing record itself remains in
    SQLite (status="duplicate") carrying its own industry, so the second
    scope's provenance is preserved rather than lost.

    `email` is handled differently from every other mergeable field: a
    "duplicate" match here can come from the conservative domain+name rule
    (leadgen/dedup/rules.py find_duplicate), not necessarily an exact email
    match — meaning the incoming record may genuinely have a DIFFERENT
    candidate email for what might still be the same real contact. §11's
    generic "newest non-empty wins" rule is correct for filling in a gap
    (canonical had none), but wrong for silently resolving a genuine
    disagreement between two non-empty values — CLAUDE.md §29: "When
    multiple providers disagree, do not silently overwrite valuable
    information." This matters most for email specifically because it is
    the verification/export identity anchor: a live test confirmed the
    previous blind rule could silently overwrite an already-verified,
    already-exported canonical's email the moment any other same-domain,
    same-name duplicate arrived, leaving lead.email != lead.verified_email
    with no visible record of why. The canonical's existing non-empty
    email is therefore always kept; only an EMPTY canonical email is
    filled in from the incoming record. Callers (pre_enrichment.py,
    post_enrichment.py) separately record a processing error when a real
    conflict is discarded this way, so it's visible, never silent."""
    for field_name in _MERGEABLE_FIELDS:
        incoming_value = getattr(incoming, field_name)
        existing_value = getattr(canonical, field_name)
        if field_name in _PROVENANCE_PROTECTED_FIELDS:
            setattr(canonical, field_name, existing_value or incoming_value)
            continue
        setattr(canonical, field_name, merge_field(incoming_value, existing_value))
    return canonical


def email_conflict(canonical: Lead, incoming: Lead) -> bool:
    """True when merge_into_canonical() is about to discard a genuinely
    different, non-empty incoming email in favor of the canonical's
    existing one - the case callers should record for visibility (CLAUDE.md
    §29), not a plain gap-fill (canonical had none) or an exact match."""
    return bool(canonical.email and incoming.email and canonical.email != incoming.email)


def industry_conflict(canonical: Lead, incoming: Lead) -> bool:
    """True when merge_into_canonical() is about to discard a genuinely
    different, non-empty incoming industry in favor of the canonical's
    existing one — e.g. the same company discovered under two different
    industry-scoped searches. Not an error (both scopes can be legitimate);
    it is recorded so the discarded attribution stays visible rather than
    silently vanishing (CLAUDE.md §29)."""
    return bool(canonical.industry and incoming.industry and canonical.industry != incoming.industry)
