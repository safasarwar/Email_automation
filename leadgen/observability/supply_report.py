# Per-campaign daily lead-supply report (2026-10-23, reworked 2026-10-24).
# Read-only: never writes, never calls a provider. Used by
# scripts/run_daily_lead_supply.py at the end of every daily run.
#
# Every number answers ONE question and none is folded into another:
#   target_today                - configured daily target
#   exported_today_confirmed    - rows written today (UTC day) WITH a
#                                 Google Sheets row reference - the ONLY
#                                 number that can ever make a campaign "met"
#   remaining_target_gap        - target_today - exported_today_confirmed
#                                 (waiting leads never reduce it)
#   waiting_eligible            - verified, exportable matches held for the
#                                 next daily cycle (one campaign per lead per
#                                 day); `waiting_shared_with_other_campaigns`
#                                 says how many of those SAME leads are also
#                                 waiting for another campaign
#   requiring_verification      - leads blocked only by a temporary
#                                 verification failure that today's routing
#                                 rules would accept for this campaign
#   discovered_not_qualified    - leads looked at for this campaign today and
#                                 rejected by routing (reasons broken down)
#   sourcing_need               - target + reserve still to source after
#                                 confirmed exports and waiting supply
#   next_actions                - what the next daily run will try for it
# Global (not per campaign): distinct-lead totals across campaigns, provider
# conditions, and the paid-budget position.

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

import leadgen.campaigns.target_tracking as target_tracking
from leadgen.campaigns.schema import Campaign, PipelineConfig
from leadgen.storage import repository

_WAITING_STATUSES = ("assigned", "retained_for_future")


@dataclass
class CampaignSupplyStatus:
    campaign_id: str
    domain: str
    target_today: int
    exported_today_confirmed: int
    remaining_target_gap: int
    waiting_eligible: int
    waiting_shared_with_other_campaigns: int
    requiring_verification: int
    discovered_not_qualified: dict[str, int] = field(default_factory=dict)
    sourcing_need: int = 0
    export_failures: int = 0
    status: str = ""
    detail: str = ""
    next_actions: list[str] = field(default_factory=list)


@dataclass
class SupplyReport:
    campaigns: list[CampaignSupplyStatus]
    distinct_waiting_leads: int
    distinct_leads_requiring_verification: int
    provider_conditions: dict[str, int]
    paid_budget: dict


def _confirmed_exports(conn: sqlite3.Connection, campaign_id: str, since_iso: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM export_records WHERE campaign_id = ? AND status = 'exported' "
        "AND exported_at >= ? AND sheet_row_ref IS NOT NULL AND sheet_row_ref != ''",
        (campaign_id, since_iso),
    ).fetchone()
    return int(row["n"])


def _waiting_lead_ids(conn: sqlite3.Connection, campaign_id: str, ttl_days: int) -> set[str]:
    """Same rule as repository.count_exportable_current_assignments_for_
    campaign(): latest pair status waiting AND the lead exportable now."""
    from leadgen.verification.email_verify import needs_verification

    rows = conn.execute(
        """
        SELECT ca.lead_id FROM campaign_assignments ca
        INNER JOIN (SELECT lead_id, campaign_id, MAX(id) AS max_id FROM campaign_assignments
                    WHERE campaign_id = ? GROUP BY lead_id, campaign_id) latest ON ca.id = latest.max_id
        WHERE ca.assignment_status IN (?, ?)
        """,
        (campaign_id, *_WAITING_STATUSES),
    ).fetchall()
    ids = set()
    for row in rows:
        lead = repository.get_lead(conn, row["lead_id"])
        if (lead is not None and not lead.suppressed and lead.email_verification_status == "verified"
                and not needs_verification(lead, ttl_days)
                and not repository.has_open_quarantine_entry(conn, lead.lead_id)
                and not repository._contacted_by_other_campaign(conn, lead, campaign_id)):
            # 2026-11-16: a pair the global cross-campaign restriction would
            # reject is not waiting supply either.
            # 2026-11-02: a lead under manual review is refused by export
            # selection, so it is never reported as waiting supply either.
            ids.add(lead.lead_id)
    return ids


def _verification_lead_ids(conn: sqlite3.Connection, campaign: Campaign, pipeline_config: PipelineConfig) -> set[str]:
    """Stuck on a TEMPORARY verification failure AND accepted by today's
    routing rules for this campaign - real supply waiting on a verifier."""
    from leadgen.campaigns.router import passes_current_routing_rules
    from leadgen.pipeline import is_temporarily_unverified

    ids = set()
    for row in conn.execute(
        "SELECT lead_id FROM leads WHERE suppressed = 0 AND status = 'normalized' "
        "AND email_verification_status IN ('unknown', 'verification_failed') AND candidate_campaign_ids_json LIKE ?",
        (f'%"{campaign.campaign_id}"%',),
    ):
        lead = repository.get_lead(conn, row["lead_id"])
        if lead is not None and is_temporarily_unverified(lead) and passes_current_routing_rules(
            lead, campaign, repository.list_lead_sources(conn, lead.lead_id), pipeline_config.title_tier_weights,
        ):
            ids.add(lead.lead_id)
    return ids


def _not_qualified_today(conn: sqlite3.Connection, campaign_id: str, since_iso: str) -> dict[str, int]:
    """Distinct leads rejected by routing for this campaign since
    `since_iso`, by reason (latest rejection per lead)."""
    reasons: dict[str, str] = {}
    for row in conn.execute(
        "SELECT lead_id, score_breakdown_json FROM campaign_assignments WHERE campaign_id = ? "
        "AND assignment_status = 'rejected' AND created_at >= ? ORDER BY id",
        (campaign_id, since_iso),
    ):
        try:
            breakdown = json.loads(row["score_breakdown_json"] or "{}")
        except ValueError:
            breakdown = {}
        reasons[row["lead_id"]] = str(
            breakdown.get("rejected_reason") or breakdown.get("reason")
            or ("excluded_by_rule" if breakdown.get("exclusion_reason") else "below_minimum_score")
        )
    return dict(Counter(reasons.values()))


def provider_conditions(conn: sqlite3.Connection, since_iso: str) -> dict[str, int]:
    """{"provider: condition": count} for every provider error since
    `since_iso` (outages, quotas, cost/budget refusals) - kept apart from
    genuine zero-result searches, which are not errors."""
    return {
        f"{row['provider']}: {row['error_type']}": int(row["n"])
        for row in conn.execute(
            "SELECT provider, error_type, COUNT(*) AS n FROM processing_errors "
            "WHERE timestamp >= ? AND provider IS NOT NULL GROUP BY provider, error_type ORDER BY n DESC",
            (since_iso,),
        )
    }


def paid_budget_position(conn: sqlite3.Connection, cost_policy, day_start: str) -> dict:
    """Account-3 (paid Apify) position for today from the local ledger,
    against the configured daily cap - informational; the budget breaker
    itself (leadgen/common/apify_paid_budget.py) is what enforces it."""
    row = conn.execute(
        "SELECT COUNT(*) AS n, ROUND(SUM(COALESCE(actual_cost_usd, estimated_cost_usd)), 2) AS usd "
        "FROM apify_paid_budget_calls WHERE created_at >= ? AND status != 'blocked'", (day_start,),
    ).fetchone()
    budget = None
    if cost_policy is not None:
        budget = (getattr(cost_policy, "apify_paid_budgets", {}) or {}).get("token_3")
    return {
        "calls_today": int(row["n"] or 0),
        "estimated_spend_today_usd": float(row["usd"] or 0.0),
        "daily_cap_usd": getattr(budget, "daily_spend_limit_usd", None),
        "per_run_call_cap": getattr(budget, "max_actor_runs_per_workflow", None),
    }


def _next_location_for(conn: sqlite3.Connection, campaign: Campaign) -> str | None:
    industries = list(campaign.icp_rules.industry_in or [])
    if not industries:
        return None
    placeholders = ", ".join("?" for _ in industries)
    qualified = repository.location_qualified_yield(conn)
    rows = conn.execute(
        f"SELECT l.id, l.state, l.city_or_area, l.sequence_index, COUNT(*) AS n FROM location_industry_units u "
        f"JOIN location_coverage l ON l.id = u.location_coverage_id WHERE u.status = 'pending' "
        f"AND u.canonical_industry IN ({placeholders}) GROUP BY l.id",
        industries,
    ).fetchall()
    if not rows:
        return None
    best = min(rows, key=lambda r: (0 if qualified.get(r["id"], 0) > 0 else 1, r["sequence_index"] or 0))
    return f"{best['state']}/{best['city_or_area']} ({best['n']} pending unit(s) for its industries)"


def _next_term_for(conn: sqlite3.Connection, campaign: Campaign) -> str | None:
    if not campaign.leadsfinder_keywords:
        return None
    from pathlib import Path

    from leadgen.sourcing.keyword_variations import generate_query_variations, load_keyword_discovery_config

    config = load_keyword_discovery_config(Path(__file__).resolve().parents[2] / "config" / "keyword_discovery.yaml")
    terms = [v.term for v in generate_query_variations(campaign.leadsfinder_keywords.company_keyword_includes or [],
                                                       config)]
    row = repository.next_query_term(conn, campaign.campaign_id, terms)
    return None if row is None else row["term"]


def build_supply_report(
    conn: sqlite3.Connection,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    *,
    run_started_at: str,
    cost_policy=None,
) -> SupplyReport:
    statuses = target_tracking.compute_all_campaign_replenishment_statuses(conn, campaigns, pipeline_config)
    day_start = target_tracking._start_of_day_iso(datetime.now(timezone.utc))
    ttl = pipeline_config.email_verification_ttl_days
    active = [c for c in campaigns if c.active]
    waiting = {c.campaign_id: _waiting_lead_ids(conn, c.campaign_id, ttl) for c in active}
    verifying = {c.campaign_id: _verification_lead_ids(conn, c, pipeline_config) for c in active}
    conditions = provider_conditions(conn, day_start)

    out: list[CampaignSupplyStatus] = []
    for c in active:
        rs = statuses[c.campaign_id]
        target = rs.target_status.target.daily_target
        exported = _confirmed_exports(conn, c.campaign_id, day_start)
        others = set().union(*(ids for cid, ids in waiting.items() if cid != c.campaign_id))
        s = CampaignSupplyStatus(
            campaign_id=c.campaign_id, domain=c.domain, target_today=target,
            exported_today_confirmed=exported, remaining_target_gap=max(target - exported, 0),
            waiting_eligible=len(waiting[c.campaign_id]),
            waiting_shared_with_other_campaigns=len(waiting[c.campaign_id] & others),
            requiring_verification=len(verifying[c.campaign_id]),
            discovered_not_qualified=_not_qualified_today(conn, c.campaign_id, day_start),
            sourcing_need=rs.sourcing_deficit,
            export_failures=int(conn.execute(
                "SELECT COUNT(*) AS n FROM export_records WHERE campaign_id = ? "
                "AND status IN ('export_failed', 'export_pending')", (c.campaign_id,)).fetchone()["n"]),
        )
        if s.remaining_target_gap == 0:
            s.status, s.detail = "target_met", f"{exported} confirmed Sheet exports today >= target {target}"
        elif s.export_failures:
            s.status, s.detail = "export_failed", f"{s.export_failures} export(s) awaiting the automatic retry"
        elif s.waiting_eligible >= s.remaining_target_gap:
            s.status = "gap_covered_by_waiting_leads_next_cycle"
            s.detail = (f"{s.waiting_eligible} waiting match(es) can close the {s.remaining_target_gap}-lead gap in "
                        "the next daily cycle - not exported yet, so NOT counted as met")
        elif s.waiting_eligible or s.requiring_verification:
            s.status = "partial_supply_waiting"
            s.detail = (f"{s.waiting_eligible} waiting + {s.requiring_verification} awaiting verification "
                        f"vs a {s.remaining_target_gap}-lead gap")
        elif s.discovered_not_qualified:
            s.status = "found_but_not_qualified"
            s.detail = ", ".join(f"{k} x{v}" for k, v in sorted(s.discovered_not_qualified.items()))
        else:
            s.status = "no_new_supply"
            s.detail = ", ".join(f"{k} x{v}" for k, v in list(conditions.items())[:5]) or "no provider errors today"

        if s.waiting_eligible:
            s.next_actions.append(f"next outreach cycle: export up to {min(s.waiting_eligible, max(s.remaining_target_gap, 1))} waiting match(es)")
        if s.requiring_verification:
            s.next_actions.append(f"free re-verification of {s.requiring_verification} stuck lead(s)")
        if s.sourcing_need > 0:
            location = _next_location_for(conn, c)
            if location:
                s.next_actions.append(f"location walk: {location}")
            term = _next_term_for(conn, c)
            if term:
                s.next_actions.append(f"keyword query: {term!r}")
            if not location and not term:
                s.next_actions.append("no pending location unit or untried query left for its industries")
        out.append(s)

    return SupplyReport(
        campaigns=out,
        distinct_waiting_leads=len(set().union(*waiting.values())) if waiting else 0,
        distinct_leads_requiring_verification=len(set().union(*verifying.values())) if verifying else 0,
        provider_conditions=conditions,
        paid_budget=paid_budget_position(conn, cost_policy, day_start),
    )
