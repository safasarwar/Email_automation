# CLAUDE.md §3 Phases 3-4 — authoritative campaign scoring/routing and final
# assignment. This is the ONLY module allowed to declare a campaign match;
# leadgen/campaigns/eligibility.py (Phase 1) only ever rules candidates out,
# never in.
#
# CONFIRMED ARCHITECTURE (supersedes the earlier single-winner design): a
# canonical lead may legitimately match zero, one, or MULTIPLE campaigns
# simultaneously, and all valid matches are retained — a candle company
# buying in bulk can be genuinely relevant to both a specialist candle
# campaign and a wholesale/bulk campaign at once. campaign.priority is NOT
# used to force a single winner; it exists only for a human/reporting
# concern, never to silently discard a valid additional match. There is
# accordingly no automatic "ambiguous -> quarantine" outcome for matching
# more than one campaign — that used to be forced ambiguity under the old
# single-assignment model, and is now the normal, expected case.
#
# Runs after email verification passes (a lead that fails the verification
# gate never reaches this stage) and operates only on the CANONICAL lead's
# current candidate_campaign_ids from eligibility.py — never on the full
# active campaign set, never on campaigns eligibility.py already ruled out,
# and never on a candidate set computed before a post-enrichment-dedup
# merge (leadgen/dedup/post_enrichment.py recomputes it after any merge;
# see CLAUDE.md §12 "Post-merge consistency"). If the lead this module
# receives has a duplicate_of_lead_id set, that is a bug upstream — a
# merged-away record must never reach authoritative routing.
#
# For each candidate, independently: score the lead against that campaign's
# icp_rules via leadgen/scoring/icp.py and check the result against
# campaign.minimum_score and exclusions.
#   - passes  -> a new campaign_assignments row, assignment_status=
#                "assigned", campaign-specific score breakdown logged
#   - fails   -> a new campaign_assignments row, assignment_status=
#                "rejected" (audit trail for "why NOT assigned", not just
#                "why assigned")
# Every candidate gets a row every routing run — this is the append-only
# history CLAUDE.md §12 requires ("keep campaign-specific assignment
# history so we know why a lead was assigned to each campaign"); the
# CURRENT state of a (lead, campaign) pair is always the latest such row
# (leadgen/storage/repository.py's list_current_assignments()).
#
# Lead-level outcome is a simple aggregate, not a per-campaign decision:
#   - >=1 candidate assigned -> lead.status = "assigned"
#   - 0 candidates assigned (including zero candidates to begin with, or
#     candidates that all scored below minimum_score / hit an exclusion)
#     -> lead.status = "unmatched", logged as a campaign_id=NULL sentinel
#        row, same convention leadgen/campaigns/eligibility.py already uses
#        for the Phase-1 empty-candidate-set case
#
# Global suppression always overrides any campaign-specific rule — a
# suppressed lead is never routed at all, regardless of candidates.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from leadgen.campaigns.schema import Campaign, TitleTierWeights
from leadgen.common.ids import now_iso
from leadgen.common.text_matching import any_evidence_term_matches, any_keyword_matches
from leadgen.scoring.icp import ScoreResult, passes_minimum_score, score_lead
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment, Lead, LeadSource


@dataclass(frozen=True)
class _Scored:
    campaign: Campaign
    result: ScoreResult


def _industry_data_is_missing(lead: Lead, campaign: Campaign) -> bool:
    """AMBIGUOUS-INDUSTRY GATE (2026-09-03). A campaign that configures
    industry_in defines its relevance BY industry — so a lead whose
    industry is unknown cannot be asserted to match it, no matter how well
    the remaining dimensions score.

    This is a precondition on ASSERTING a match, not a scoring change:
    leadgen/scoring/icp.py is untouched, campaign config is untouched, and
    a lead that does have an industry routes exactly as before. It exists
    because the score alone did not protect against this — verified, not
    assumed: with industry_in/title_keywords/geography_in as the three
    applicable dimensions and minimum_score 60, a lead with industry=None
    that matched title+geography scored 67 and was ASSIGNED, letting a
    company of entirely unknown industry into industry-defined campaigns.

    Primary defense is upstream (leadgen/sourcing/hunter_location_source.py
    no longer has a location-only fallback, so campaign sourcing only ever
    produces industry-attributed leads); this is defense in depth for any
    other source — scraping, a future provider, a hand-inserted record —
    that could still produce one. The rejection is recorded like any other,
    so "why NOT assigned" stays auditable (CLAUDE.md §23)."""
    return bool(campaign.icp_rules.industry_in) and lead.industry is None


def _has_no_approved_title_match(result: ScoreResult, campaign: Campaign) -> bool:
    """MANDATORY-TITLE GATE (2026-09-04). "A campaign lead must have a
    relevant approved title" — a strong industry/geography match must never
    compensate for a functionally irrelevant contact. Confirmed by a real
    production case: a lead titled "Senior Vice President of Public
    Relations" at a genuinely matching company scored 67 (industry +
    geography, 2 of 3 applicable dimensions) against minimum_score 60 and
    was ASSIGNED — the title dimension contributed 0 and was still
    outvoted.

    This is a precondition on ASSERTING a match, exactly like
    _industry_data_is_missing above, not a scoring change: leadgen/scoring/
    icp.py, its weights, and the title hierarchy are all untouched — a
    lead's score is computed and stored exactly as before, including one
    with an irrelevant title, so score-based prioritization/reporting still
    works. What changes is that a campaign configuring title_keywords_* can
    no longer be assigned when score_lead() found no tier match at all
    (ScoreResult.title_tier_matched is None) — score_lead() already
    correctly leaves PR/Finance/HR/IT/CFO/CIO-style titles unmatched
    (leadgen/scoring/icp.py's _title_tier_match — no bare seniority word
    matches on its own); this only makes that "no match" outcome refuse
    assignment instead of merely costing points.

    A campaign with NO title_keywords configured at all is not
    title-defined, so nothing here applies to it (mirrors the industry
    gate's own "no rules configured -> gate is a no-op" behavior)."""
    has_title_rules = bool(
        campaign.icp_rules.title_keywords_primary
        or campaign.icp_rules.title_keywords_secondary
        or campaign.icp_rules.title_keywords_executive
    )
    return has_title_rules and result.title_tier_matched is None


# 2026-10-06 "email lead relevance fix" (confirmed real wrong-business-type
# exports, read-only audit of the 2026-10-02 run): a discovery/source
# industry stamp (lead.industry) is NOT, by itself, independently verified
# business-type evidence - CLAUDE.md §14/§32. This is a THIRD precondition
# on ASSERTING a match, exactly like _industry_data_is_missing and
# _has_no_approved_title_match above: it does not touch scoring, weights, or
# campaign config, and a lead with strong provenance routes exactly as
# before.
#
# leadgen/sourcing/leadsfinder_keyword_source.py's KeywordLeadsFinderSource
# stamps industry from a broad OR company-keyword/company-name text match
# (companyMatchMode: "any") - this project's own diagnostic history
# (scripts/run_diagnostic_camp06_quality_probe_20260922.py and others)
# already confirmed real false positives from this method (American Lung
# Association, a credit union, "Rolling Greens" landscaping). The stamp from
# this source is therefore WEAK provenance: it still needs at least one
# independent corroborating signal already on the lead - its own
# company_name/company_domain actually containing one of the SAME
# keyword/name terms the campaign's own config says identify this industry -
# before being trusted. This deliberately does NOT reject every
# keyword-sourced lead (most legitimately contain their matched keyword,
# e.g. "Oregon Soap Company"); it only rejects the uncorroborated subset.
#
# Taxonomy/category-filtered discovery (Hunter Discover, Apify/Overture/
# OSM/LA-open-data company discovery) is NOT touched by this gate - a
# provider's own taxonomy bucket can still occasionally be too coarse (the
# audit's own camp-04/camp-06 examples - Aya Healthcare, Cirius
# Therapeutics, LumenVox, Fix Auto, Eastern Carolina Organics, Beretta Tube
# Company - all came from this STRONG-provenance class, not the keyword
# source), but there is no campaign-specific keyword/name vocabulary to
# corroborate against for the 4 broad campaigns, so that class of error is
# handled by the explicit, narrowly-scoped company_domain exclusions added
# to config/campaigns.yaml for each confirmed case instead - never guessed
# at here.
# 2026-10-25: "apify_industry_leads_finder" (the state-level industry pass)
# added after its first live run - its stamp comes from the Actor's own
# industry taxonomy, which proved far broader than this project's industries
# ("Health, Wellness & Fitness" -> gyms/yoga/urgent care stamped CBD &
# Wellness; "Consumer Goods" -> HVAC/office equipment stamped Toys & Games).
# Treating it as weak means its leads need the same independent name/domain
# corroboration as keyword-sourced leads - and the outreach re-qualification
# (pipeline._reject_waiting_pairs_failing_current_rules) then rejects the
# already-waiting matches it created instead of exporting them.
_WEAK_INDUSTRY_EVIDENCE_SOURCES = frozenset({"apify_keyword_leads_finder", "apify_industry_leads_finder"})


def _has_insufficient_industry_evidence(
    lead: Lead, campaign: Campaign, sources: list[LeadSource]
) -> bool:
    """True only for a lead whose industry stamp came from a confirmed
    weak-evidence source AND whose own company_name/company_domain contains
    none of that campaign's configured keyword/name vocabulary - i.e. there
    is no independent, already-available signal corroborating the stamp for
    THIS campaign. A campaign with no industry_in configured, a lead with no
    weak-provenance source at all, or a corroborated match are all
    untouched (returns False)."""
    if not campaign.icp_rules.industry_in:
        return False  # not an industry-defined campaign - mirrors the other two gates' own no-op case

    if not any(s.source in _WEAK_INDUSTRY_EVIDENCE_SOURCES for s in sources):
        return False  # strong/taxonomy provenance (or no source record at all) - never rejected by this gate

    kw = campaign.leadsfinder_keywords
    corroborating_terms = list((kw.company_keyword_includes if kw else []) or []) + list(
        (kw.company_name_includes if kw else []) or []
    )
    # 2026-10-28 (config/campaigns.yaml evidence_matching, both default off):
    # plus the vocabulary of the specialist campaign(s) that stamp THIS
    # lead's industry - so a broad campaign (no vocabulary of its own) can
    # accept a keyword-sourced candle company on exactly the same name/domain
    # evidence the candle campaign requires, instead of failing closed.
    corroborating_terms += list(dict(campaign.industry_evidence_terms).get(lead.industry or "", ()))
    if not corroborating_terms:
        return True  # weak provenance with no configured vocabulary to corroborate against - fail closed

    haystacks = [v for v in (lead.company_name, lead.company_domain) if v]
    if not haystacks:
        return True  # nothing on the lead to corroborate against at all

    matches = any_evidence_term_matches if campaign.evidence_plural_and_compound else any_keyword_matches
    return not any(matches(corroborating_terms, h) for h in haystacks)


def business_evidence_problem(lead: Lead, campaign: Campaign, sources: list[LeadSource],
                              *, title_matched: bool = True) -> str | None:
    """2026-10-30 (config/campaigns.yaml qualification.require_business_
    evidence_for_keyword_sourced_leads): the company's own homepage must show
    product evidence for the lead's industry (Lead.business_evidence,
    gathered by leadgen/verification/business_evidence.py before routing)
    when EITHER the lead comes from a weak-provenance source (keyword/
    industry search - a name match is not evidence) OR its contact's title
    matches none of the campaign's preferred titles (titles are no longer
    required, so the business itself must carry the match - real case:
    Galpin Motors, a car dealership stamped Automotive). None = supported;
    otherwise the rejection reason. A strong-provenance lead with a
    preferred title, or a campaign with no industry_in, is untouched."""
    if not campaign.icp_rules.industry_in:
        return None
    if (title_matched and not campaign.require_business_evidence_for_all
            and not any(s.source in _WEAK_INDUSTRY_EVIDENCE_SOURCES for s in sources)):
        return None
    ev = lead.business_evidence or {}
    if not ev:
        return "business_evidence_unconfirmed"
    if ev.get("domain") != (lead.company_domain or "").lower():
        return "business_evidence_unconfirmed"  # judged for a different domain - stale
    # 2026-11-19: the per-campaign decision is the only authority
    # (leadgen/verification/qualification.py). Evidence stored before it -
    # one industry-wide "relevant" reused for every campaign - no longer
    # qualifies anything.
    from leadgen.verification.qualification import NEEDS_REVIEW, QUALIFIED, REJECTED, config_for_campaigns

    decision = (ev.get("qualification") or {}).get(campaign.campaign_id)
    if not decision or ev.get("qualification_version") != config_for_campaigns([campaign]).version:
        return "business_evidence_unconfirmed"
    if decision.get("outcome") == QUALIFIED:
        return None
    if decision.get("outcome") == REJECTED:
        return "not_qualified_for_campaign"
    if decision.get("outcome") == NEEDS_REVIEW:
        return "qualification_needs_review"
    return "business_evidence_unconfirmed"


def lead_source_not_accepted(campaign: Campaign, sources: list[LeadSource]) -> bool:
    """2026-11-07 (campaigns.yaml source_restrictions): True when EVERY source
    of this lead is one this campaign does not accept (e.g. a business inbox
    from a company website, client-approved for camp-05..08 only)."""
    if not campaign.excluded_lead_sources or not sources:
        return False
    return all(s.source in campaign.excluded_lead_sources for s in sources)


def _gate_checks(
    lead: Lead, campaign: Campaign, result: ScoreResult, sources: list[LeadSource]
) -> tuple[bool, bool, bool, bool]:
    """(passed, industry_missing, no_title_match, insufficient_evidence) -
    the ONE definition of "this scored candidate is approved", shared by
    route_lead() and passes_current_routing_rules() so they cannot drift."""
    industry_missing = _industry_data_is_missing(lead, campaign)
    no_title_match = campaign.require_approved_title and _has_no_approved_title_match(result, campaign)
    insufficient_evidence = (business_evidence_problem(lead, campaign, sources,
                                                       title_matched=result.title_tier_matched is not None) is not None
                             if campaign.require_business_evidence
                             else _has_insufficient_industry_evidence(lead, campaign, sources))
    passed = (
        passes_minimum_score(result, campaign.minimum_score)
        and not industry_missing
        and not no_title_match
        and not insufficient_evidence
        and not lead_source_not_accepted(campaign, sources)
    )
    return passed, industry_missing, no_title_match, insufficient_evidence


def passes_current_routing_rules(
    lead: Lead,
    campaign: Campaign,
    sources: list[LeadSource],
    title_tier_weights: TitleTierWeights | None = None,
) -> bool:
    """Pure, local, write-free prediction of route_lead()'s decision for one
    campaign (Phase 1 candidacy + the same scoring and gates). Used by the
    2026-10-23 recovery to decide whether an aged-out verified lead is worth
    a (free) re-verification call at all - never to assign anything."""
    from leadgen.campaigns.eligibility import compute_candidate_campaigns

    if lead.suppressed or not campaign.active or not compute_candidate_campaigns(lead, [campaign]):
        return False
    result = score_lead(lead, campaign.icp_rules, campaign.exclusions, title_tier_weights)
    return _gate_checks(lead, campaign, result, sources)[0]


def blocked_only_by_missing_evidence(
    lead: Lead,
    campaign: Campaign,
    sources: list[LeadSource],
    title_tier_weights: TitleTierWeights | None = None,
) -> bool:
    """2026-12-06: True when the ONLY reason passes_current_routing_rules()
    rejects this campaign is that no current homepage evidence has been
    gathered yet ("business_evidence_unconfirmed") - every other gate
    (candidacy, score, exclusions, title, source) already passes, and the
    stored evidence is not an actual REJECTED / NEEDS_REVIEW decision. Used by
    the free re-verification step to break the deadlock where evidence is
    only gathered after verification, while re-verification is only spent on
    leads that are routable (which needs evidence). Pure, local, write-free."""
    from leadgen.campaigns.eligibility import compute_candidate_campaigns

    if (lead.suppressed or not campaign.active or not campaign.require_business_evidence
            or not compute_candidate_campaigns(lead, [campaign])):
        return False
    result = score_lead(lead, campaign.icp_rules, campaign.exclusions, title_tier_weights)
    passed, industry_missing, no_title_match, _ = _gate_checks(lead, campaign, result, sources)
    if passed or industry_missing or no_title_match:
        return False
    if not passes_minimum_score(result, campaign.minimum_score) or lead_source_not_accepted(campaign, sources):
        return False
    problem = business_evidence_problem(lead, campaign, sources, title_matched=result.title_tier_matched is not None)
    return problem == "business_evidence_unconfirmed"


def route_lead(
    conn: sqlite3.Connection,
    lead: Lead,
    campaigns_by_id: dict[str, Campaign],
    title_tier_weights: TitleTierWeights | None = None,
    *,
    run_id: str | None = None,
) -> Lead:
    """Requires lead.candidate_campaign_ids to already be current
    (leadgen/campaigns/eligibility.py, recomputed post-merge if applicable)
    and lead.email_verification_status to already be `verified` — this
    function does not itself check verification, the pipeline orchestrator
    must not call it otherwise. Retains every valid candidate match; does
    not collapse to one."""
    if lead.suppressed:
        # Global suppression always wins (CLAUDE.md §13); never attempt to
        # route a suppressed lead regardless of candidate campaigns.
        return lead

    candidates = [
        campaigns_by_id[cid]
        for cid in lead.candidate_campaign_ids
        if cid in campaigns_by_id and campaigns_by_id[cid].active
    ]

    scored = [
        _Scored(campaign=c, result=score_lead(lead, c.icp_rules, c.exclusions, title_tier_weights))
        for c in candidates
    ]

    # Cheap/local read (CLAUDE.md §12B: no provider call) - needed by
    # _has_insufficient_industry_evidence to tell a weak-provenance stamp
    # from a confirmed-taxonomy one. Fetched once per routing call, not per
    # candidate, since it is the same for every candidate campaign.
    sources = repository.list_lead_sources(conn, lead.lead_id)

    approved_ids: list[str] = []
    for s in scored:
        passed, industry_missing, no_title_match, insufficient_evidence = _gate_checks(
            lead, s.campaign, s.result, sources
        )
        assignment_status = "assigned" if passed else "rejected"
        score_breakdown = {
            "score": s.result.score,
            "matched_rules": s.result.matched_rules,
            "excluded_rules": s.result.excluded_rules,
            "title_tier_matched": s.result.title_tier_matched,
        }
        if lead_source_not_accepted(s.campaign, sources):
            score_breakdown["rejected_reason"] = "lead_source_not_accepted"
        elif industry_missing:
            score_breakdown["rejected_reason"] = "missing_industry_data"
        elif no_title_match:
            score_breakdown["rejected_reason"] = "no_approved_title_match"
        elif insufficient_evidence:
            score_breakdown["rejected_reason"] = (
                business_evidence_problem(lead, s.campaign, sources,
                                          title_matched=s.result.title_tier_matched is not None)
                if s.campaign.require_business_evidence else None) or "insufficient_evidence"
            if lead.business_evidence:
                score_breakdown["business_evidence"] = {
                    k: lead.business_evidence.get(k) for k in ("outcome", "reason", "status", "checked_at")}
        # 2026-11-19: the per-campaign qualification decision and its evidence,
        # kept on every assignment row (assigned or rejected) for audit.
        q = ((lead.business_evidence or {}).get("qualification") or {}).get(s.campaign.campaign_id)
        if q and s.campaign.require_business_evidence:
            score_breakdown["qualification"] = {k: q.get(k) for k in (
                "outcome", "reason", "business_type", "product_category", "evidence_urls", "snippets",
                "config_version", "reviewed")}
        if s.result.excluded_by_exclusion:
            score_breakdown["exclusion_reason"] = s.result.exclusion_reason
        repository.insert_campaign_assignment(
            conn,
            CampaignAssignment(
                lead_id=lead.lead_id,
                campaign_id=s.campaign.campaign_id,
                assignment_status=assignment_status,
                score_breakdown=score_breakdown,
                run_id=run_id,
                created_at=now_iso(),
            ),
        )
        if passed:
            approved_ids.append(s.campaign.campaign_id)

    if not approved_ids:
        lead.status = "unmatched"
        repository.insert_campaign_assignment(
            conn,
            CampaignAssignment(
                lead_id=lead.lead_id,
                campaign_id=None,
                assignment_status="unmatched",
                score_breakdown={"phase": "authoritative_routing", "candidates_considered": len(candidates)},
                run_id=run_id,
                created_at=now_iso(),
            ),
        )
    else:
        lead.status = "assigned"

    lead.updated_at = now_iso()
    repository.update_lead(conn, lead)
    return lead


# ============================================================================
# 2026-10-10 "Investigate and safely prepare routing for locally plausible
# leads" — a lead whose email only reached email_local_evidence_level ==
# "locally_plausible" (leadgen/verification/local_fallback_verify.py) never
# satisfies route_lead()'s own documented precondition
# (email_verification_status == "verified") and route_lead() itself is
# deliberately left COMPLETELY UNTOUCHED above — its tested, trusted,
# verified-only contract must not be put at risk to accommodate a separate,
# lower-confidence case. This section is a narrowly-scoped, SEPARATE,
# PREVIEW-ONLY entry point for that other case instead.
#
# LOCAL_EVIDENCE_ASSIGNMENT_STATUS names the assignment_status value a
# FUTURE, separate, explicitly-authorized persistence step would use if one
# is ever built — reserved here as documentation/an anchor for that design,
# not wired into any write path. Deliberately distinct from every status
# route_lead() itself produces ("assigned"/"rejected") and from
# "retained_for_future"/"campaign_prepared"/"exported"/"export_failed" so
# that, were it ever persisted, it is:
#   - excluded from leadgen/campaigns/outreach_selection.py's
#     _ELIGIBLE_FOR_SELECTION (only "assigned"/"retained_for_future")
#   - excluded from leadgen/pipeline.py run_outreach_cycle()'s own hardcoded
#     discovery query (repository.list_lead_ids_with_current_assignment_
#     status(conn, ["assigned", "retained_for_future"])) — never even
#     discovered by the automatic batch outreach cycle, independent of
#     allow_local_evidence_export's value, now or after any future change
#   - excluded from leadgen/export/final_validation.py's
#     _EXPORTABLE_ASSIGNMENT_STATUSES
#   - excluded from leadgen/campaign_prep/sequence.py's own approved-status
#     whitelist
# See tests/test_campaign_router.py's "exclusion from normal outreach"
# tests, which assert this isolation directly against each of those real
# sets/queries — not just against this constant's intent.
LOCAL_EVIDENCE_ASSIGNMENT_STATUS = "assigned_local_evidence_pending_review"


@dataclass(frozen=True)
class LocalEvidenceRoutingPreview:
    """Pure, non-persistent preview of what route_lead() WOULD decide for
    ONE candidate campaign, computed with the EXACT SAME scoring/exclusion/
    title/industry-evidence gates route_lead() itself uses — never a
    parallel, potentially-drifting reimplementation. Deliberately NOT a
    CampaignAssignment: nothing in this project's export/outreach/campaign-
    prep machinery accepts this type, so a caller cannot pass a preview
    somewhere a real, persisted assignment is expected."""

    lead_id: str
    campaign_id: str
    would_pass: bool
    score: int
    matched_rules: list[str]
    excluded_rules: list[str]
    title_tier_matched: str | None
    rejected_reason: str | None
    exclusion_reason: str | None


def preview_local_evidence_routing(
    conn: sqlite3.Connection,
    lead: Lead,
    campaigns_by_id: dict[str, Campaign],
    title_tier_weights: TitleTierWeights | None = None,
) -> list[LocalEvidenceRoutingPreview]:
    """Answers "which of this lead's candidate campaigns would it match,
    using its CURRENT data" for a lead that is NOT (and must not be treated
    as) externally verified — route_lead()'s own precondition. Makes NO
    database write of any kind: no campaign_assignments row, no leads row
    update, nothing. Safe to call repeatedly, at any time, regardless of
    allow_local_evidence_export's current value — this is a purely
    informational question, never an export/outreach eligibility decision
    (leadgen/export/final_validation.py and leadgen/campaigns/
    outreach_selection.py remain the only two places that decision is ever
    made, and neither of them is touched by this function).

    Mirrors route_lead()'s own precondition contract, inverted: the caller
    must only pass a lead whose email_local_evidence_level ==
    "locally_plausible" (this function does not itself check that, exactly
    as route_lead() does not itself check "verified" — the pipeline
    orchestrator/caller is responsible, per both functions' docstrings).

    Still enforces the two preconditions that are never optional at any
    routing stage, preview or not (CLAUDE.md §12/§13): returns an empty list
    immediately for a suppressed lead (global suppression always wins) or a
    terminal duplicate record (a merged-away lead must never be routed,
    previewed or otherwise — mirrors route_lead()'s own module-docstring
    guarantee) rather than silently scoring either."""
    if lead.suppressed or lead.status == "duplicate" or lead.duplicate_of_lead_id is not None:
        return []

    candidates = [
        campaigns_by_id[cid]
        for cid in lead.candidate_campaign_ids
        if cid in campaigns_by_id and campaigns_by_id[cid].active
    ]
    sources = repository.list_lead_sources(conn, lead.lead_id)

    previews: list[LocalEvidenceRoutingPreview] = []
    for campaign in candidates:
        result = score_lead(lead, campaign.icp_rules, campaign.exclusions, title_tier_weights)
        # The SAME gates as _gate_checks() (incl. the 2026-10-30 policies), so
        # a preview can never disagree with the real routing decision.
        _, industry_missing, no_title_match, insufficient_evidence = _gate_checks(lead, campaign, result, sources)
        would_pass = (
            passes_minimum_score(result, campaign.minimum_score)
            and not industry_missing
            and not no_title_match
            and not insufficient_evidence
            and not lead_source_not_accepted(campaign, sources)
        )
        rejected_reason = None
        if lead_source_not_accepted(campaign, sources):
            rejected_reason = "lead_source_not_accepted"
        elif industry_missing:
            rejected_reason = "missing_industry_data"
        elif no_title_match:
            rejected_reason = "no_approved_title_match"
        elif insufficient_evidence:
            rejected_reason = "insufficient_evidence"
        previews.append(
            LocalEvidenceRoutingPreview(
                lead_id=lead.lead_id,
                campaign_id=campaign.campaign_id,
                would_pass=would_pass,
                score=result.score,
                matched_rules=result.matched_rules,
                excluded_rules=result.excluded_rules,
                title_tier_matched=result.title_tier_matched,
                rejected_reason=rejected_reason,
                exclusion_reason=result.exclusion_reason if result.excluded_by_exclusion else None,
            )
        )
    return previews


_LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL = "locally_plausible"


def create_local_evidence_review_assignment(
    conn: sqlite3.Connection,
    lead: Lead,
    campaign_id: str,
    campaigns_by_id: dict[str, Campaign],
    title_tier_weights: TitleTierWeights | None = None,
    *,
    run_id: str | None = None,
) -> CampaignAssignment:
    """2026-10-10 "Implement Isolated Local-Evidence Routing" — the ONLY
    function in this project allowed to create a campaign_assignments row
    with assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS. Creates
    exactly one such row for ONE specific (lead, campaign) pair, after
    reusing preview_local_evidence_routing()'s exact eligibility/scoring
    computation for that pair — never a second, parallel scoring system,
    and never anything route_lead() itself does differently.

    Deliberately does NOT touch the lead record at all: no
    repository.update_lead() call, no change to lead.status,
    lead.email_verification_status, or lead.email_local_evidence_level.
    This is a pure campaign_assignments-table operation — the smallest
    change that creates a review-only record without altering anything
    about the lead's own verification state (unlike route_lead(), which
    also updates lead.status; that is deliberately NOT mirrored here, since
    this review-only status must never look like an authoritative outcome
    at the lead level).

    Preconditions, every one of which raises ValueError with a specific,
    diagnostic reason rather than silently skipping or guessing
    (CLAUDE.md §7):
      - lead.email_local_evidence_level must be exactly "locally_plausible"
        (the ONLY lead state this path is for — an "unknown"/"invalid"
        lead with no local evidence at all is rejected here, same as a
        genuinely verified lead, which must go through route_lead() instead
        and never through this function).
      - lead.suppressed, lead.status == "duplicate", or
        lead.duplicate_of_lead_id set all refuse (CLAUDE.md §12/§13 — same
        checks preview_local_evidence_routing() itself already enforces;
        restated here with their own specific reasons rather than relying
        on an empty preview list alone to explain why).
      - `campaign_id` must appear in preview_local_evidence_routing()'s
        result for this lead with would_pass=True — i.e. it already passed
        every existing industry/title/geography/score/exclusion gate
        route_lead() would also apply. A campaign that is not a candidate,
        not active, or that the preview rejected (industry/title/exclusion/
        below minimum_score) all refuse here too, with that same reason.

    Idempotent, defense against duplicates: if this exact (lead_id,
    campaign_id) pair's CURRENT assignment row is already
    LOCAL_EVIDENCE_ASSIGNMENT_STATUS, returns it unchanged — no second row
    is ever inserted for a repeated call. If the pair already has ANY
    OTHER current assignment (e.g. a genuine "assigned"/"rejected" from a
    real route_lead() run, or "exported"), refuses outright — this
    review-only path must never place a new current-state row over an
    existing one of a different kind, never overwrite a real outcome."""
    if lead.email_local_evidence_level != _LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL:
        raise ValueError(
            f"lead {lead.lead_id} is not eligible for a local-evidence review assignment: "
            f"email_local_evidence_level={lead.email_local_evidence_level!r} (must be "
            f"{_LOCALLY_PLAUSIBLE_EVIDENCE_LEVEL!r})"
        )
    if lead.suppressed:
        raise ValueError(f"lead {lead.lead_id} is suppressed - never routed, review-only or otherwise")
    if lead.status == "duplicate" or lead.duplicate_of_lead_id is not None:
        raise ValueError(f"lead {lead.lead_id} is a terminal duplicate - never routed, review-only or otherwise")

    previews = preview_local_evidence_routing(conn, lead, campaigns_by_id, title_tier_weights)
    matching = next((p for p in previews if p.campaign_id == campaign_id), None)
    if matching is None:
        raise ValueError(
            f"campaign {campaign_id!r} is not a valid candidate for lead {lead.lead_id} "
            "(not in candidate_campaign_ids, or the campaign is inactive)"
        )
    if not matching.would_pass:
        raise ValueError(
            f"lead {lead.lead_id} does not pass campaign {campaign_id!r}'s eligibility gates: "
            f"rejected_reason={matching.rejected_reason!r} exclusion_reason={matching.exclusion_reason!r} "
            f"score={matching.score}"
        )

    existing = repository.get_current_assignment(conn, lead.lead_id, campaign_id)
    if existing is not None:
        if existing.assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS:
            return existing  # idempotent - a repeated call creates no second row
        raise ValueError(
            f"lead {lead.lead_id} / campaign {campaign_id!r} already has a current assignment with "
            f"status {existing.assignment_status!r} - refusing to place a review-only row over it"
        )

    new_assignment = CampaignAssignment(
        lead_id=lead.lead_id,
        campaign_id=campaign_id,
        assignment_status=LOCAL_EVIDENCE_ASSIGNMENT_STATUS,
        score_breakdown={
            "score": matching.score,
            "matched_rules": matching.matched_rules,
            "excluded_rules": matching.excluded_rules,
            "title_tier_matched": matching.title_tier_matched,
            "phase": "local_evidence_review_only",
            "email_local_evidence_level": lead.email_local_evidence_level,
        },
        run_id=run_id,
        created_at=now_iso(),
    )
    new_assignment.id = repository.insert_campaign_assignment(conn, new_assignment)
    return new_assignment
