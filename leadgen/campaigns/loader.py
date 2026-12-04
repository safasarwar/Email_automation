"""Loads config/*.yaml into the dataclasses defined in
leadgen/campaigns/schema.py (CLAUDE.md §4). Parsing and shape-checking
only — no policy validation here (§20/§21 checks live in
leadgen/campaigns/validate.py). Source of truth is the YAML files; adding
or changing a campaign never requires touching pipeline code.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import yaml

from leadgen.campaigns.schema import (
    ApifyPaidBudgetConfig,
    Campaign,
    CostPolicyConfig,
    CostPolicyProvider,
    DataPolicyConfig,
    HunterIndustryMappingConfig,
    ICPRules,
    LeadsFinderKeywords,
    LocationCoverageConfig,
    MailboxDistributionEntry,
    LaNaicsIndustryMappingConfig,
    OsmIndustryMappingConfig,
    OvertureGeographyBboxConfig,
    ApifyIndustryMappingConfig,
    OvertureIndustryMappingConfig,
    PipelineConfig,
    RetryConfig,
    StateCoverageConfig,
    TemplateIds,
    TitleTierWeights,
)


class ConfigLoadError(Exception):
    """Raised when a config file is missing, unreadable, or malformed."""


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        raise ConfigLoadError(f"config file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        try:
            data = yaml.safe_load(f)
        except yaml.YAMLError as exc:
            raise ConfigLoadError(f"invalid YAML in {path}: {exc}") from exc
    if data is None:
        raise ConfigLoadError(f"config file is empty: {path}")
    if not isinstance(data, dict):
        raise ConfigLoadError(f"{path}: expected a mapping at the top level")
    return data


def load_campaigns(path: Path) -> tuple[int, list[Campaign]]:
    data = _read_yaml(path)

    config_version = data.get("config_version")
    if config_version is None:
        raise ConfigLoadError(f"{path}: missing top-level config_version")

    campaigns: list[Campaign] = []
    for entry in data.get("campaigns", []) or []:
        if "campaign_id" not in entry:
            raise ConfigLoadError(f"{path}: a campaign entry is missing campaign_id")

        icp_rules_raw = entry.get("icp_rules") or {}
        template_ids_raw = entry.get("template_ids") or {}
        leadsfinder_raw = entry.get("leadsfinder_keywords")
        leadsfinder_keywords = None
        if leadsfinder_raw:
            leadsfinder_keywords = LeadsFinderKeywords(
                company_keyword_includes=list(leadsfinder_raw.get("company_keyword_includes") or []),
                company_name_includes=list(leadsfinder_raw.get("company_name_includes") or []),
                stamp_industry=leadsfinder_raw.get("stamp_industry", "") or "",
            )

        campaigns.append(
            Campaign(
                campaign_id=entry["campaign_id"],
                campaign_name=entry.get("campaign_name", ""),
                domain=entry.get("domain", ""),
                google_sheet_id=entry.get("google_sheet_id", ""),
                sheet_tab=entry.get("sheet_tab", ""),
                priority=entry.get("priority", 0),
                active=bool(entry.get("active", False)),
                config_version=entry.get("config_version", config_version),
                mailboxes=list(entry.get("mailboxes") or []),
                icp_rules=ICPRules(
                    industry_in=list(icp_rules_raw.get("industry_in") or []),
                    company_size_min=icp_rules_raw.get("company_size_min"),
                    company_size_max=icp_rules_raw.get("company_size_max"),
                    title_keywords_primary=list(icp_rules_raw.get("title_keywords_primary") or []),
                    title_keywords_secondary=list(icp_rules_raw.get("title_keywords_secondary") or []),
                    title_keywords_executive=list(icp_rules_raw.get("title_keywords_executive") or []),
                    geography_in=list(icp_rules_raw.get("geography_in") or []),
                ),
                minimum_score=entry.get("minimum_score", 0),
                exclusions=list(entry.get("exclusions") or []),
                template_ids=TemplateIds(
                    subject_template_id=template_ids_raw.get("subject_template_id", ""),
                    body_template_id=template_ids_raw.get("body_template_id", ""),
                    sequence_id=template_ids_raw.get("sequence_id", ""),
                ),
                leadsfinder_keywords=leadsfinder_keywords,
            )
        )

    evidence = data.get("evidence_matching") or {}
    if bool(evidence.get("broad_campaigns_use_specialist_vocabulary", False)):
        campaigns = with_industry_evidence_terms(campaigns)
    if bool(evidence.get("plural_and_compound_terms", False)):
        campaigns = [dataclasses.replace(c, evidence_plural_and_compound=True) for c in campaigns]
    qualification = data.get("qualification") or {}
    campaigns = [dataclasses.replace(
        c, require_approved_title=bool(qualification.get("require_approved_title", True)),
        require_business_evidence=bool(qualification.get("require_business_evidence_for_keyword_sourced_leads", False)
                                       or qualification.get("require_business_evidence_for_all_leads", False)),
        require_business_evidence_for_all=bool(qualification.get("require_business_evidence_for_all_leads", False)),
    ) for c in campaigns]
    campaigns = with_source_restrictions(campaigns, data.get("source_restrictions") or {})
    return config_version, campaigns


def with_source_restrictions(campaigns: list[Campaign], restrictions: dict) -> list[Campaign]:
    """source_restrictions {lead source: [campaign ids it may go to]} ->
    Campaign.excluded_lead_sources on every OTHER campaign. An unknown
    campaign id is a configuration error (fail at startup, never silently)."""
    ids = {c.campaign_id for c in campaigns}
    excluded: dict[str, list[str]] = {c.campaign_id: [] for c in campaigns}
    for source, allowed in restrictions.items():
        allowed = list(allowed or [])
        unknown = sorted(set(allowed) - ids)
        if unknown or not allowed:
            raise ValueError(f"source_restrictions.{source}: unknown or empty campaign list {unknown or allowed}")
        for cid in ids - set(allowed):
            excluded[cid].append(str(source))
    return [dataclasses.replace(c, excluded_lead_sources=tuple(sorted(excluded[c.campaign_id]))) for c in campaigns]


def with_industry_evidence_terms(campaigns: list[Campaign]) -> list[Campaign]:
    """Campaign.industry_evidence_terms for every campaign (2026-10-28): the
    specialist vocabularies keyed by the industry each specialist stamps,
    restricted to the campaign's own industry_in. Pure; config-derived."""
    by_industry: dict[str, list[str]] = {}
    for c in campaigns:
        kw = c.leadsfinder_keywords
        if kw is not None and kw.stamp_industry:
            by_industry.setdefault(kw.stamp_industry, []).extend(
                [*kw.company_keyword_includes, *kw.company_name_includes])
    return [
        dataclasses.replace(c, industry_evidence_terms=tuple(
            (industry, tuple(dict.fromkeys(terms)))
            for industry, terms in sorted(by_industry.items()) if industry in (c.icp_rules.industry_in or [])
        ))
        for c in campaigns
    ]


def load_pipeline_config(path: Path) -> PipelineConfig:
    data = _read_yaml(path)
    retry_raw = data.get("retry") or {}
    title_weights_raw = data.get("title_tier_weights") or {}

    distribution = [
        MailboxDistributionEntry(
            domains=item["domains"],
            mailboxes_per_domain=item["mailboxes_per_domain"],
        )
        for item in data.get("expected_mailbox_distribution") or []
    ]

    try:
        return PipelineConfig(
            pipeline_version=data["pipeline_version"],
            expected_campaign_count=data["expected_campaign_count"],
            expected_total_mailboxes=data["expected_total_mailboxes"],
            expected_mailbox_distribution=distribution,
            allow_shared_sheet_ids=bool(data.get("allow_shared_sheet_ids", False)),
            email_verification_ttl_days=data.get("email_verification_ttl_days", 30),
            retry=RetryConfig(
                max_attempts=retry_raw.get("max_attempts", 5),
                base_delay_seconds=retry_raw.get("base_delay_seconds", 1),
                max_delay_seconds=retry_raw.get("max_delay_seconds", 60),
            ),
            dry_run_default=bool(data.get("dry_run_default", True)),
            title_tier_weights=TitleTierWeights(
                primary=title_weights_raw.get("primary", 1.0),
                secondary=title_weights_raw.get("secondary", 0.5),
                executive=title_weights_raw.get("executive", 0.5),
            ),
            target_leads_per_mailbox_per_day=data.get("target_leads_per_mailbox_per_day", 6),
            working_days_per_week=data.get("working_days_per_week", 5),
            inventory_reserve_multiplier=data.get("inventory_reserve_multiplier", 0.0),
            min_sourcing_units_per_deficient_campaign=data.get("min_sourcing_units_per_deficient_campaign", 1),
            leadsfinder_keyword_max_items_per_campaign=data.get("leadsfinder_keyword_max_items_per_campaign", 15),
            verification_mode=data.get("verification_mode", "provider_chain"),
            allow_local_evidence_export=bool(data.get("allow_local_evidence_export", False)),
            requalify_waiting_pairs_at_outreach=bool(data.get("requalify_waiting_pairs_at_outreach", False)),
            one_campaign_per_lead_per_day=bool(data.get("one_campaign_per_lead_per_day", True)),
            location_unit_retry_limit=max(int(data.get("location_unit_retry_limit", 0)), 0),
            location_unit_retry_cooldown_days=max(int(data.get("location_unit_retry_cooldown_days", 7)), 0),
        )
    except KeyError as exc:
        raise ConfigLoadError(f"{path}: missing required key {exc}") from exc


def load_cost_policy(path: Path) -> CostPolicyConfig:
    data = _read_yaml(path)
    providers_raw = data.get("providers") or {}
    providers = {
        name: CostPolicyProvider(
            enabled=bool(entry.get("enabled", False)),
            approved=bool(entry.get("approved", False)),
            cost_tier=entry.get("cost_tier", "unknown"),
            paid_usage_authorized=bool(entry.get("paid_usage_authorized", False)),
            notes=entry.get("notes", ""),
            quota_pools=list(entry.get("quota_pools") or []),
            quota_account=entry.get("quota_account"),
        )
        for name, entry in providers_raw.items()
    }
    budgets_raw = data.get("apify_paid_budgets") or {}
    apify_paid_budgets = {
        key: ApifyPaidBudgetConfig(
            account_label=entry["account_label"],
            enabled=bool(entry.get("enabled", False)),
            period_start_date=entry["period_start_date"],
            period_length_days=int(entry["period_length_days"]),
            monthly_budget_usd=float(entry["monthly_budget_usd"]),
            reserve_usd=float(entry["reserve_usd"]),
            max_spend_per_actor_run_usd=float(entry["max_spend_per_actor_run_usd"]),
            max_spend_per_workflow_run_usd=float(entry["max_spend_per_workflow_run_usd"]),
            daily_spend_limit_usd=float(entry["daily_spend_limit_usd"]),
            max_actor_runs_per_workflow=int(entry["max_actor_runs_per_workflow"]),
            notes=entry.get("notes", ""),
        )
        for key, entry in budgets_raw.items()
    }
    return CostPolicyConfig(providers=providers, apify_paid_budgets=apify_paid_budgets)


def load_data_policy(path: Path) -> DataPolicyConfig:
    data = _read_yaml(path)
    return DataPolicyConfig(
        fields={k: list(v) for k, v in (data.get("fields") or {}).items()},
        optional_fields={
            k: list(v) for k, v in (data.get("optional_fields") or {}).items()
        },
    )


def load_location_coverage_config(path: Path) -> LocationCoverageConfig:
    """Parsing/shape-checking only, same as every other load_* here — NOT
    the "starting_state must actually be set and valid" business check,
    which is leadgen/sourcing/location_coverage.py's job (parallel to how
    §20/§21 checks live in campaigns/validate.py, not here). A missing
    starting_state parses fine as None; it is the CALLER (select_next_
    sourcing_location) that must refuse to guess one."""
    data = _read_yaml(path)
    states = [
        StateCoverageConfig(
            state=entry["state"],
            cities=list(entry.get("cities") or []),
        )
        for entry in data.get("states", []) or []
        if "state" in entry
    ]
    return LocationCoverageConfig(
        country=data.get("country", ""),
        starting_state=data.get("starting_state") or None,
        states=states,
        tracking_google_sheet_id=data.get("tracking_google_sheet_id", ""),
        tracking_sheet_tab=data.get("tracking_sheet_tab", "Coverage"),
    )


def load_hunter_industry_mapping(path: Path) -> HunterIndustryMappingConfig:
    """Parsing only — no requirement that any entry exist (CLAUDE.md: an
    empty mapping is a valid, currently-real state, never an error here).
    Each value is normalized to a list so a human can write either a single
    string or a list in the YAML without the loader silently dropping data
    either way; nothing here invents or guesses a Hunter taxonomy string
    that was not literally present in the file."""
    data = _read_yaml(path)
    raw_mapping = data.get("mapping") or {}
    mapping = {
        canonical_industry: (list(value) if isinstance(value, list) else [value])
        for canonical_industry, value in raw_mapping.items()
    }
    return HunterIndustryMappingConfig(mapping=mapping)


def load_osm_industry_mapping(path: Path) -> OsmIndustryMappingConfig:
    """Mirrors load_hunter_industry_mapping() exactly, for OpenStreetMap's
    shop=* tag vocabulary — see OsmIndustryMappingConfig's docstring."""
    data = _read_yaml(path)
    raw_mapping = data.get("mapping") or {}
    mapping = {
        canonical_industry: (list(value) if isinstance(value, list) else [value])
        for canonical_industry, value in raw_mapping.items()
    }
    return OsmIndustryMappingConfig(mapping=mapping)


def load_la_naics_industry_mapping(path: Path) -> LaNaicsIndustryMappingConfig:
    """Mirrors load_osm_industry_mapping() exactly, for the LA Office of
    Finance open-data business registry's NAICS vocabulary — see
    LaNaicsIndustryMappingConfig's docstring."""
    data = _read_yaml(path)
    raw_mapping = data.get("mapping") or {}
    mapping = {
        canonical_industry: (list(value) if isinstance(value, list) else [value])
        for canonical_industry, value in raw_mapping.items()
    }
    return LaNaicsIndustryMappingConfig(mapping=mapping)


def load_overture_industry_mapping(path: Path) -> OvertureIndustryMappingConfig:
    """Mirrors load_osm_industry_mapping() exactly, for Overture Places'
    categories.primary vocabulary — see OvertureIndustryMappingConfig's
    docstring."""
    data = _read_yaml(path)
    raw_mapping = data.get("mapping") or {}
    mapping = {
        canonical_industry: (list(value) if isinstance(value, list) else [value])
        for canonical_industry, value in raw_mapping.items()
    }
    return OvertureIndustryMappingConfig(
        mapping=mapping, require_name_evidence=list(data.get("require_name_evidence") or []),
    )


def load_apify_industry_mapping(path: Path) -> ApifyIndustryMappingConfig:
    """Mirrors load_overture_industry_mapping() exactly, for pipelinelabs/
    leads-finder-with-emails-apollo-lusha-zoominfo's own
    companyIndustryIncludes vocabulary — see ApifyIndustryMappingConfig's
    docstring."""
    data = _read_yaml(path)
    raw_mapping = data.get("mapping") or {}
    mapping = {
        canonical_industry: (list(value) if isinstance(value, list) else [value])
        for canonical_industry, value in raw_mapping.items()
    }
    return ApifyIndustryMappingConfig(mapping=mapping)


def load_overture_geography_bbox(path: Path) -> OvertureGeographyBboxConfig:
    """config/overture_geography_bbox.yaml's real numeric bounding boxes —
    see OvertureGeographyBboxConfig's docstring. A city/area with no entry
    here simply has no Overture-based fallback for that location; it is
    never approximated or invented."""
    data = _read_yaml(path)
    raw_bbox = data.get("bbox") or {}
    bbox = {
        city: tuple(float(v) for v in coords)
        for city, coords in raw_bbox.items()
        if isinstance(coords, list) and len(coords) == 4
    }
    return OvertureGeographyBboxConfig(bbox=bbox)


def load_company_discovery_source_priority(path: Path) -> list[str]:
    """config/company_discovery_sources.yaml's `priority` list (2026-09-14) —
    the CONFIG-DRIVEN order leadgen/sourcing/hunter_location_source.py's
    plan_fallback_aware_sourcing_for_location() tries company-discovery
    sources in. Parsing only — an empty/missing `priority` key returns an
    empty list (never invented), which callers should treat the same as
    "no configured order" (falling back to their own documented default,
    e.g. DEFAULT_SOURCE_PRIORITY), never guessed here."""
    data = _read_yaml(path)
    return list(data.get("priority") or [])
