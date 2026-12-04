# 2026-10-09 "report separate counts for locally plausible, invalid,
# disposable, role-based, inconclusive, and externally verified leads" - a
# small, READ-ONLY reporting helper, deliberately NOT a leadgen/pipeline.py
# RunCounters change (that is a broader, higher-risk surface for a pure
# reporting need). Every count below is reconstructed directly from
# already-persisted Lead fields (email_verification_status plus the
# existing email_verification_chain log leadgen/verification/email_verify.py
# already writes for every lead) - the same kind of ad-hoc diagnostic query
# used throughout this project's own operational reporting. Makes no
# provider call of any kind; not wired into any pipeline stage - call it on
# demand (a script, a REPL, a scheduled report).

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class VerificationOutcomeSummary:
    verified: int = 0
    locally_plausible: int = 0
    invalid: int = 0
    disposable: int = 0
    role_based: int = 0
    inconclusive: int = 0  # covers inconclusive / inconclusive_dns_timeout / inconclusive_resolver_unavailable
    other_unknown: int = 0  # status=unknown but no local_conservative_check chain entry found
    total: int = 0


_LOCALLY_PLAUSIBLE_RAW = {"locally_plausible"}
_INCONCLUSIVE_RAW = {"inconclusive", "inconclusive_dns_timeout", "inconclusive_resolver_unavailable"}


def _local_check_raw_status(chain_json: str | None) -> str | None:
    """Pulls the local_conservative_check step's raw_status out of a lead's
    persisted email_verification_chain_json, if present. Returns None if
    the column is empty/unparseable or no such step was ever recorded
    (e.g. the lead never reached verification at all)."""
    if not chain_json:
        return None
    try:
        chain = json.loads(chain_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(chain, list):
        return None
    for entry in chain:
        if isinstance(entry, dict) and entry.get("provider") == "local_conservative_check":
            return entry.get("raw_status")
    return None


def summarize_verification_outcomes(
    conn: sqlite3.Connection, *, provider_name: str = "verification_fallback_chain", since: str | None = None,
) -> VerificationOutcomeSummary:
    """Counts leads by their CURRENT persisted verification outcome,
    distinguishing the local-check-specific sub-statuses (locally_plausible
    vs the various inconclusive_* reasons, 2026-10-09) that live inside the
    existing email_verification_chain log - never consulted for any gate
    decision elsewhere (leadgen/export/final_validation.py only ever reads
    email_verification_status), purely for human/report visibility
    (CLAUDE.md §18: "produce a concise, inspectable summary").

    `since` (optional, an ISO timestamp) scopes to leads last touched at or
    after that time - e.g. a specific run window."""
    query = "SELECT email_verification_status, email_verification_chain_json FROM leads WHERE email_verification_provider = ?"
    params: list = [provider_name]
    if since is not None:
        query += " AND updated_at >= ?"
        params.append(since)
    rows = conn.execute(query, params).fetchall()

    counts = {
        "verified": 0, "locally_plausible": 0, "invalid": 0, "disposable": 0,
        "role_based": 0, "inconclusive": 0, "other_unknown": 0,
    }
    for status, chain_json in rows:
        if status == "verified":
            counts["verified"] += 1
        elif status == "invalid":
            counts["invalid"] += 1
        elif status == "disposable":
            counts["disposable"] += 1
        elif status == "role_based":
            counts["role_based"] += 1
        elif status == "unknown":
            raw = _local_check_raw_status(chain_json)
            if raw in _LOCALLY_PLAUSIBLE_RAW:
                counts["locally_plausible"] += 1
            elif raw in _INCONCLUSIVE_RAW:
                counts["inconclusive"] += 1
            else:
                counts["other_unknown"] += 1
        else:
            counts["other_unknown"] += 1

    return VerificationOutcomeSummary(**counts, total=len(rows))
