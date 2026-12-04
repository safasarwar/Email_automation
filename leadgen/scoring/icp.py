# CLAUDE.md §14. Reusable "score a lead against one rule set" engine —
# leadgen/campaigns/router.py invokes it once per candidate campaign with
# that campaign's icp_rules, so this module stays the same regardless of
# how many campaigns exist. Every score must be explainable: persist total
# score, each individual factor (industry_match, country_match,
# company_size_match, job_title_match, etc.), matched rules, and excluded
# rules — never an opaque number.
#
# Weighting policy: each configured rule dimension contributes a weight to
# the score (default 1.0, "full credit"); an unconfigured dimension (empty
# list / both size bounds None) is not counted at all, in either direction.
# This is a deliberately neutral default, not a business rule — per-
# dimension point values are exactly the kind of campaign-specific tuning
# that must come from confirmed business input, not be invented here.
#
# Title tier weighting is the one dimension with confirmed, non-uniform
# credit: primary/secondary/executive title matches carry different weight
# (leadgen/campaigns/schema.py TitleTierWeights, config-driven via
# config/pipeline.yaml, NOT hardcoded here) because the client explicitly
# said "do not treat all titles as equally strong matches" and gave an
# ordered hierarchy (primary highest, then secondary/executive). The
# specific numeric weights are provisional defaults pending client
# confirmation — see TitleTierWeights' docstring.
#
# `exclusions` uses a small generic predicate format so it can express real
# rules later without code changes: each entry is {"field": <Lead attribute
# name>, "equals": <value>}, {"field": <name>, "in": [<value>, ...]}, or
# {"field": <name>, "contains_any": [<keyword>, ...]} (word-boundary,
# case-insensitive — used for the confirmed job-title exclusion list, e.g.
# HR/Recruiter/IT/Accountant/Sales Representative/Customer Service/
# Administrative). An exclusion match disqualifies the campaign regardless
# of score.

from __future__ import annotations

from dataclasses import dataclass, field

from leadgen.campaigns.schema import ICPRules, TitleTierWeights
from leadgen.common.text_matching import any_keyword_matches as _any_keyword_matches
from leadgen.storage.models import Lead


@dataclass(frozen=True)
class ScoreResult:
    score: int
    matched_rules: list[str] = field(default_factory=list)
    excluded_rules: list[str] = field(default_factory=list)
    excluded_by_exclusion: bool = False
    exclusion_reason: str | None = None
    title_tier_matched: str | None = None  # "primary" | "secondary" | "executive" | None


def _matches_exclusion(lead: Lead, exclusion: dict) -> bool:
    field_name = exclusion.get("field")
    if not field_name or not hasattr(lead, field_name):
        return False
    value = getattr(lead, field_name)
    if "equals" in exclusion:
        return value == exclusion["equals"]
    if "in" in exclusion:
        return value in exclusion["in"]
    if "contains_any" in exclusion:
        if value is None:
            return False
        return _any_keyword_matches(exclusion["contains_any"], str(value))
    return False


def check_exclusions(lead: Lead, exclusions: list[dict]) -> tuple[bool, str | None]:
    for exclusion in exclusions:
        if _matches_exclusion(lead, exclusion):
            return True, f"excluded by rule: {exclusion}"
    return False, None


def _title_tier_match(job_title: str | None, icp_rules: ICPRules) -> str | None:
    """Checks tiers in relevance order — primary first — and returns the
    first (strongest) tier that matches. A title matching more than one
    tier's list (not expected with the confirmed lists, but not assumed
    impossible) is credited at its strongest applicable tier only."""
    if not job_title:
        return None
    if icp_rules.title_keywords_primary and _any_keyword_matches(icp_rules.title_keywords_primary, job_title):
        return "primary"
    if icp_rules.title_keywords_secondary and _any_keyword_matches(icp_rules.title_keywords_secondary, job_title):
        return "secondary"
    if icp_rules.title_keywords_executive and _any_keyword_matches(icp_rules.title_keywords_executive, job_title):
        return "executive"
    return None


def score_lead(
    lead: Lead,
    icp_rules: ICPRules,
    exclusions: list[dict] | None = None,
    title_tier_weights: TitleTierWeights | None = None,
) -> ScoreResult:
    weights = title_tier_weights or TitleTierWeights()
    excluded, exclusion_reason = check_exclusions(lead, exclusions or [])

    applicable_weight = 0.0
    matched_weight = 0.0
    matched_rules: list[str] = []
    excluded_rules: list[str] = []

    if icp_rules.industry_in:
        applicable_weight += 1.0
        if lead.industry is not None and lead.industry in icp_rules.industry_in:
            matched_weight += 1.0
            matched_rules.append("industry_in")
        else:
            excluded_rules.append("industry_in")

    if icp_rules.company_size_min is not None or icp_rules.company_size_max is not None:
        applicable_weight += 1.0
        size_ok = lead.company_size is not None
        if size_ok and icp_rules.company_size_min is not None:
            size_ok = lead.company_size >= icp_rules.company_size_min
        if size_ok and icp_rules.company_size_max is not None:
            size_ok = lead.company_size <= icp_rules.company_size_max
        if size_ok:
            matched_weight += 1.0
            matched_rules.append("company_size_range")
        else:
            excluded_rules.append("company_size_range")

    title_tier_matched = None
    has_title_rules = (
        icp_rules.title_keywords_primary
        or icp_rules.title_keywords_secondary
        or icp_rules.title_keywords_executive
    )
    if has_title_rules:
        applicable_weight += 1.0
        title_tier_matched = _title_tier_match(lead.job_title, icp_rules)
        if title_tier_matched is not None:
            tier_weight = getattr(weights, title_tier_matched)
            matched_weight += tier_weight
            matched_rules.append(f"title_keywords_{title_tier_matched}")
        else:
            excluded_rules.append("title_keywords")

    if icp_rules.geography_in:
        applicable_weight += 1.0
        matched = lead.country is not None and lead.country in icp_rules.geography_in
        if matched:
            matched_weight += 1.0
            matched_rules.append("geography_in")
        else:
            excluded_rules.append("geography_in")

    # No dimensions configured yet (placeholder campaign config): nothing to
    # score against, so nothing is asserted either way. Score is 100
    # (trivially "no configured criteria to fail"), but callers still gate
    # on check_exclusions/minimum_score, and a campaign with zero real ICP
    # rules should not be considered production-ready by the human config.
    score = round(100 * matched_weight / applicable_weight) if applicable_weight else 100

    return ScoreResult(
        score=score,
        matched_rules=matched_rules,
        excluded_rules=excluded_rules,
        excluded_by_exclusion=excluded,
        exclusion_reason=exclusion_reason,
        title_tier_matched=title_tier_matched,
    )


def passes_minimum_score(result: ScoreResult, minimum_score: int) -> bool:
    if result.excluded_by_exclusion:
        return False
    return result.score >= minimum_score
