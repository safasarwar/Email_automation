# CLAUDE.md §3 Phase 1 — pre-routing eligibility (candidate campaigns).
# Runs before enrichment, immediately after pre-enrichment dedup, using only
# fields already known from sourcing/normalization. No external call is
# permitted here — that is the entire point of this stage existing
# separately from leadgen/campaigns/router.py.
#
# For each active campaign, asks only "can this campaign already be ruled
# OUT given what's known?" (e.g. a known country excluded by that
# campaign's geography_in). Never asks "does this campaign match" — that
# question belongs to router.py's authoritative phase, after enrichment and
# verification have run. A campaign that cannot yet be ruled out remains a
# candidate.
#
# Writes leadgen/storage/models.py Lead.candidate_campaign_ids. If the
# result is empty, the lead is marked `unmatched` immediately and the
# pipeline skips enrichment, post-enrichment dedup, email verification, and
# scoring for it entirely (CLAUDE.md §3, §11A, §12B) — there is no campaign
# it could ever reach, so nothing downstream is worth paying for.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import Campaign, ICPRules
from leadgen.common.ids import now_iso
from leadgen.common.text_matching import any_keyword_matches
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment, Lead


def _can_rule_out(lead: Lead, icp_rules: ICPRules, *, require_title: bool = True) -> bool:
    """True only if a currently-known field conclusively fails a configured
    rule. An unset rule dimension, or a lead field that's still unknown
    (None), can never rule a campaign out — this phase only removes
    campaigns that are already impossible, it never asserts a match."""
    if icp_rules.geography_in and lead.country is not None:
        if lead.country not in icp_rules.geography_in:
            return True

    if icp_rules.industry_in and lead.industry is not None:
        if lead.industry not in icp_rules.industry_in:
            return True

    if lead.company_size is not None:
        if icp_rules.company_size_min is not None and lead.company_size < icp_rules.company_size_min:
            return True
        if icp_rules.company_size_max is not None and lead.company_size > icp_rules.company_size_max:
            return True

    all_title_keywords = (
        icp_rules.title_keywords_primary
        + icp_rules.title_keywords_secondary
        + icp_rules.title_keywords_executive
    )
    # Uses the SAME word-boundary + synonym-aware matcher as router.py's
    # authoritative scoring (leadgen/scoring/icp.py) and Hunter contact
    # ranking (leadgen/sourcing/contact_discovery.py) — not a hand-rolled
    # naive substring check. Phase 1 previously used its own inline
    # `keyword.lower() in title` check here, a THIRD, inconsistent title
    # matcher: it had no synonym coverage (e.g. "CEO" vs "Chief Executive
    # Officer") and no word-boundary protection, so it could rule a
    # campaign out that Phase 3's authoritative scoring would have
    # accepted — the real Hail & Cotton case (a verified "Chief Executive
    # Officer" contact was discarded here before scoring ever ran, purely
    # because the config only spells the role as the abbreviation "CEO").
    # 2026-10-30: only while the campaign still requires an approved title
    # (config/campaigns.yaml qualification.require_approved_title).
    if require_title and all_title_keywords and lead.job_title is not None:
        if not any_keyword_matches(all_title_keywords, lead.job_title):
            return True

    return False


def compute_candidate_campaigns(lead: Lead, campaigns: list[Campaign]) -> list[str]:
    """Pure function: no I/O, no persistence — just the Phase 1 predicate,
    kept separate from compute_and_store_candidates() so it's trivially
    testable without a database."""
    return [
        c.campaign_id
        for c in campaigns
        if c.active and not _can_rule_out(lead, c.icp_rules, require_title=c.require_approved_title)
    ]


def compute_and_store_candidates(
    conn: sqlite3.Connection,
    lead: Lead,
    campaigns: list[Campaign],
    *,
    run_id: str | None = None,
) -> Lead:
    """Computes the candidate set, persists it on the lead, and — if it's
    empty — immediately finalizes the lead as `unmatched` (CLAUDE.md §3
    Phase 1) so the caller knows to skip enrichment/verification/scoring
    entirely for it."""
    candidates = compute_candidate_campaigns(lead, campaigns)
    lead.candidate_campaign_ids = candidates
    lead.candidate_computed_at = now_iso()

    if not candidates:
        lead.status = "unmatched"
        lead.assignment_status = "unmatched"
        repository.insert_campaign_assignment(
            conn,
            CampaignAssignment(
                lead_id=lead.lead_id,
                campaign_id=None,
                assignment_status="unmatched",
                score_breakdown={"phase": "pre_routing_eligibility"},
                run_id=run_id,
                created_at=now_iso(),
            ),
        )

    lead.updated_at = now_iso()
    repository.update_lead(conn, lead)
    return lead
