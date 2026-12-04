"""Real tests for leadgen/scoring/icp.py — the generic explainable scorer,
including the confirmed tiered title-hierarchy and word-boundary keyword
matching. Uses synthetic ICPRules, never a real campaign's actual
targeting."""

from __future__ import annotations

import pytest

from leadgen.campaigns.schema import ICPRules, TitleTierWeights
from leadgen.scoring.icp import check_exclusions, passes_minimum_score, score_lead
from leadgen.storage.models import Lead


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="enriched", created_at="t", updated_at="t")
    defaults.update(overrides)
    return Lead(**defaults)


def test_no_configured_dimensions_scores_100():
    result = score_lead(_lead(), ICPRules())
    assert result.score == 100
    assert result.matched_rules == []
    assert result.excluded_rules == []


def test_single_matching_dimension_scores_100():
    result = score_lead(_lead(industry="SaaS"), ICPRules(industry_in=["SaaS", "Fintech"]))
    assert result.score == 100
    assert result.matched_rules == ["industry_in"]


def test_single_failing_dimension_scores_0():
    result = score_lead(_lead(industry="Retail"), ICPRules(industry_in=["SaaS"]))
    assert result.score == 0
    assert result.excluded_rules == ["industry_in"]


def test_unknown_field_on_configured_dimension_counts_as_not_matched():
    result = score_lead(_lead(industry=None), ICPRules(industry_in=["SaaS"]))
    assert result.excluded_rules == ["industry_in"]


def test_company_size_range_both_bounds():
    rules = ICPRules(company_size_min=10, company_size_max=100)
    assert score_lead(_lead(company_size=50), rules).score == 100
    assert score_lead(_lead(company_size=5), rules).score == 0
    assert score_lead(_lead(company_size=500), rules).score == 0
    assert score_lead(_lead(company_size=None), rules).score == 0


def test_no_numeric_company_size_cutoff_by_default():
    """Confirmed: no numeric company-size threshold exists yet. With
    company_size_min/max left unset, the dimension is not applicable —
    score is unaffected regardless of how small/large company_size is."""
    rules = ICPRules()  # company_size_min/max both None, per current config
    assert score_lead(_lead(company_size=1), rules).score == 100
    assert score_lead(_lead(company_size=100000), rules).score == 100
    assert score_lead(_lead(company_size=None), rules).score == 100


def test_exclusion_equals_disqualifies_regardless_of_score():
    rules = ICPRules(industry_in=["SaaS"])
    lead = _lead(industry="SaaS", country="Cuba")
    result = score_lead(lead, rules, exclusions=[{"field": "country", "equals": "Cuba"}])
    assert result.score == 100  # score itself is unaffected...
    assert result.excluded_by_exclusion is True
    assert not passes_minimum_score(result, minimum_score=1)  # ...but the gate blocks it


def test_exclusion_in_list():
    excluded, reason = check_exclusions(
        _lead(country="Iran"), [{"field": "country", "in": ["Iran", "North Korea"]}]
    )
    assert excluded is True
    assert "country" in reason


def test_no_exclusion_match_passes_through():
    excluded, reason = check_exclusions(_lead(country="US"), [{"field": "country", "equals": "Cuba"}])
    assert excluded is False
    assert reason is None


def test_passes_minimum_score_boundary():
    result = score_lead(_lead(industry="SaaS"), ICPRules(industry_in=["SaaS"]))
    assert passes_minimum_score(result, minimum_score=100) is True
    assert passes_minimum_score(result, minimum_score=101) is False


# --- title tier hierarchy (confirmed requirement) ---------------------------


def _title_rules(**overrides) -> ICPRules:
    return ICPRules(
        title_keywords_primary=["Procurement Manager", "Buyer"],
        title_keywords_secondary=["Supply Chain Manager"],
        title_keywords_executive=["Founder", "CEO"],
        **overrides,
    )


def test_primary_title_match_gets_full_credit():
    result = score_lead(_lead(job_title="Senior Buyer"), _title_rules())
    assert result.title_tier_matched == "primary"
    assert result.matched_rules == ["title_keywords_primary"]
    assert result.score == 100


def test_secondary_title_match_gets_partial_credit_by_default():
    result = score_lead(_lead(job_title="Supply Chain Manager"), _title_rules())
    assert result.title_tier_matched == "secondary"
    assert result.matched_rules == ["title_keywords_secondary"]
    assert result.score == 50  # default TitleTierWeights().secondary == 0.5


def test_executive_title_match_gets_partial_credit_by_default():
    result = score_lead(_lead(job_title="Founder"), _title_rules())
    assert result.title_tier_matched == "executive"
    assert result.score == 50  # default TitleTierWeights().executive == 0.5


def test_primary_outranks_secondary_and_executive_by_default():
    weights = TitleTierWeights()
    assert weights.primary > weights.secondary
    assert weights.primary > weights.executive


def test_non_matching_title_scores_0_and_records_no_tier():
    result = score_lead(_lead(job_title="Marketing Director"), _title_rules())
    assert result.title_tier_matched is None
    assert result.excluded_rules == ["title_keywords"]
    assert result.score == 0


def test_title_tier_weights_are_configurable_not_hardcoded():
    custom_weights = TitleTierWeights(primary=1.0, secondary=0.8, executive=0.3)
    result = score_lead(_lead(job_title="Founder"), _title_rules(), title_tier_weights=custom_weights)
    assert result.score == 30


def test_word_boundary_matching_avoids_false_positive_substring():
    """Regression: naive substring matching would let the 2-letter
    exclusion keyword "IT" false-match inside "Digital" — word-boundary
    matching must not."""
    rules = ICPRules(title_keywords_primary=["IT"])
    result = score_lead(_lead(job_title="Digital Marketing Director"), rules)
    assert result.title_tier_matched is None
    assert result.score == 0


def test_word_boundary_matching_still_matches_whole_word():
    rules = ICPRules(title_keywords_primary=["IT"])
    result = score_lead(_lead(job_title="IT Manager"), rules)
    assert result.title_tier_matched == "primary"


# --- confirmed irrelevant-role exclusion list (contains_any) ---------------


_IRRELEVANT_ROLES_EXCLUSION = [
    {
        "field": "job_title",
        "contains_any": ["HR", "Recruiter", "IT", "Accountant", "Sales Representative", "Customer Service", "Administrative"],
    }
]


def test_irrelevant_role_hr_is_excluded():
    excluded, _ = check_exclusions(_lead(job_title="HR Manager"), _IRRELEVANT_ROLES_EXCLUSION)
    assert excluded is True


def test_irrelevant_role_it_does_not_false_match_digital():
    """Same false-positive risk as the inclusion side, for the exact
    confirmed exclusion list."""
    excluded, _ = check_exclusions(_lead(job_title="Digital Marketing Director"), _IRRELEVANT_ROLES_EXCLUSION)
    assert excluded is False


def test_irrelevant_role_it_excludes_whole_word():
    excluded, _ = check_exclusions(_lead(job_title="IT Support Specialist"), _IRRELEVANT_ROLES_EXCLUSION)
    assert excluded is True


def test_relevant_procurement_title_is_not_excluded():
    excluded, _ = check_exclusions(_lead(job_title="Procurement Manager"), _IRRELEVANT_ROLES_EXCLUSION)
    assert excluded is False


def test_irrelevant_role_exclusion_combined_with_title_match_still_blocks():
    """Exclusions always win regardless of score, per existing behavior —
    confirms the confirmed exclusion list actually disqualifies even a
    lead whose title otherwise matches a primary tier keyword."""
    rules = ICPRules(title_keywords_primary=["Manager"])
    result = score_lead(_lead(job_title="HR Manager"), rules, exclusions=_IRRELEVANT_ROLES_EXCLUSION)
    assert result.excluded_by_exclusion is True
    assert not passes_minimum_score(result, minimum_score=1)


# --- confirmed 2026-09-01 title-priority hierarchy --------------------------
# "Relevance determines eligibility. Seniority determines priority only
# after the role is relevant." Real production data (a Senior VP of Public
# Relations scoring as an approved executive) proved the old separate
# "executive" tier let seniority alone qualify an irrelevant function. Fix:
# the explicitly-approved executive titles are folded into title_keywords_
# primary (First Priority, same weight as procurement/supply chain/
# packaging) instead of a separate lower-weighted tier; Second Priority
# (Operations/Product/Brand/General Manager) is title_keywords_secondary.
# title_keywords_executive is no longer populated by real config (still
# supported structurally - existing tests above prove the engine itself is
# unchanged) but MUST always stay empty in a correct real-shaped config,
# since nothing should ever be scored there again.


def _confirmed_hierarchy_rules(**overrides) -> ICPRules:
    """Mirrors config/campaigns.yaml's real, shared title hierarchy — not
    the full real list (kept short/focused for the test), but the same
    STRUCTURE: approved executives folded into primary alongside the
    functional First Priority roles, Second Priority in secondary, nothing
    in executive."""
    defaults = dict(
        title_keywords_primary=[
            "Founder", "Co-Founder", "Owner", "CEO", "President",
            "Procurement Manager", "Purchasing Manager", "Procurement Director",
            "Supply Chain Manager", "Supply Chain Director", "Director of Supply Chain",
            "Packaging Manager", "Packaging Procurement",
        ],
        title_keywords_secondary=[
            "Operations Manager", "Operations Director", "Director of Operations",
            "Product Manager", "Brand Manager", "General Manager",
        ],
        title_keywords_executive=[],
    )
    defaults.update(overrides)
    return ICPRules(**defaults)


_IRRELEVANT_EXCLUSIONS = [
    {"field": "job_title", "contains_any": ["HR", "Recruiter", "IT", "Accountant", "Sales Representative", "Customer Service", "Administrative"]}
]


def _tier_of(job_title: str) -> str | None:
    result = score_lead(_lead(job_title=job_title), _confirmed_hierarchy_rules(), exclusions=_IRRELEVANT_EXCLUSIONS)
    return result.title_tier_matched


def _eligible(job_title: str) -> bool:
    """A title is "eligible" on the title dimension if it matched a tier
    at all and wasn't independently excluded — score alone isn't the right
    signal here since industry/geography (unset in these tests) also feed
    the total score."""
    result = score_lead(_lead(job_title=job_title), _confirmed_hierarchy_rules(), exclusions=_IRRELEVANT_EXCLUSIONS)
    return result.title_tier_matched is not None and not result.excluded_by_exclusion


@pytest.mark.parametrize("title", ["Founder", "Owner", "Co-Founder"])
def test_founder_owner_cofounder_eligible_first_priority(title):
    assert _tier_of(title) == "primary"


@pytest.mark.parametrize("title", ["CEO", "President"])
def test_ceo_president_eligible_first_priority(title):
    assert _tier_of(title) == "primary"


@pytest.mark.parametrize("title", ["Procurement Manager", "Purchasing Manager"])
def test_procurement_purchasing_manager_eligible_first_priority(title):
    assert _tier_of(title) == "primary"


@pytest.mark.parametrize("title", ["Supply Chain Manager", "Supply Chain Director", "Director of Supply Chain"])
def test_supply_chain_manager_director_eligible_first_priority(title):
    assert _tier_of(title) == "primary"


@pytest.mark.parametrize("title", ["Packaging Manager", "Packaging Procurement"])
def test_packaging_manager_and_packaging_procurement_eligible_first_priority(title):
    assert _tier_of(title) == "primary"


@pytest.mark.parametrize("title", ["Operations Manager", "Operations Director", "Director of Operations"])
def test_operations_manager_director_eligible_second_priority(title):
    assert _tier_of(title) == "secondary"


def test_product_manager_eligible_second_priority():
    assert _tier_of("Product Manager") == "secondary"


def test_brand_manager_eligible_second_priority():
    assert _tier_of("Brand Manager") == "secondary"


def test_general_manager_eligible_second_priority():
    assert _tier_of("General Manager") == "secondary"


# --- the actual bug: seniority alone must never qualify an irrelevant role --


def test_senior_vp_public_relations_not_eligible():
    """The exact real production case that prompted this fix."""
    assert _tier_of("Senior Vice President of Public Relations") is None
    assert _eligible("Senior Vice President of Public Relations") is False


def test_vp_finance_not_eligible():
    assert _tier_of("VP Finance") is None
    assert _eligible("VP Finance") is False


def test_director_hr_not_eligible():
    assert _tier_of("Director HR") is None
    assert _eligible("Director HR") is False  # also independently excluded by the HR rule


def test_chief_information_officer_not_eligible():
    assert _tier_of("Chief Information Officer") is None
    assert _eligible("Chief Information Officer") is False


@pytest.mark.parametrize("title", [
    "Senior Vice President of Engineering",
    "VP Legal",
    "Director of Facilities",
    "Head of Customer Support",
    "Senior Administrative Assistant",
])
def test_senior_irrelevant_roles_not_eligible_merely_from_seniority_wording(title):
    """VP/SVP/Director/Head/Senior alone, with no approved function
    attached, must never qualify - the core rule under test."""
    assert _tier_of(title) is None


# --- a relevant Director/VP title still qualifies when its function is ---
# approved - seniority wording doesn't disqualify a genuinely relevant role


@pytest.mark.parametrize("title,expected_tier", [
    ("Procurement Director", "primary"),
    ("Supply Chain Director", "primary"),
    ("Operations Director", "secondary"),
])
def test_relevant_director_titles_eligible_at_the_correct_tier(title, expected_tier):
    assert _tier_of(title) == expected_tier


def test_vp_supply_chain_still_eligible_first_priority():
    """A VP-level title with a First Priority function attached still
    qualifies at that function's tier - seniority wording doesn't strip a
    genuinely relevant role of its eligibility, it just isn't what GRANTS
    eligibility on its own."""
    rules = _confirmed_hierarchy_rules(
        title_keywords_primary=_confirmed_hierarchy_rules().title_keywords_primary + ["VP Supply Chain"]
    )
    result = score_lead(_lead(job_title="VP Supply Chain"), rules)
    assert result.title_tier_matched == "primary"


def test_first_priority_outranks_second_priority_in_score():
    weights = TitleTierWeights()
    primary_result = score_lead(_lead(job_title="Founder"), _confirmed_hierarchy_rules())
    secondary_result = score_lead(_lead(job_title="Operations Manager"), _confirmed_hierarchy_rules())
    assert primary_result.score > secondary_result.score
    assert weights.primary > weights.secondary


# --- title_keywords_executive: only COO, everything else in primary --------


def test_real_campaigns_yaml_executive_tier_holds_only_coo():
    """The client's confirmed First Priority list already includes every
    approved executive title (Founder/Owner/Co-Founder/CEO/President) at
    primary weight. A 2026-09-01 follow-up restored COO — a relevant
    senior operational decision-maker, but NOT one of the explicitly
    confirmed First Priority titles — to title_keywords_executive
    specifically so it stays valid without outranking First Priority.
    Nothing else belongs in this tier: any other bare seniority word
    silently re-qualifying here would resurrect the original bug."""
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns

    _, campaigns = load_campaigns(Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml")
    for campaign in campaigns:
        assert campaign.icp_rules.title_keywords_executive == ["COO"], campaign.campaign_id
        for approved_executive in ("Founder", "Co-Founder", "Owner", "CEO", "President"):
            assert approved_executive in campaign.icp_rules.title_keywords_primary, campaign.campaign_id
            assert approved_executive not in campaign.icp_rules.title_keywords_executive, campaign.campaign_id


def test_real_campaigns_yaml_coo_does_not_outrank_first_priority():
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns

    _, campaigns = load_campaigns(Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml")
    campaign = campaigns[0]
    coo_result = score_lead(_lead(job_title="COO", country="United States"), campaign.icp_rules, campaign.exclusions)
    founder_result = score_lead(_lead(job_title="Founder", country="United States"), campaign.icp_rules, campaign.exclusions)
    assert coo_result.title_tier_matched == "executive"
    assert founder_result.title_tier_matched == "primary"
    assert founder_result.score >= coo_result.score


def test_real_campaigns_yaml_supply_chain_is_first_priority_operations_is_second():
    """Regression for the specific tier PROMOTION the client confirmed:
    Supply Chain moved from Second to First Priority; Operations stayed
    Second Priority - these must not be conflated."""
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns

    _, campaigns = load_campaigns(Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml")
    for campaign in campaigns:
        rules = campaign.icp_rules
        assert any("Supply Chain" in k for k in rules.title_keywords_primary), campaign.campaign_id
        assert not any("Supply Chain" in k for k in rules.title_keywords_secondary), campaign.campaign_id
        assert any("Operations" in k for k in rules.title_keywords_secondary), campaign.campaign_id
        assert not any("Operations" in k for k in rules.title_keywords_primary), campaign.campaign_id


def test_real_campaigns_yaml_senior_vp_public_relations_scores_below_a_title_match():
    """End-to-end proof against the ACTUAL shipped config, not just a
    synthetic fixture: the real production bug case must score strictly
    lower than a genuinely relevant title, for the same otherwise-matching
    lead."""
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns

    _, campaigns = load_campaigns(Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml")
    campaign = campaigns[0]

    irrelevant = _lead(job_title="Senior Vice President of Public Relations", country="United States", industry="Cosmetics & Beauty")
    relevant = _lead(job_title="Procurement Manager", country="United States", industry="Cosmetics & Beauty")

    irrelevant_result = score_lead(irrelevant, campaign.icp_rules, campaign.exclusions)
    relevant_result = score_lead(relevant, campaign.icp_rules, campaign.exclusions)

    assert irrelevant_result.title_tier_matched is None
    assert relevant_result.title_tier_matched == "primary"
    assert relevant_result.score > irrelevant_result.score


# --- wording/synonym coverage (2026-09-02): equivalent forms of an ---------
# already-approved title must score identically, at the scoring layer


@pytest.mark.parametrize("title", ["CEO", "Chief Executive Officer"])
def test_ceo_and_chief_executive_officer_score_the_same_tier(title):
    assert _tier_of(title) == "primary"


def test_ceo_and_chief_executive_officer_produce_identical_scores():
    ceo_result = score_lead(_lead(job_title="CEO"), _confirmed_hierarchy_rules())
    spelled_out_result = score_lead(_lead(job_title="Chief Executive Officer"), _confirmed_hierarchy_rules())
    assert ceo_result.score == spelled_out_result.score
    assert ceo_result.title_tier_matched == spelled_out_result.title_tier_matched == "primary"


def test_coo_and_chief_operating_officer_score_the_same_tier():
    """Against the real shipped config specifically, since COO only lives
    in title_keywords_executive there (unlike the synthetic fixture)."""
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns

    _, campaigns = load_campaigns(Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml")
    campaign = campaigns[0]

    coo_result = score_lead(_lead(job_title="COO"), campaign.icp_rules, campaign.exclusions)
    spelled_out_result = score_lead(_lead(job_title="Chief Operating Officer"), campaign.icp_rules, campaign.exclusions)

    assert coo_result.title_tier_matched == spelled_out_result.title_tier_matched == "executive"
    assert coo_result.score == spelled_out_result.score


def test_founder_and_co_founder_hyphen_variant_both_remain_primary():
    assert _tier_of("Co-Founder") == "primary"
    assert _tier_of("Co Founder") == "primary"  # hyphen/space wording variant


def test_real_hail_and_cotton_case_chief_executive_officer_scores_primary_end_to_end():
    """The real production finding: a genuinely verified 'Chief Executive
    Officer' contact must score primary against the actual shipped config,
    not just a synthetic fixture — this is the exact case that was
    previously silently dropped at Phase 1 (see
    tests/test_campaign_eligibility.py's companion regression) before ever
    reaching this scoring stage."""
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns

    _, campaigns = load_campaigns(Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml")
    campaign = campaigns[0]

    result = score_lead(
        _lead(job_title="Chief Executive Officer", country="United States", industry="Cosmetics & Beauty"),
        campaign.icp_rules, campaign.exclusions,
    )
    assert result.title_tier_matched == "primary"
    assert result.score == 100


def test_synonym_coverage_does_not_admit_unrelated_chief_titles():
    """Boundary: CFO/CIO/CMO etc. must remain unmatched - only the two
    confirmed abbreviation<->full-form pairs (CEO, COO) are recognized."""
    for title in ("Chief Financial Officer", "Chief Information Officer", "Chief Marketing Officer"):
        assert _tier_of(title) is None
