# Multi-campaign outreach safeguard (2026-09-02, refined 2026-09-02
# follow-up). Separates three concepts that CLAUDE.md §3 previously
# conflated into one:
#
#   1. Campaign QUALIFICATION - which campaigns does this lead legitimately
#      match? Decided entirely by leadgen/campaigns/router.py (Phase 3/4),
#      UNCHANGED by this module. Every valid match still gets its own
#      "assigned" campaign_assignments row, still never collapsed to one by
#      priority or any other tie-break — that confirmed rule stands exactly
#      as before.
#   2. CURRENT OUTREACH SELECTION - of the lead's currently valid matches,
#      which ONE should actually be prepared and exported THIS cycle. This
#      module's job.
#   3. FUTURE REUSE - the matches NOT selected this cycle are never
#      deleted, never rejected, and never require manual review/quarantine.
#      They are marked "retained_for_future" (a normal, expected state, not
#      an error) and stay eligible for a LATER, automatic outreach cycle
#      (leadgen/pipeline.py's run_outreach_cycle()) to pick up — without
#      re-sourcing, re-enriching, or re-verifying anything, since the
#      canonical lead/company/contact data already on file is reused as-is
#      (CLAUDE.md §31/§12B: no provider credit is spent merely because
#      another already-valid campaign match needs to be used).
#
# SELECTION KEY (revised 2026-09-22 — "campaign fulfillment must be
# deficit-driven", real production defect fix): a fixed, four-level, fully
# explicit and auditable ranking, evaluated in this exact order — NOT a
# single number pretending to encode business value:
#
#   0. DEFICIT PREFERENCE (2026-09-22, optional — see `campaign_deficits`
#      below). With all 8 real campaigns tied on every level below (see
#      level 1's own comment - priority is undifferentiated today), the
#      OLD 3-level key was a completely fixed function of campaign
#      structure alone - it always picked the exact same winner for any
#      given set of eligible campaigns, regardless of whether that
#      campaign already had plenty of leads today while others sat empty.
#      A real scheduled production run confirmed this: the SAME 1-2
#      campaigns won every single cycle while campaigns with a genuine
#      daily deficit received nothing, run after run. When the caller
#      supplies `campaign_deficits` (computed fresh from real persisted
#      exports via leadgen.campaigns.target_tracking.
#      compute_daily_deficits() - never invented, never estimated), a
#      campaign that still has daily_remaining > 0 is preferred over one
#      that has already met (or exceeded) today's target. This is a
#      PREFERENCE among the lead's already-qualified matches, never a
#      filter — a campaign at/above target can still legitimately win when
#      it is the lead's ONLY eligible match, or when every eligible match
#      is already at target. Omitting `campaign_deficits` entirely (the
#      default) reproduces the OLD selection exactly, unchanged - every
#      existing caller/test that doesn't pass it is unaffected.
#   1. campaign.priority (ascending, lower = more preferred). This is the
#      ONE field config/campaigns.yaml/CLAUDE.md §4 designates for a real,
#      human-confirmed commercial preference between campaigns. It is
#      currently 10 for all 8 real campaigns (undifferentiated), so this
#      key ties across the board TODAY. The moment the client sets real,
#      differentiated priority values in config/campaigns.yaml, this key
#      alone decides selection — with ZERO code change here. This is
#      deliberately the "easy to replace later with explicit campaign
#      priorities" path.
#   2. STRUCTURAL SPECIFICITY FALLBACK — len(campaign.icp_rules.industry_in)
#      — used ONLY while (1) ties, which is every campaign today. This is
#      NOT a business-value judgment ("fewer industries = a better/more
#      valuable campaign") — it is simply a fact already present in the
#      shipped config (how many industries a campaign's own configuration
#      declares itself relevant to), used purely as a coarse structural
#      signal that happens to separate the 4 specialist campaigns (1-3
#      declared industries) from the 4 broad campaigns (12-23) by a wide,
#      structural margin. It is NOT used to claim any one broad campaign is
#      commercially better than another broad campaign — see
#      _decisive_factor() below, which honestly records, on every
#      selection, whether the real priority or this fallback (or neither)
#      is what actually decided the outcome, so that is always inspectable
#      rather than silently implied by the sort order.
#   3. campaign_id (ascending) — a purely arbitrary, explicitly-labeled
#      tie-break with NO commercial meaning at all, used only once both of
#      the above tie (e.g. several campaigns with identical priority AND
#      identical industry_in breadth). It exists only so the outcome is
#      reproducible, never to imply one campaign is "better".
#
# Deliberately does NOT read any ReachInbox completion/status signal (none
# exists yet - CLAUDE.md: never invent one) and does NOT implement time-
# based rotation/cooldown - "already used" here means only "this specific
# (lead, campaign) pair's current state is 'exported'", nothing about when,
# and nothing about whether ReachInbox actually finished sending it.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import Campaign
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment, Lead

# A pair in one of these states is a currently VALID match this lead could
# still be sent to: freshly routed ("assigned", router.py's own output) or
# carried over unused from an earlier cycle ("retained_for_future", this
# module's own output). Anything else — rejected/unmatched (never valid),
# or outreach_selected/campaign_prepared/exported/export_blocked/
# export_failed (already attempted this cycle or a previous one) — is not
# reconsidered by select_outreach_campaign().
_ELIGIBLE_FOR_SELECTION = frozenset({"assigned", "retained_for_future"})

_UNBOUNDED_BREADTH = 10**9  # sorts after every campaign with a real industry_in


def _structural_breadth(campaign: Campaign) -> int:
    return len(campaign.icp_rules.industry_in) if campaign.icp_rules.industry_in else _UNBOUNDED_BREADTH


def _deficit_tier(campaign: Campaign, campaign_deficits: dict[str, int] | None) -> int:
    """0 (preferred) if this campaign still has a real daily deficit,
    1 (not preferred, but never excluded) otherwise. `campaign_deficits`
    being None entirely disables this level (returns 0 for everyone, so it
    never influences the sort) — the exact old behavior for every caller
    that doesn't pass it."""
    if campaign_deficits is None:
        return 0
    return 0 if campaign_deficits.get(campaign.campaign_id, 0) > 0 else 1


def _unmet_share(campaign: Campaign, campaign_deficits: dict[str, int] | None) -> float:
    """2026-10-23 part of level 0 (deficit preference): the share of this
    campaign's OWN daily target still unmet. Daily target = mailboxes x the
    same configured per-mailbox rate for every campaign
    (leadgen/campaigns/targets.py), so remaining / mailboxes ranks exactly
    like remaining / target with no extra input. Real production defect it
    fixes: every deficient campaign tied on priority (all 10), so the
    structural-breadth fallback ALWAYS picked camp-01 (12 industries) over
    camp-04 (21) / camp-02 (22) / camp-03 (23) - and since the big
    campaigns' 24/day targets never close, camp-03 received NONE of the 9
    leads it shared with them on 2026-10-23. Now a campaign that has
    already received leads today drops below one that has received none.
    0.0 when deficits are not supplied (old behaviour exactly)."""
    if campaign_deficits is None:
        return 0.0
    remaining = max(campaign_deficits.get(campaign.campaign_id, 0), 0)
    return remaining / max(len(campaign.mailboxes), 1)


def _selection_key(campaign: Campaign, campaign_deficits: dict[str, int] | None) -> tuple[int, float, int, int, str]:
    """See module docstring: (deficit preference [has a deficit, then the
    larger unmet share of its own target], configured priority,
    structural-specificity fallback, campaign_id) — evaluated strictly in
    that order."""
    return (
        _deficit_tier(campaign, campaign_deficits),
        -_unmet_share(campaign, campaign_deficits),
        campaign.priority,
        _structural_breadth(campaign),
        campaign.campaign_id,
    )


def _decisive_factor(ranked_campaigns: list[Campaign], campaign_deficits: dict[str, int] | None) -> str:
    """Names WHICH level of the selection key actually decided the winner
    over the runner-up, for the audit trail stored on the selected
    assignment — so nobody has to reverse-engineer the sort order later,
    and a selection decided by the structural fallback or the arbitrary
    tie-break (rather than a real configured priority) is always visible,
    never silently implied."""
    if len(ranked_campaigns) < 2:
        return "only_eligible_campaign"
    winner, runner_up = ranked_campaigns[0], ranked_campaigns[1]
    if _deficit_tier(winner, campaign_deficits) != _deficit_tier(runner_up, campaign_deficits):
        return "campaign_deficit_preference"
    if _unmet_share(winner, campaign_deficits) != _unmet_share(runner_up, campaign_deficits):
        return "campaign_deficit_share_preference"
    if winner.priority != runner_up.priority:
        return "configured_priority"
    if _structural_breadth(winner) != _structural_breadth(runner_up):
        return "structural_specificity_fallback"
    return "campaign_id_tiebreak"


def _reject_if_contacted_elsewhere(conn: sqlite3.Connection, lead: Lead, pair: CampaignAssignment,
                                   run_id: str | None) -> bool:
    """True (and a "rejected" row written, audit reason included) when the
    pair is blocked by an earlier export of the same person or company to
    another campaign."""
    from leadgen.campaigns.company_claims import blocking_contact

    contact = blocking_contact(conn, lead_id=lead.lead_id, email=lead.email, company_domain=lead.company_domain,
                               campaign_id=pair.campaign_id)
    if contact is None:
        return False
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id=lead.lead_id, campaign_id=pair.campaign_id, assignment_status="rejected",
        score_breakdown={**(pair.score_breakdown or {}), "cross_campaign_block": {
            "reason": "already_contacted_by_other_campaign", "blocking_campaign_id": contact.campaign_id,
            "blocking_lead_id": contact.lead_id, "match": contact.match, "company_key": contact.company_key}},
        run_id=run_id, created_at=now_iso()))
    return True


def select_outreach_campaign(
    conn: sqlite3.Connection,
    lead: Lead,
    campaigns_by_id: dict[str, Campaign],
    *,
    run_id: str | None = None,
    campaign_deficits: dict[str, int] | None = None,
    allow_local_evidence_export: bool = False,
    ttl_days: int | None = None,
) -> CampaignAssignment | None:
    """Picks exactly ONE of the lead's currently-eligible campaign matches
    for this outreach cycle, and explicitly retains every other one for
    future use. Pure DB read/write — no sourcing, enrichment, scoring, or
    provider call of any kind, so this is always zero-cost to (re)run.

    Idempotent per call: every call inserts one "outreach_selected" row and
    zero or more "retained_for_future" rows, following the same append-
    only/latest-row-wins convention every other campaign_assignments writer
    in this project already uses (leadgen/storage/repository.py's
    list_current_assignments()). Calling this again later (the "future
    reuse" case) naturally picks up wherever the lead's current state
    left off: a campaign already at "exported" is excluded automatically
    (not in _ELIGIBLE_FOR_SELECTION), so it is never reselected, while
    every still-"retained_for_future" campaign remains a candidate.

    `campaign_deficits` (2026-09-22, optional - {campaign_id: daily_
    remaining}, from leadgen.campaigns.target_tracking.
    compute_daily_deficits()) makes the pick prefer whichever of the
    lead's eligible campaigns still genuinely needs today's leads - see
    module docstring level 0. Omitted (the default), this function's
    selection is byte-for-byte identical to before this fix.

    The winning assignment's score_breakdown carries an "outreach_selection"
    audit entry recording exactly why it won (_decisive_factor) and which
    campaigns were considered — see module docstring.

    Returns None (no state changed) if the lead is suppressed, not
    currently verified (or, when `allow_local_evidence_export` is
    explicitly True - 2026-10-09, see leadgen/export/final_validation.py's
    module docstring - not even locally_plausible), or has no eligible
    match at all — defense-in-depth for CLAUDE.md §12A/§13's global gates,
    which must override campaign reuse exactly as they override first-time
    export. `allow_local_evidence_export` defaults to False, reproducing
    the EXACT prior "verified only" behavior for every existing caller
    that omits it.

    2026-10-27: also None (no state changed) while the lead has an
    unresolved manual-review entry (CLAUDE.md §28) - its waiting matches
    stay as they are, so resolving the entry makes them selectable again."""
    if lead.suppressed:
        return None
    if repository.has_open_quarantine_entry(conn, lead.lead_id):
        return None
    verification_ok = lead.email_verification_status == "verified"
    locally_plausible = allow_local_evidence_export and lead.email_local_evidence_level == "locally_plausible"
    if not verification_ok and not locally_plausible:
        return None
    # 2026-10-20: CLAUDE.md §12A freshness - a `verified` result older than
    # the configured TTL (or for a since-changed email) must be re-verified
    # before export. Returning None leaves the lead's state completely
    # untouched, so it stays selectable once re-verified. `ttl_days` None
    # (every pre-existing caller that omits it) keeps the old behavior.
    if verification_ok and ttl_days is not None:
        from leadgen.verification.email_verify import needs_verification

        if needs_verification(lead, ttl_days):
            return None

    current = repository.list_current_assignments(conn, lead.lead_id)
    eligible = [
        a
        for a in current
        if a.assignment_status in _ELIGIBLE_FOR_SELECTION
        and a.campaign_id in campaigns_by_id
        and campaigns_by_id[a.campaign_id].active
    ]
    # 2026-11-16 (client-authorized): global cross-campaign restriction - a
    # waiting match whose person/company was already exported to a DIFFERENT
    # campaign is recorded as rejected, with the blocking campaign as the
    # reason, and never selected (leadgen/campaigns/company_claims.py).
    eligible = [a for a in eligible if not _reject_if_contacted_elsewhere(conn, lead, a, run_id)]
    if not eligible:
        return None

    eligible.sort(key=lambda a: _selection_key(campaigns_by_id[a.campaign_id], campaign_deficits))
    chosen, *retained = eligible

    ranked_campaigns = [campaigns_by_id[a.campaign_id] for a in eligible]
    chosen_campaign = campaigns_by_id[chosen.campaign_id]
    selection_reason = {
        "decisive_factor": _decisive_factor(ranked_campaigns, campaign_deficits),
        "configured_priority": chosen_campaign.priority,
        "structural_specificity_breadth": _structural_breadth(chosen_campaign),
        "campaign_deficit_at_selection": campaign_deficits.get(chosen_campaign.campaign_id) if campaign_deficits is not None else None,
        "campaigns_considered": [a.campaign_id for a in eligible],
    }

    selected = CampaignAssignment(
        lead_id=lead.lead_id,
        campaign_id=chosen.campaign_id,
        assignment_status="outreach_selected",
        score_breakdown={**(chosen.score_breakdown or {}), "outreach_selection": selection_reason},
        run_id=run_id,
        created_at=now_iso(),
    )
    selected.id = repository.insert_campaign_assignment(conn, selected)

    for other in retained:
        repository.insert_campaign_assignment(
            conn,
            CampaignAssignment(
                lead_id=lead.lead_id,
                campaign_id=other.campaign_id,
                assignment_status="retained_for_future",
                score_breakdown=other.score_breakdown,
                run_id=run_id,
                created_at=now_iso(),
            ),
        )

    return selected
