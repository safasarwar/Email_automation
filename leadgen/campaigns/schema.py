"""Configuration schemas for campaigns, pipeline settings, cost policy, and
data policy (CLAUDE.md §4, §12B, §11A, §20/§21).

Pure data shapes only — parsing lives in leadgen/campaigns/loader.py,
validation in leadgen/campaigns/validate.py. campaign_id is the stable key
referenced everywhere downstream (leads, assignments, exports).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ICPRules:
    """title_keywords_* is tiered rather than one flat list (confirmed
    requirement: "do not treat all titles as equally strong matches").
    primary = highest-relevance buying roles (procurement/purchasing/
    packaging); secondary = supply-chain/operations roles; executive =
    founder/owner/C-level, particularly relevant at smaller companies
    where purchasing may be handled directly by leadership — though no
    company-size threshold exists yet to condition that automatically, so
    today executive is just its own tier, weighted via
    PipelineConfig.title_tier_weights."""

    industry_in: list[str] = field(default_factory=list)
    company_size_min: int | None = None
    company_size_max: int | None = None
    title_keywords_primary: list[str] = field(default_factory=list)
    title_keywords_secondary: list[str] = field(default_factory=list)
    title_keywords_executive: list[str] = field(default_factory=list)
    geography_in: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TemplateIds:
    subject_template_id: str = ""
    body_template_id: str = ""
    sequence_id: str = ""


@dataclass(frozen=True)
class LeadsFinderKeywords:
    """Optional per-campaign config (2026-09-11) for the KEYWORD
    leads-finder source (leadgen/sourcing/leadsfinder_keyword_source.py) —
    the method the client used manually for soap/e-liquid, now wired into
    the daily deficit cycle for the specialist campaigns (05/06/07/08).

    `company_keyword_includes` / `company_name_includes` are passed straight
    to the pipelinelabs/leads-finder Actor's `companyKeywordIncludes` /
    `companyNameIncludes` filters (config/apify_actors.yaml). The Actor's
    `emailStatusIncludes: ["verified"]` and USA geography are applied by the
    adapter, not configured here. Every returned email STILL passes through
    the project's own verification chain — the Actor's "verified" is Apollo/
    Lusha/ZoomInfo's, never this project's VERIFIED state (CLAUDE.md §12A).

    `stamp_industry` is the single canonical industry
    (leadgen/scoring/icp.py's exact-string `industry_in` vocabulary) every
    RawLead from this search is stamped with — evidence-based, because the
    keyword/name filter IS that product concept (e.g. e-liquid -> "Vape &
    E-Cigarette"). It MUST be one of the campaign's own `icp_rules.
    industry_in` entries (leadgen/campaigns/validate.py enforces this).

    A campaign with no `leadsfinder_keywords` block simply does not use this
    source (leadsfinder_keywords stays None) — the broad campaigns
    (01-04) deliberately have none (no single product keyword for a
    12-23-industry ICP)."""

    company_keyword_includes: list[str] = field(default_factory=list)
    company_name_includes: list[str] = field(default_factory=list)
    stamp_industry: str = ""


@dataclass(frozen=True)
class Campaign:
    campaign_id: str
    campaign_name: str
    domain: str
    google_sheet_id: str
    sheet_tab: str
    priority: int
    active: bool
    config_version: int
    mailboxes: list[str]
    icp_rules: ICPRules
    minimum_score: int
    exclusions: list
    template_ids: TemplateIds
    leadsfinder_keywords: LeadsFinderKeywords | None = None
    # 2026-10-28, DERIVED by loader.load_campaigns() from campaigns.yaml's
    # evidence_matching block (never written per campaign):
    #   industry_evidence_terms - only with broad_campaigns_use_specialist_
    #     vocabulary on: for each industry in this campaign's industry_in that
    #     some specialist stamps, that specialist's vocabulary,
    #     ((industry, (term, ...)), ...); the router's evidence gate then also
    #     accepts a weak-provenance lead whose name/domain names one of them.
    #   evidence_plural_and_compound - plural_and_compound_terms on: that gate
    #     uses text_matching.evidence_term_matches instead of whole words.
    industry_evidence_terms: tuple[tuple[str, tuple[str, ...]], ...] = ()
    evidence_plural_and_compound: bool = False
    # 2026-10-30, DERIVED from campaigns.yaml's qualification block:
    #   require_approved_title - False: a contact's job title no longer rules
    #     a campaign out (Phase 1) or fails the router's title gate; the
    #     configured exclusions (HR, recruiter, IT, ...) still apply and the
    #     title still counts in the score.
    #   require_business_evidence - True: a lead from a weak-provenance source
    #     (keyword / industry search) qualifies only on its company's OWN
    #     homepage showing product evidence for its industry
    #     (Lead.business_evidence outcome "relevant") - a name or keyword
    #     match is neither necessary nor sufficient.
    require_approved_title: bool = True
    require_business_evidence: bool = False
    # 2026-11-16 (client-authorized, campaigns.yaml qualification.
    # require_business_evidence_for_all_leads): the homepage evidence above
    # is required for EVERY lead, whatever its source or title - an industry
    # label or search keyword never qualifies a company on its own.
    require_business_evidence_for_all: bool = False
    # 2026-11-07, DERIVED from campaigns.yaml's top-level source_restrictions
    # (lead source -> the only campaigns it may be assigned to): the sources
    # THIS campaign does not accept. A lead every one of whose sources is
    # listed here is rejected for this campaign (reason
    # lead_source_not_accepted) - a lead also found by any other source is
    # unaffected.
    excluded_lead_sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class MailboxDistributionEntry:
    domains: int
    mailboxes_per_domain: int


@dataclass(frozen=True)
class RetryConfig:
    max_attempts: int
    base_delay_seconds: float
    max_delay_seconds: float


@dataclass(frozen=True)
class TitleTierWeights:
    """How strongly each title tier's match counts toward the title
    scoring dimension (leadgen/scoring/icp.py), relative to a full-credit
    match of 1.0. NOT a confirmed business figure — the client gave the
    tier ORDER (primary > secondary/executive), not point values. These
    defaults just preserve that order (primary=full credit, secondary/
    executive=half credit) and are configurable here specifically so they
    can be tuned or replaced without touching scoring code once real
    weights are confirmed."""

    primary: float = 1.0
    secondary: float = 0.5
    executive: float = 0.5


@dataclass(frozen=True)
class PipelineConfig:
    pipeline_version: int
    expected_campaign_count: int
    expected_total_mailboxes: int
    expected_mailbox_distribution: list[MailboxDistributionEntry]
    allow_shared_sheet_ids: bool
    email_verification_ttl_days: int
    retry: RetryConfig
    dry_run_default: bool
    title_tier_weights: TitleTierWeights = field(default_factory=TitleTierWeights)
    # 2026-09-20 "automated campaign operation" requirement: per-campaign
    # daily/weekly lead-quantity targets must be CALCULATED from mailbox
    # configuration (Campaign.mailboxes), never hard-coded totals in
    # business logic — see leadgen/campaigns/targets.py. The client's own
    # figures (25 mailboxes -> 150 leads/working-day -> 750/week) reduce to
    # exactly 6 qualified leads per mailbox per working day; that rate, and
    # the number of working days per week, are the only two numbers this
    # config carries — every campaign's actual daily/weekly target is
    # `len(campaign.mailboxes) * target_leads_per_mailbox_per_day` (and
    # that times working_days_per_week for the weekly figure), so a mailbox
    # count change never requires a pipeline-code change.
    target_leads_per_mailbox_per_day: int = 6
    working_days_per_week: int = 5

    # 2026-09-08 "continuous campaign-coverage/replenishment" requirement
    # (item 4: "build inventory ahead of time"): a CONFIGURABLE reserve, on
    # top of today's own daily_target, of already-qualified/verified/
    # exportable campaign assignments a campaign should try to keep on
    # hand for FUTURE outreach cycles — never a hardcoded permanent rule.
    # reserve_target = round(daily_target * inventory_reserve_multiplier);
    # see leadgen/campaigns/target_tracking.py's compute_campaign_
    # replenishment_status(). 0.0 (the default) reproduces the exact prior
    # behavior (sourcing stops once today's own deficit is closed) — this
    # is an operational figure, confirmed 2026-09-08 as an initial value
    # (0.5 - half of one day's target), human-adjustable here at any time
    # with no code change, exactly like target_leads_per_mailbox_per_day
    # above.
    inventory_reserve_multiplier: float = 0.0

    # 2026-09-10 "fair campaign sourcing allocation" fix (real production
    # incident: a bounded run's ENTIRE max_units_total budget was consumed
    # by whichever campaigns happened to have the largest pending backlog
    # at the first location visited, leaving other genuinely-deficient
    # campaigns with zero sourcing attempts). This is the CONFIGURABLE
    # guaranteed floor — leadgen.pipeline.run_campaign_deficit_driven_
    # sourcing_cycle() must give every campaign with a real sourcing
    # deficit at least this many real (location, industry) units of
    # priority attention before ANY campaign may consume "bonus" capacity
    # beyond its own floor within the same bounded invocation. 1 (the
    # default) means "every deficient campaign gets at least one real
    # attempt before any campaign gets a second" — never zero (that would
    # reproduce the starvation bug), and never hardcoded in pipeline logic
    # itself. Raise this here if a stronger per-cycle guarantee is wanted
    # later, with no code change required.
    min_sourcing_units_per_deficient_campaign: int = 1

    # 2026-09-11 "keyword leads-finder source in the daily cycle": the
    # per-campaign batch size for scripts/run_location_sourcing_cycle.py's
    # _run_keyword_leads_finder_pass() - how many results the
    # pipelinelabs/leads-finder Actor is asked for per specialist campaign
    # (05/06/07/08) per daily run, before the location-walk deficit cycle.
    # The pass pages forward via a persisted per-campaign offset
    # (leadsfinder_keyword_progress) so this is "new leads per campaign per
    # day", not a total. Kept small to protect the finite Apify free
    # budget; the pass also self-limits on the tracked budget pool. 0
    # disables the keyword pass entirely (the location-walk cycle still
    # runs). Config-driven, never hardcoded in the script.
    leadsfinder_keyword_max_items_per_campaign: int = 15

    # 2026-10-09 "temporary local-only verification mode" (real production
    # need: Hunter/Abstract/EmailAwesome all quota-exhausted/erroring at
    # once). "provider_chain" (default, unchanged behavior) builds the full
    # Hunter -> Abstract -> EmailAwesome -> MailVeri -> local chain exactly
    # as before. "local_only" builds the SAME leadgen/verification/
    # chained_verification.py ChainedVerificationProvider with every real
    # provider leg set to None - no code path is added or changed, since
    # that class ALREADY treats a None leg as "skip, no call, no cost" and
    # ALREADY falls through to its terminal local_conservative_check step,
    # which CLAUDE.md §12A already guarantees can never return `verified`.
    # This is a deliberate, explicit, human-reversible switch - never
    # inferred from provider failures at runtime (that would be the hard
    # export gate silently weakening itself, which CLAUDE.md forbids).
    # Switching back once provider quotas reset is a one-line config edit.
    #
    # "bounceverify_first" (2026-10-12) was REMOVED 2026-10-17 ("strict email
    # verification provider priority"): it bypassed EmailAwesome while
    # EmailAwesome still had a usable balance. "provider_chain" now includes
    # the paid Apify BounceVerify actor as its LAST-RESORT step, tried only
    # when every other configured provider is genuinely exhausted or
    # unauthorized (leadgen/verification/chained_verification.py) - one
    # chain, no competing mode.
    verification_mode: str = "provider_chain"

    # 2026-10-09 "opt-in local-evidence export policy" - a SEPARATE,
    # explicitly opt-in setting from verification_mode above. CLAUDE.md
    # §12A's hard export gate remains the unconditional default (false):
    # only a genuinely `verified` email may export. When explicitly set to
    # true, leadgen/export/final_validation.py ALSO accepts a lead whose
    # email_local_evidence_level column (schema migration 9) is literally
    # "locally_plausible" (syntax valid, not disposable, not role-based, MX
    # record CONFIRMED present - leadgen/verification/
    # local_fallback_verify.py). This NEVER changes email_verification_status
    # itself and NEVER bypasses any other export-validation requirement
    # (suppression, assignment/campaign checks, etc.) - it only adds one
    # additional, narrowly-scoped acceptance path to the verification-status
    # check specifically, for exactly this one pre-recorded local outcome.
    # A deliberate, informed, human-approved decision (not inferred, not
    # defaulted on). Disable by setting this back to false - no database
    # reset or code change required either direction.
    allow_local_evidence_export: bool = False
    # 2026-10-24: re-check every WAITING (assigned / retained_for_future)
    # pair against TODAY's routing rules before the outreach cycle may
    # export it (leadgen/pipeline.py _reject_waiting_pairs_failing_current_
    # rules) - so a rule tightened after a pair was created applies to it.
    # Only ever removes candidates. config/pipeline.yaml sets it true; the
    # dataclass default stays False only so older test fixtures that build
    # bare, routing-incomplete leads keep exercising selection logic alone.
    requalify_waiting_pairs_at_outreach: bool = False
    # 2026-11-13 client decision ("Lift the one-campaign-per-day rule"):
    # False = the outreach cycle exports EVERY eligible match of a lead in
    # the same cycle (each still passing every gate independently), and the
    # daily job no longer excludes leads already exported today. True (the
    # dataclass default, so older fixtures keep the 2026-10-23 behavior) =
    # one campaign per lead per cycle/day, the rest retained_for_future.
    one_campaign_per_lead_per_day: bool = True
    # 2026-10-28: a location unit whose last `location_unit_retry_limit`
    # attempts ended in a retryable outcome (repository.RETRYABLE_UNIT_
    # OUTCOMES) is DEFERRED - skipped by the walk - until
    # `location_unit_retry_cooldown_days` after its last attempt; it stays
    # pending, nothing is closed. Real case: CA/Los Angeles 'Bakery &
    # Confectionery' was retried on every pass from 2026-10-24 (7 attempts),
    # each time spending the run's capped calls on the same domain-less
    # companies and stopping the walk before any other unit. 0 = no limit.
    location_unit_retry_limit: int = 0
    location_unit_retry_cooldown_days: int = 7


@dataclass(frozen=True)
class CostPolicyProvider:
    enabled: bool
    approved: bool
    cost_tier: str  # "free" | "free_budget" | "paid" | "unknown" (unknown/missing == paid)
    # "free_budget" (2026-09-20): a paid service with a real, tracked,
    # finite free allowance (e.g. Apify) — automatic consumption of that
    # allowance is authorized, but paid_usage_authorized must stay
    # permanently false for this tier (leadgen/common/cost_policy.py
    # enforces this at call time; leadgen/campaigns/validate.py catches a
    # misconfigured combination at startup). Whether a given call's bounded
    # cost fits in what's left of the allowance is answered by
    # leadgen/common/quota_policy.py, same as any other quota-metered
    # provider.
    paid_usage_authorized: bool
    notes: str = ""
    # Named quota resource pools (leadgen/common/quota_policy.py) this
    # operation MAY draw from - e.g. Hunter's separate "searches" and
    # "verifications" pools, both consumed by Domain Search even though it
    # never calls a standalone verifier endpoint (observed empirically, not
    # invented - see config/cost_policy.yaml's notes). Empty list means "no
    # known quota pool consumption" (e.g. Discover, or any non-Hunter
    # provider) - the quota gate is then a no-op for this provider. This is
    # deliberately just a SET of pools touched, never a per-call
    # consumption formula/rate, which Hunter has not documented.
    quota_pools: list[str] = field(default_factory=list)
    # The shared account these pools belong to (e.g. "hunter") - several
    # provider_name entries (hunter_discover/hunter_domain_search/
    # hunter_email_finder) can share ONE account's quota state. Defaults to
    # the provider's own name if not set (i.e. an independent pool).
    quota_account: str | None = None


@dataclass(frozen=True)
class ApifyPaidBudgetConfig:
    """2026-10-17 "cost-conscious $19/month paid Apify account" requirement
    — the richer, account-level spending policy a genuinely PAID Apify
    account (APIFY_API_TOKEN_3) needs, layered on top of (never instead of)
    the existing per-provider CostPolicyProvider gate above. Accounts 1/2
    ("apify"/"apify_2") are governed by a much simpler model (a single
    tracked free-allowance pool, confirmed-exhausted or not — leadgen/
    sourcing/apify_client.py select_apify_account()); this config exists
    because token_3's policy genuinely needs more: a configurable budget
    PERIOD (never assumed to reset on the 1st of the month — CLAUDE.md:
    never invent a business rule), a protected reserve, daily/per-run/
    per-workflow caps, and a max-call-count-per-workflow cap. Enforced by
    leadgen/common/apify_paid_budget.py's authorize_and_reserve() -
    immediately before each real paid Apify call, never only at startup or
    in a report.

    `account_label` is a non-secret identifier (e.g. "apify_token_3") used
    in every log/ledger row — never the token itself (CLAUDE.md §22).
    `enabled` is this budget DEFINITION's own on/off switch, independent of
    cost_policy.yaml's separate `paid_usage_authorized` flag on this
    account's own synthetic CostPolicyProvider entry (e.g.
    "apify_token3_paid_discovery") — that second, SEPARATE flag is the one
    a human must explicitly set true before any real spend can ever occur
    (CLAUDE.md §12B: no pipeline code path may ever set it); this `enabled`
    flag only controls whether the BUDGET POLICY ITSELF is considered
    configured/active at all."""

    account_label: str
    enabled: bool
    # ISO date (YYYY-MM-DD) the CURRENT budget period started - a human-set
    # fact, never assumed to be the 1st of a calendar month (this task's
    # explicit instruction). The period recurs every `period_length_days`
    # from this anchor date.
    period_start_date: str
    period_length_days: int
    monthly_budget_usd: float
    reserve_usd: float
    max_spend_per_actor_run_usd: float
    max_spend_per_workflow_run_usd: float
    daily_spend_limit_usd: float
    max_actor_runs_per_workflow: int
    notes: str = ""


@dataclass(frozen=True)
class CostPolicyConfig:
    providers: dict[str, CostPolicyProvider]
    # 2026-10-17: keyed by a short account key (e.g. "token_3") matching
    # config/cost_policy.yaml's apify_paid_budgets section - empty dict
    # (the default) means no paid Apify account is configured at all, and
    # leadgen/sourcing/apify_client.py select_apify_account() never offers
    # a third account in that case (falls through to today's existing
    # 2-account behavior unchanged).
    apify_paid_budgets: dict[str, ApifyPaidBudgetConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class DataPolicyConfig:
    fields: dict[str, list[str]]
    optional_fields: dict[str, list[str]]


@dataclass(frozen=True)
class StateCoverageConfig:
    """One state's own sequential city/area queue (config/location_coverage.yaml).
    `cities` is an ORDERED list — processed strictly in this order,
    sequence_index-by-sequence_index (leadgen/sourcing/location_coverage.py).
    Not a claim that this list is exhaustive for the state — CLAUDE.md: the
    system tracks only the locations it has actually been told to process,
    never an invented "every city" list."""

    state: str
    cities: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LocationCoverageConfig:
    """Source of truth for the sourcing coverage sequence (2026-09-02):
    country -> ordered states -> ordered cities/areas within each state.
    Only one state is ever actively sourced at a time
    (leadgen/sourcing/location_coverage.py select_next_sourcing_location()).

    `starting_state` MUST be explicitly set by a human to one of `states`'
    own `state` values — there is no default and no inferred "first" state;
    an unset value is a configuration error, not something the pipeline
    guesses (CLAUDE.md: "if a requirement is unclear, STOP and ask rather
    than inventing business logic"). States after the starting one become
    eligible strictly in the order they appear in `states`, once the prior
    one is completed.

    `tracking_google_sheet_id` is the destination for the SEPARATE US
    Coverage/Sourcing Tracking sheet (leadgen/export/location_tracking_sheet.py)
    — an operational view only, never the source of truth (SQLite's
    location_coverage table is). Empty string means "not yet created/shared
    by the client" — the same convention config/campaigns.yaml already uses
    for an unconfigured campaign sheet."""

    country: str
    starting_state: str | None
    states: list[StateCoverageConfig] = field(default_factory=list)
    tracking_google_sheet_id: str = ""
    tracking_sheet_tab: str = "Coverage"


@dataclass(frozen=True)
class HunterIndustryMappingConfig:
    """config/hunter_industry_mapping.yaml (2026-09-03 location+industry
    sourcing gap): the ONLY place a real Hunter Discover `industry` filter
    value is ever paired with one of OUR canonical config/campaigns.yaml
    `industry_in` labels. Hunter's own industry taxonomy is a different,
    unrelated vocabulary (see leadgen/sourcing/company_discovery.py's
    CompanyCandidate.industry docstring) — this pipeline never invents or
    guesses that translation. `mapping` keys are our canonical labels;
    values are the exact Hunter taxonomy string(s) a human has confirmed
    correspond to that label (a list, since Hunter may split one of our
    concepts across more than one of its own categories).

    Ships with an EMPTY mapping by default — a canonical industry with no
    entry here is simply never given its own industry-scoped Discover
    call (see leadgen/sourcing/hunter_location_source.py
    build_hunter_source_adapters_for_location()); it is never guessed.
    An empty mapping is a completely valid, currently-real state, not an
    error — it means every geographic sourcing cycle falls back to a
    location-only Discover call exactly as it did before this file
    existed, until a human adds confirmed entries."""

    mapping: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class OsmIndustryMappingConfig:
    """config/osm_industry_mapping.yaml (2026-09-11 company-discovery
    fallback layer) — mirrors HunterIndustryMappingConfig exactly, but for
    OpenStreetMap's `shop=*` tag vocabulary (leadgen/sourcing/
    osm_company_discovery.py OsmOverpassCompanyDiscoveryProvider), the
    permitted, genuinely free (no API key, no card, no signup — confirmed
    via OSM's own public API usage policy) fallback company-discovery
    source used ONLY when Hunter has no mapping for a canonical industry,
    or Hunter is unavailable/exhausted/returns zero usable results for one
    it does map. `mapping` keys are the SAME canonical config/campaigns.yaml
    industry_in labels Hunter's own mapping uses; values are real,
    documented OSM `shop=*` tag values (never invented — each value shipped
    in config/osm_industry_mapping.yaml was confirmed against OSM's own
    wiki documentation, the same "never guess a taxonomy value" discipline
    already applied to Hunter's mapping).

    Ships with an EMPTY mapping by default — a canonical industry with no
    entry here simply has no OSM-based fallback; it is never guessed."""

    mapping: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class LaNaicsIndustryMappingConfig:
    """config/la_naics_industry_mapping.yaml (2026-09-16 company-discovery
    fallback layer) — mirrors OsmIndustryMappingConfig exactly, but for the
    City of Los Angeles Office of Finance's open-data business registry
    (leadgen/sourcing/la_open_data_company_discovery.py
    LaOpenDataCompanyDiscoveryProvider), a genuinely free (no API key, no
    login, no client credentials — confirmed via the dataset's own public
    Socrata metadata) fallback company-IDENTITY-discovery source. `mapping`
    keys are the SAME canonical config/campaigns.yaml industry_in labels
    every other mapping uses; values are real, specific (never a broad
    catch-all) NAICS codes, confirmed against the Census Bureau's own NAICS
    index (never invented).

    Ships with an EMPTY mapping by default — a canonical industry with no
    entry here simply has no LA-open-data-based fallback; it is never
    guessed."""

    mapping: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class OvertureIndustryMappingConfig:
    """config/overture_industry_mapping.yaml (2026-09-17 company-discovery
    fallback layer) — mirrors OsmIndustryMappingConfig/
    LaNaicsIndustryMappingConfig exactly, but for Overture Maps' Places
    dataset `categories.primary` vocabulary (leadgen/sourcing/
    overture_places_company_discovery.py
    OverturePlacesCompanyDiscoveryProvider). `mapping` keys are the SAME
    canonical config/campaigns.yaml industry_in labels every other mapping
    uses; values are real Overture category strings, each confirmed by an
    actual bounded read of the real dataset (never guessed from a name or
    assumed from documentation alone, since a fetchable, current,
    machine-readable category enum could not be located).

    Ships with an EMPTY mapping by default — a canonical industry with no
    entry here simply has no Overture-based fallback; it is never
    guessed.

    `require_name_evidence` (2026-10-23): canonical industries whose
    Overture categories are MIXED (e.g. smoke_and_vape_store holds both
    vape shops and cigar shops). A place is stamped with such an industry
    only if its OWN name or website matches the configured vocabulary
    (config/campaigns.yaml leadsfinder_keywords) of the specialist campaign
    that owns that industry - otherwise it is dropped, never stamped."""

    mapping: dict[str, list[str]] = field(default_factory=dict)
    require_name_evidence: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ApifyIndustryMappingConfig:
    """config/apify_industry_mapping.yaml (2026-09-19 company-discovery
    fallback layer) — mirrors OsmIndustryMappingConfig/OvertureIndustryMappingConfig
    exactly, but for pipelinelabs/leads-finder-with-emails-apollo-lusha-
    zoominfo's own `companyIndustryIncludes` taxonomy (a LinkedIn-style,
    Title Case company-industry vocabulary). `mapping` keys are the SAME
    canonical config/campaigns.yaml industry_in labels every other mapping
    uses; values are real category strings, each confirmed via a real HTTP
    400 error response listing this Actor's actual valid enum (never
    guessed).

    Ships with an EMPTY mapping by default — a canonical industry with no
    entry here simply has no Apify-based fallback; it is never guessed."""

    mapping: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class OvertureGeographyBboxConfig:
    """config/overture_geography_bbox.yaml (2026-09-17) — the real numeric
    WGS84 bounding box (xmin, ymin, xmax, ymax) Overture Places queries need
    per configured city/area, since (unlike Hunter/OSM) Overture's public
    dataset is queried by geographic extent, not a named location filter.
    Keys are the SAME city/area names used in config/location_coverage.yaml.
    Each value is a real, cited boundary lookup (see the YAML file's own
    header comment) — never approximated or invented from a city name."""

    bbox: dict[str, tuple[float, float, float, float]] = field(default_factory=dict)
