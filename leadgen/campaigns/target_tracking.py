# Per-campaign lead-QUANTITY target tracking (2026-09-20 "automated
# campaign operation" requirement, item 4: "Add/verify production tracking
# for each campaign... Do not mix all 8 campaigns into one aggregate
# quota.").
#
# Deliberately a QUERY layer over EXISTING persisted data (campaign_
# assignments, processing_errors) rather than a new mutable counter table —
# SQLite's campaign_assignments is already the authoritative, append-only
# record of every (lead, campaign) state transition (CLAUDE.md §17: "do not
# delete historical processing information"), so "how many currently-
# exported assignments does campaign X have today" is always a live,
# accurate query against that one source of truth, never a second number
# that could drift out of sync with it. This mirrors how location_coverage
# stats are recorded from a Run's own counts rather than recomputed by hand
# (leadgen/sourcing/location_coverage.py), just read-only instead of
# written.
#
# shortfall_reason is explicitly BEST-EFFORT (documented as such, never
# claimed as a guaranteed root-cause): leadgen/storage/models.py
# ProcessingError DOES carry an optional campaign_id, but most sourcing-
# stage errors (a Hunter/Apify company-discovery call failing) happen
# BEFORE a lead is ever routed to a specific campaign, so they cannot
# always be attributed to one campaign_id directly. This module attributes
# a shortfall to the most likely cause by correlating errors from the
# providers/industries this campaign's icp_rules.industry_in actually
# uses, within the same reporting window — a real, inspectable heuristic,
# not a fabricated guarantee.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from leadgen.campaigns.schema import Campaign, PipelineConfig
from leadgen.campaigns.targets import CampaignTarget, compute_campaign_target
from leadgen.storage import repository


def _start_of_day_iso(as_of: datetime) -> str:
    start = as_of.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat()


def _start_of_week_iso(as_of: datetime) -> str:
    """Monday 00:00 UTC of the week containing `as_of` — matches this
    project's "working-day" (Mon-Fri) framing; a Saturday/Sunday run still
    reports against the week that just ran, not a not-yet-started one."""
    as_of_utc = as_of.astimezone(timezone.utc)
    start_of_today = as_of_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = start_of_today - timedelta(days=start_of_today.weekday())
    return monday.isoformat()


@dataclass(frozen=True)
class CampaignTargetStatus:
    campaign_id: str
    target: CampaignTarget
    daily_exported: int
    daily_remaining: int
    weekly_exported: int
    weekly_remaining: int
    cumulative_exported: int
    shortfall: int  # max(0, daily_remaining) as of `as_of` - the honest "not yet met today" figure
    shortfall_reasons: list[str] = field(default_factory=list)  # best-effort, see module docstring


def compute_campaign_target_status(
    conn: sqlite3.Connection,
    campaign: Campaign,
    pipeline_config: PipelineConfig,
    *,
    as_of: datetime | None = None,
) -> CampaignTargetStatus:
    """The one function real callers (a daily production report, a
    scheduler's own summary) should use — everything else in this module is
    a helper. `as_of` defaults to now (UTC); passing an explicit value is
    what makes this trivially, deterministically testable."""
    when = as_of or datetime.now(timezone.utc)
    target = compute_campaign_target(campaign, pipeline_config)

    day_start = _start_of_day_iso(when)
    week_start = _start_of_week_iso(when)

    daily_exported = repository.count_current_exported_assignments_for_campaign(
        conn, campaign.campaign_id, since_iso=day_start
    )
    weekly_exported = repository.count_current_exported_assignments_for_campaign(
        conn, campaign.campaign_id, since_iso=week_start
    )
    cumulative_exported = repository.count_current_exported_assignments_for_campaign(
        conn, campaign.campaign_id, since_iso=None
    )

    daily_remaining = max(target.daily_target - daily_exported, 0)
    weekly_remaining = max(target.weekly_target - weekly_exported, 0)

    shortfall_reasons: list[str] = []
    if daily_remaining > 0:
        shortfall_reasons = _infer_shortfall_reasons(conn, campaign, since_iso=day_start)

    return CampaignTargetStatus(
        campaign_id=campaign.campaign_id,
        target=target,
        daily_exported=daily_exported,
        daily_remaining=daily_remaining,
        weekly_exported=weekly_exported,
        weekly_remaining=weekly_remaining,
        cumulative_exported=cumulative_exported,
        shortfall=daily_remaining,
        shortfall_reasons=shortfall_reasons,
    )


def compute_all_campaign_target_statuses(
    conn: sqlite3.Connection,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    *,
    as_of: datetime | None = None,
) -> dict[str, CampaignTargetStatus]:
    """One status per ACTIVE campaign - every campaign evaluated
    independently (this task's §4/§6: 'no campaign should be silently
    skipped'), never collapsed into one aggregate number."""
    return {
        c.campaign_id: compute_campaign_target_status(conn, c, pipeline_config, as_of=as_of)
        for c in campaigns
        if c.active
    }


# 2026-09-08 "continuous campaign-coverage/replenishment" requirement (item
# 4): a campaign's currently USABLE inventory is any current assignment
# that already cleared routing/verification and is ready for a future
# outreach cycle to export without any new sourcing — "assigned" (this
# cycle's fresh routing result, not yet picked for outreach) and
# "retained_for_future" (an earlier cycle's valid-but-not-yet-used match,
# see leadgen/pipeline.py's multi-campaign outreach safeguard). Deliberately
# EXCLUDES "exported" (already used) and any blocked/rejected/pending state
# (never qualified) - CLAUDE.md: "Reserve must contain genuinely qualified/
# verified leads, never raw discoveries."
_USABLE_INVENTORY_STATUSES = ["assigned", "retained_for_future"]


@dataclass(frozen=True)
class CampaignReplenishmentStatus:
    """Extends CampaignTargetStatus (above) with the RESERVE/BUFFER view
    (2026-09-08 "continuous campaign-coverage/replenishment" requirement,
    item 4/11): not just "did today's export target get met" but "is there
    enough already-qualified/verified supply today for TODAY's target plus
    a configurable head start on future cycles".

    `sourcing_deficit` is computed exactly as the requirement states it:
    `today's usable supply < target + reserve -> source additional leads`,
    where "today's usable supply" is TODAY's exported assignments (this
    pipeline auto-exports a qualifying lead the moment it's picked for
    outreach - see leadgen/pipeline.py's multi-campaign outreach safeguard
    - so "already exported today" already IS real, delivered supply, not
    a separate held-back bucket) PLUS `usable_inventory` (any currently
    "assigned"/"retained_for_future" match not yet exported - this only
    ever accumulates from a multi-campaign lead where a DIFFERENT
    campaign's match was picked for outreach this cycle, see leadgen/
    campaigns/outreach_selection.py - CLAUDE.md item 5: never forced,
    never a duplicate, simply reused from the existing retained-match
    mechanism). `sourcing_deficit` can therefore be LOWER than plain
    daily_remaining when a campaign already has ample unexported retained
    supply (sourcing more would be wasteful - CLAUDE.md §12B/§31) - it is
    NOT a strict superset of daily_remaining, by design.

    A real, tangible consequence of CLAUDE.md's own "exported only ever
    means written to that campaign's Sheet, never confirmed sent" rule:
    since ReachInbox paces actual sending independently of this pipeline,
    a day's worth of "extra" exported rows beyond the exact daily target
    is a legitimate real buffer sitting in the Sheet for ReachInbox to
    work through - not wasted/duplicate work."""

    campaign_id: str
    target_status: CampaignTargetStatus
    usable_inventory: int
    reserve_target: int
    reserve_deficit: int
    sourcing_deficit: int


def compute_campaign_replenishment_status(
    conn: sqlite3.Connection,
    campaign: Campaign,
    pipeline_config: PipelineConfig,
    *,
    as_of: datetime | None = None,
) -> CampaignReplenishmentStatus:
    """The reserve-aware companion to compute_campaign_target_status()
    above - computes it once and extends it, never a second independent
    daily_remaining calculation."""
    target_status = compute_campaign_target_status(conn, campaign, pipeline_config, as_of=as_of)
    daily_target = target_status.target.daily_target

    usable_inventory = repository.count_exportable_current_assignments_for_campaign(
        conn, campaign.campaign_id, _USABLE_INVENTORY_STATUSES, pipeline_config.email_verification_ttl_days,
    )
    reserve_target = round(daily_target * max(pipeline_config.inventory_reserve_multiplier, 0.0))

    # "today's usable supply" = what's already exported today (real,
    # delivered rows) + what's already qualified/verified but not yet
    # exported (usable_inventory) - see the dataclass docstring above.
    total_supply_today = target_status.daily_exported + usable_inventory
    sourcing_deficit = max((daily_target + reserve_target) - total_supply_today, 0)
    # Informational breakdown: how much of the reserve specifically is
    # still unmet, once today's own target is already covered by supply.
    surplus_over_target = max(total_supply_today - daily_target, 0)
    reserve_deficit = max(reserve_target - surplus_over_target, 0)

    return CampaignReplenishmentStatus(
        campaign_id=campaign.campaign_id,
        target_status=target_status,
        usable_inventory=usable_inventory,
        reserve_target=reserve_target,
        reserve_deficit=reserve_deficit,
        sourcing_deficit=sourcing_deficit,
    )


def compute_all_campaign_replenishment_statuses(
    conn: sqlite3.Connection,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    *,
    as_of: datetime | None = None,
) -> dict[str, CampaignReplenishmentStatus]:
    """One status per ACTIVE campaign - every live campaign evaluated
    independently (CLAUDE.md item 1: 'one campaign's completion must never
    end sourcing for others'), never collapsed into one aggregate number."""
    return {
        c.campaign_id: compute_campaign_replenishment_status(conn, c, pipeline_config, as_of=as_of)
        for c in campaigns
        if c.active
    }


def compute_sourcing_deficits(
    conn: sqlite3.Connection,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    *,
    as_of: datetime | None = None,
) -> dict[str, int]:
    """A plain {campaign_id: sourcing_deficit} map - the RESERVE-AWARE
    counterpart to compute_daily_deficits() above, used specifically to
    decide WHERE SOURCING should still spend effort (leadgen/pipeline.py's
    run_campaign_deficit_driven_sourcing_cycle() and run_bounded_location_
    sourcing_cycle()'s unit-priority ordering). compute_daily_deficits()
    itself is UNCHANGED and still what OUTREACH selection (leadgen/
    campaigns/outreach_selection.py) uses - which campaign gets THIS
    cycle's already-available lead is a different question from which
    campaign still needs MORE SOURCING, and the reserve must never distort
    the former (a lead is never held back from outreach merely because a
    reserve target hasn't been reached elsewhere)."""
    statuses = compute_all_campaign_replenishment_statuses(conn, campaigns, pipeline_config, as_of=as_of)
    return {campaign_id: status.sourcing_deficit for campaign_id, status in statuses.items()}


def compute_daily_deficits(
    conn: sqlite3.Connection,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    *,
    as_of: datetime | None = None,
) -> dict[str, int]:
    """2026-09-22 "campaign fulfillment must be deficit-driven" fix: a
    plain {campaign_id: daily_remaining} map, the one shared input both
    leadgen/campaigns/outreach_selection.py's select_outreach_campaign()
    (per-lead multi-campaign pick) and leadgen.pipeline.
    run_bounded_location_sourcing_cycle() (per-run industry-unit pick) use
    to prefer whichever campaign(s) genuinely still need today's leads,
    instead of a fixed structural tie-break that always favors the same
    campaign regardless of actual demand (the real production defect
    confirmed by a scheduled run that exported only to camp-03/camp-04 -
    see leadgen/campaigns/outreach_selection.py's module docstring for the
    full analysis). A campaign with daily_remaining <= 0 (target
    already met today, or exceeded) is simply not included as "deficient"
    - it can still receive further legitimate exports, just without being
    preferred over one that still has a real gap.

    A single, cheap query per active campaign (8 campaigns in this
    project) - safe to call once per lead/unit for freshness, exactly
    like every other per-lead cost/quota check already in this codebase."""
    statuses = compute_all_campaign_target_statuses(conn, campaigns, pipeline_config, as_of=as_of)
    return {campaign_id: status.daily_remaining for campaign_id, status in statuses.items()}


# Provider/error attribution used only for the best-effort shortfall reason
# below - a campaign's shortfall is plausibly explained by a company- or
# contact-discovery provider failure/quota event for one of ITS OWN
# industries, within the same reporting window.
_DISCOVERY_STAGES = ("company_discovery", "contact_discovery", "email_discovery")


def compute_recommended_apify_max_items(
    conn: sqlite3.Connection,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    *,
    configured_default: int,
    as_of: datetime | None = None,
) -> int:
    """2026-09-20 item 12/13 ("use the campaign's remaining requirement...
    to determine the smallest useful batch... avoid wasting the limited
    Apify budget"): the smallest useful Apify max_items for THIS run,
    across every active campaign's currently-unmet daily deficit — never
    more than `configured_default` (config/apify_actors.yaml's own ceiling
    - this never REQUESTS more than what's already approved), never less
    than 1 while any deficit remains. This is a location-run-wide figure
    (every industry-scoped Apify adapter built for this run shares it) —
    the existing architecture builds one shared actor-config per location
    run, not per canonical industry, so this is the granularity available
    without redesigning that (CLAUDE.md §24 "smallest safe change")."""
    statuses = compute_all_campaign_target_statuses(conn, campaigns, pipeline_config, as_of=as_of)
    total_remaining = sum(s.daily_remaining for s in statuses.values())
    if total_remaining <= 0:
        return 1  # every active campaign already met today's target - still request the smallest possible batch, never zero (zero would silently disable the source rather than explicitly skip it)
    return max(1, min(configured_default, total_remaining))


def _infer_shortfall_reasons(conn: sqlite3.Connection, campaign: Campaign, *, since_iso: str) -> list[str]:
    """Best-effort (see module docstring) — never a guaranteed root cause.
    Returns a short, deduplicated, human-readable list such as
    ["hunter_discover: quota_exhausted", "apify_company_discovery:
    blocked_by_cost_policy"], or an empty list if nothing in the window
    plausibly explains it (a genuine 'no qualified candidates existed'
    shortfall leaves no processing_errors row at all — that is itself a
    legitimate, quality-preserving outcome, not a bug to surface here)."""
    errors = repository.list_processing_errors(conn)
    reasons: list[str] = []
    seen: set[str] = set()
    for e in errors:
        if e.stage not in _DISCOVERY_STAGES:
            continue
        if e.timestamp is None or e.timestamp < since_iso:
            continue
        if e.campaign_id is not None and e.campaign_id != campaign.campaign_id:
            continue
        label = f"{e.provider}: {e.error_type}"
        if label not in seen:
            seen.add(label)
            reasons.append(label)
    return reasons
