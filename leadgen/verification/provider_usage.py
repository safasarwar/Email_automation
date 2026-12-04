# Per-provider email-verification usage summary (2026-10-17 "strict email
# verification provider priority" requirement §4). Read-only aggregation
# over data the pipeline ALREADY persists - no new table:
#   - leads.email_verification_chain_json: every attempt, in order, per
#     lead (leadgen/verification/chained_verification.py chain_detail),
#     classified with classify_chain_entry() (also works for entries
#     written before the outcome_class field existed).
#   - apify_paid_budget_calls: estimated/actual cost of BounceVerify calls
#     made through the paid third Apify account (leadgen/common/
#     apify_paid_budget.py). Costs for other providers are not recorded
#     anywhere in this project and are never invented here.
# Note: a lead re-verified later overwrites its chain_json, so this counts
# each lead's MOST RECENT verification attempt only.

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict

from leadgen.verification.chained_verification import classify_chain_entry


def summarize_verification_provider_usage(conn: sqlite3.Connection, since_iso: str) -> dict[str, dict]:
    """{provider_name: {"attempted": n, "<outcome_class>": n, ...,
    "fallback_reasons": {reason: n}}} for leads verified at/after
    `since_iso`, plus BounceVerify's estimated/actual cost from the paid
    Apify ledger when any such calls exist."""
    summary: dict[str, dict] = defaultdict(lambda: {"attempted": 0, "fallback_reasons": Counter()})
    rows = conn.execute(
        "SELECT email_verification_chain_json FROM leads "
        "WHERE email_verification_chain_json IS NOT NULL AND email_verified_at >= ?",
        (since_iso,),
    ).fetchall()
    for (chain_json,) in rows:
        try:
            chain = json.loads(chain_json)
        except (TypeError, ValueError):
            continue
        for entry in chain if isinstance(chain, list) else []:
            if not isinstance(entry, dict) or not entry.get("provider"):
                continue
            stats = summary[entry["provider"]]
            outcome = entry.get("outcome_class") or classify_chain_entry(entry)
            stats["attempted"] += 1
            stats[outcome] = stats.get(outcome, 0) + 1
            if outcome not in ("definitive",) and entry.get("reason"):
                stats["fallback_reasons"][entry["reason"]] += 1

    cost = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(estimated_cost_usd), 0), SUM(actual_cost_usd) "
        "FROM apify_paid_budget_calls WHERE task = 'bounceverify_email_verification' "
        "AND status != 'blocked' AND created_at >= ?",
        (since_iso,),
    ).fetchone()
    if cost and cost[0]:
        stats = summary["bounceverify_email_verification"]
        stats["paid_account_calls"] = cost[0]
        stats["estimated_cost_usd"] = round(cost[1], 6)
        stats["actual_cost_usd"] = round(cost[2], 6) if cost[2] is not None else None

    return {name: {**stats, "fallback_reasons": dict(stats["fallback_reasons"])} for name, stats in summary.items()}
