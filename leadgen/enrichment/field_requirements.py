# CLAUDE.md §3 Phase 2 / §11A / §11B. Computes the minimum field set an
# enrichment call is allowed to request for a given lead. Two inputs, both
# scoped to the lead's candidate_campaign_ids from
# leadgen/campaigns/eligibility.py (Phase 1) — NOT to an assigned campaign,
# which does not exist yet at this point in the pipeline:
#
#   1. fields any candidate campaign's icp_rules still needs to score that
#      lead (drawn from config/data_policy.yaml's allow-list, plus any
#      extra field a specific candidate campaign explicitly declares)
#   2. fields required unconditionally regardless of campaign — email
#      selection, email verification, suppression, and the default Sheet
#      export schema (leadgen/export/sheet_schema.py)
#
# Fields already present on the lead are excluded from both sets — enrich.py
# must not call a provider for a field the lead already has, and must not
# request a field with no listed purpose. If the resulting required-set is
# empty, enrich.py makes no call at all for that lead.

from __future__ import annotations

from leadgen.campaigns.schema import Campaign, DataPolicyConfig
from leadgen.storage.models import Lead

# Only email selection/verification are truly unconditional — needed no
# matter which candidate campaign eventually wins, since a lead can't be
# verified or exported without them. Deliberately NOT "everything whose
# purposes include export": every field in data_policy.yaml is exported by
# the default Sheet schema, so that would make candidate-campaign scoping
# meaningless. Suppression is intentionally excluded too: the current
# leadgen/suppression/suppression_list.py only checks email/domain, both
# already covered here — it doesn't require fetching country, etc.
_UNIVERSAL_PURPOSES = {"email_selection", "email_verification"}

# Maps an ICPRules dimension to the Lead field it depends on. Generic
# infrastructure, not a business rule: it says "if a campaign's config uses
# this dimension, this is the field that answers it" — it does not say
# which values any campaign requires.
_ICP_DIMENSION_TO_FIELD = {
    "industry_in": "industry",
    "company_size_range": "company_size",
    "title_keywords": "job_title",
    "geography_in": "country",
}


def _icp_fields_for_campaign(campaign: Campaign) -> set[str]:
    rules = campaign.icp_rules
    fields: set[str] = set()
    if rules.industry_in:
        fields.add(_ICP_DIMENSION_TO_FIELD["industry_in"])
    if rules.company_size_min is not None or rules.company_size_max is not None:
        fields.add(_ICP_DIMENSION_TO_FIELD["company_size_range"])
    if rules.title_keywords_primary or rules.title_keywords_secondary or rules.title_keywords_executive:
        fields.add(_ICP_DIMENSION_TO_FIELD["title_keywords"])
    if rules.geography_in:
        fields.add(_ICP_DIMENSION_TO_FIELD["geography_in"])
    return fields


def compute_required_fields(
    lead: Lead,
    candidate_campaigns: list[Campaign],
    data_policy: DataPolicyConfig,
) -> list[str]:
    """Fields still missing on `lead` that are required either
    unconditionally (email selection/verification) or by at least one
    candidate campaign's configured icp_rules dimensions. Every returned
    field is present in data_policy.fields — nothing outside the §11A
    allow-list is ever requested. Returns [] (no enrichment call warranted)
    once every relevant field is already populated."""
    universal = {
        field_name
        for field_name, purposes in data_policy.fields.items()
        if _UNIVERSAL_PURPOSES & set(purposes)
    }

    candidate_driven: set[str] = set()
    for campaign in candidate_campaigns:
        candidate_driven |= _icp_fields_for_campaign(campaign)

    requested = (universal | candidate_driven) & set(data_policy.fields.keys())

    missing = {
        field_name for field_name in requested if not getattr(lead, field_name, None)
    }
    return sorted(missing)
