# Bridges leadgen/sourcing/location_coverage.py's location selection to
# REAL, Hunter-backed SourceAdapters (2026-09-02 "production sourcing
# readiness" requirement) — the concrete implementation of:
#
#   location config -> active state -> next city/area
#     -> Hunter Discover, one call per unique confirmed-mapped canonical
#        campaign industry, each also filtered to that location
#     -> existing lead pipeline
#
# Deliberately its own module, separate from location_coverage.py: that
# module has NO Hunter-specific (or any provider-specific) imports and
# stays that way — its job is purely "which location is next", usable by
# a future non-Hunter source too. This module is the one place that knows
# how to turn a selected LocationCoverage into actual HunterSourceAdapters,
# exactly mirroring how leadgen/sourcing/hunter_source_adapter.py itself
# already composes company_discovery/contact_discovery/email_discovery
# without those modules knowing about each other.
#
# Constructing the objects below makes NO network call — only
# HunterSourceAdapter.fetch() does, and nothing here calls that. This
# module is safe to import and unit-test entirely offline, with a fake
# HTTP transport, exactly like every other Hunter*Provider test in this
# project. Whether it is ever actually WIRED into a live run remains a
# separate, deliberate decision made by the caller (see
# scripts/run_location_sourcing_cycle.py, which ships with this
# deliberately NOT activated — CLAUDE.md §12B: no pipeline code path
# grants itself provider approval).
#
# 2026-09-03 — "location + industry discovery gap", and the follow-up that
# REMOVED the unsafe location-only fallback entirely:
#
# A company discovered via a LOCATION-ONLY Discover call gets
# known_industry=None. That does not remove it from a campaign's candidate
# set (leadgen/campaigns/eligibility.py never rules out on an unknown
# field) and — verified, not assumed — it did not even prevent assignment:
# with industry_in/title/geography as the three applicable dimensions and
# minimum_score 60, a lead scoring 0 on industry still reached 67 and was
# ASSIGNED on title+geography alone. Campaign relevance for all 8 campaigns
# is fundamentally industry-based, so that is an unacceptable outcome:
# location-only discovery could feed ambiguous-industry companies into real
# campaigns. There is deliberately NO location-only fallback in this module
# any more — an unmapped canonical industry is REPORTED as a skipped scope
# (LocationSourcingPlan.skipped_scopes), never quietly substituted with a
# broader search. leadgen/campaigns/router.py additionally refuses to
# assign a campaign that requires industry_in to a lead with no industry at
# all (defense in depth, for any other source that might produce one).
#
# Investigated and rejected: a SINGLE Discover call whose `industry`
# filter combines several canonical industries at once. Hunter's own
# public API docs confirm `industry.include` DOES accept a list — so this
# is a real, supported REQUEST shape — but Hunter's Discover response
# never echoes back which industry a given result actually matched (same
# structural limitation already documented on CompanyCandidate.industry
# for `country`/`headquarters_location`). Stamping one known_industry
# value onto every result of a call that searched N different industries
# would be a GUESS, not a fact — exactly what this project does not do.
# So the credit-efficient, ATTRIBUTION-CORRECT design implemented below
# is: one Discover call per unique CONFIRMED canonical industry (never
# per campaign — see company_discovery.plan_industry_scoped_sourcing,
# which already deduplicates the heavy overlap across the 8 campaigns'
# industry_in lists), each call filtered to exactly one canonical
# industry's confirmed Hunter taxonomy value(s)
# (config/hunter_industry_mapping.yaml), so known_industry stays a fact,
# not a guess, for every result — matching the same pattern already
# proven in tests/test_hunter_pipeline_e2e.py's real single-industry
# Discover example.
#
# 2026-09-09 production-readiness addition — sourcing fallback chain
# (this task's §1/§2/§6): `contact_discovery_fallback`, if the caller
# injects one, is appended AFTER HunterDomainSearchProvider in the
# per-company contact-discovery chain (leadgen/sourcing/contact_discovery.py
# discover_contact() already tries each provider in order, falling through
# only on a genuine failure/empty result, never merely a disliked one — see
# that module's own docstring). The intended real fallback is
# leadgen.sourcing.scraping.WebsiteTeamPageProvider (free/local, ToS-
# respecting: robots.txt-checked, JSON-LD only, no brittle per-site
# layout scraping — CLAUDE.md §10). No fallback is wired here by default
# (contact_discovery_fallback=None) — see
# scripts/run_location_sourcing_cycle.py's commented example for how a
# human deliberately activates it.
#
# COMPANY discovery (finding companies at all, as opposed to a contact at
# an already-known company): build_hunter_industry_scoped_adapter() and
# plan_hunter_sourcing_for_location() above are Hunter-ONLY, with no
# fallback of any kind — kept completely unchanged since 2026-09-03/09 for
# backward compatibility. Abstract API (leadgen/verification/
# abstract_api_verify.py) was investigated and confirmed to be an EMAIL
# VERIFICATION product only, with no company/contact discovery capability —
# it is never used for sourcing.
#
# 2026-09-11 addition (this task's "the pipeline must NOT depend on Hunter
# for company discovery" requirement): build_fallback_aware_industry_scoped_
# adapter() and plan_fallback_aware_sourcing_for_location() further below in
# this file ARE a real fallback layer — Hunter Discover, then OpenStreetMap's
# Overpass API (leadgen/sourcing/osm_company_discovery.py
# OsmOverpassCompanyDiscoveryProvider) for canonical industries Hunter's own
# taxonomy cannot express, or as resilience when Hunter itself is
# unavailable/exhausted/returns nothing for an industry it does map (see
# leadgen/sourcing/company_discovery_fallback.py FallbackCompanyDiscoveryProvider
# for the actual state-machine/fallthrough logic). See Docs/sourcing/
# hunter_industry_mapping_audit.md's 2026-09-11 addendum for exactly which
# industries this newly covers (7 of the previous 11) and which remain
# genuinely relevant_but_currently_unsourceable (4). When NEITHER source has
# a mapping for a canonical industry, that scope is still safely reported as
# skipped/uncovered rather than silently guessed at — never a location-only
# fallback, in either the old or new functions.
#
# Each such call remains its own, independent HunterSourceAdapter, fed
# into leadgen.pipeline.run_pipeline()'s EXISTING `source_adapters: list`
# loop unmodified — so every real Hunter HTTP call this produces still
# goes through the exact same per-call cost_policy/quota gate
# (leadgen/sourcing/company_discovery.py's discover_companies()) as any
# other Hunter call in this project. A single composite provider that
# internally looped over N industries inside ONE `.discover()` call was
# deliberately NOT built instead — it would let N real Hunter requests
# hide behind a single cost_policy/quota check, undermining exactly the
# per-call quota tracking CLAUDE.md §8/§12B require.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import (
    ApifyIndustryMappingConfig,
    Campaign,
    CostPolicyConfig,
    HunterIndustryMappingConfig,
    LaNaicsIndustryMappingConfig,
    OsmIndustryMappingConfig,
    OvertureGeographyBboxConfig,
    OvertureIndustryMappingConfig,
)
from leadgen.sourcing.apify_company_discovery import ApifyCompanyDiscoveryProvider
from leadgen.sourcing.apify_contact_discovery import ApifyContactDiscoveryProvider
from leadgen.sourcing.base import LocationSourcingPlan
from leadgen.sourcing.chained_email_finder import ChainedEmailFinderProvider
from leadgen.sourcing.company_discovery import (
    CompanyDiscoveryProvider,
    DomainResolutionProvider,
    combine_industry_sourcing_plans,
    plan_industry_scoped_sourcing,
)
from leadgen.sourcing.company_discovery_fallback import FallbackCompanyDiscoveryProvider
from leadgen.sourcing.contact_discovery import ContactDiscoveryProvider, TitleTierLists
from leadgen.sourcing.email_discovery import EmailFinderProvider
from leadgen.sourcing.hunter_client import HunterClient
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
from leadgen.sourcing.la_open_data_company_discovery import LaOpenDataCompanyDiscoveryProvider, SocrataTransport
from leadgen.sourcing.location_coverage import location_coverage_to_hunter_discover_filter
from leadgen.sourcing.minelead_email_finder import MineleadEmailFinderProvider
from leadgen.sourcing.osm_company_discovery import OsmOverpassCompanyDiscoveryProvider, OverpassTransport
from leadgen.sourcing.overture_places_company_discovery import (
    OverturePlacesCompanyDiscoveryProvider,
    OverturePlacesTransport,
)
from leadgen.sourcing.providers import HunterDiscoverProvider, HunterDomainSearchProvider, HunterEmailFinderProvider
from leadgen.storage.models import LocationCoverage


def build_hunter_industry_scoped_adapter(
    location: LocationCoverage,
    hunter_client: HunterClient,
    tiers: TitleTierLists,
    conn: sqlite3.Connection,
    cost_policy: CostPolicyConfig,
    *,
    canonical_industry: str,
    hunter_industry_values: list[str],
    country_code: str = "US",
    run_id: str | None = None,
    contact_discovery_fallback: ContactDiscoveryProvider | None = None,
    contact_discovery_fallback_name: str = "website_team_page_scraper",
) -> HunterSourceAdapter:
    """ONE real Hunter search: this location AND this one canonical
    industry. `canonical_industry` is stamped on every resulting company as
    known_industry — a fact, because the search itself was filtered to that
    industry's confirmed Hunter taxonomy value(s), never an inference from
    a response that does not carry industry at all.

    No geographic or industry value is hard-coded here: geography comes
    from `location` (config/location_coverage.yaml) and the Hunter taxonomy
    values come from the caller's confirmed mapping
    (config/hunter_industry_mapping.yaml).

    cost_policy is passed straight through, unchanged, to
    HunterSourceAdapterConfig — the actual Discover/Domain Search/Email
    Finder calls this adapter makes each still go through the SAME existing
    per-call cost_policy/quota gate; this function grants no approval of
    its own (CLAUDE.md §12B)."""
    if not hunter_industry_values:
        raise ValueError(
            f"refusing to build an industry-scoped adapter for {canonical_industry!r} with no "
            "confirmed Hunter taxonomy value — an unmapped industry must be reported as a "
            "skipped scope, never searched without its industry filter"
        )

    discover_filters = location_coverage_to_hunter_discover_filter(location, country_code=country_code)
    discover_filters["industry"] = {"include": list(hunter_industry_values)}

    discover_provider = HunterDiscoverProvider(
        hunter_client, discover_filters,
        known_country=location.country, known_industry=canonical_industry,
    )
    domain_search_provider = HunterDomainSearchProvider(hunter_client, tiers, conn)
    email_finder_provider = HunterEmailFinderProvider(hunter_client, conn)

    # PRIMARY -> FALLBACK contact-discovery chain (this task's §1/§2/§6):
    # HunterDomainSearchProvider first (finds contact+email+verification in
    # one paid-tier-free call); a free/local scraper (e.g.
    # leadgen.sourcing.scraping.WebsiteTeamPageProvider) only when the
    # caller injects one — never invented here. leadgen/sourcing/
    # contact_discovery.py's discover_contact() already distinguishes
    # "Hunter genuinely failed/found nothing" from "a legitimate empty
    # result" for both steps; this function just supplies the ordered list.
    contact_discovery_providers: list[tuple[str, ContactDiscoveryProvider]] = [
        (HunterDomainSearchProvider.NAME, domain_search_provider)
    ]
    if contact_discovery_fallback is not None:
        contact_discovery_providers.append((contact_discovery_fallback_name, contact_discovery_fallback))

    return HunterSourceAdapter(
        conn,
        HunterSourceAdapterConfig(
            company_discovery_provider_name=HunterDiscoverProvider.NAME,
            company_discovery_provider=discover_provider,
            contact_discovery_providers=contact_discovery_providers,
            email_finder_provider_name=HunterEmailFinderProvider.NAME,
            email_finder_provider=email_finder_provider,
            tiers=tiers,
            cost_policy=cost_policy,
        ),
        run_id=run_id,
    )


def plan_hunter_sourcing_for_location(
    location: LocationCoverage,
    hunter_client: HunterClient,
    tiers: TitleTierLists,
    conn: sqlite3.Connection,
    cost_policy: CostPolicyConfig,
    *,
    campaigns: list[Campaign],
    industry_mapping: HunterIndustryMappingConfig,
    country_code: str = "US",
    run_id: str | None = None,
    contact_discovery_fallback: ContactDiscoveryProvider | None = None,
    contact_discovery_fallback_name: str = "website_team_page_scraper",
) -> LocationSourcingPlan:
    """The one entry point real location sourcing should use. Returns one
    adapter per unique confirmed-mapped canonical industry across the ACTIVE
    campaigns, plus the explicit list of canonical industries that had to be
    SKIPPED for lack of a confirmed Hunter mapping.

    There is deliberately no fallback: if nothing is mapped, the returned
    plan has zero adapters and every approved industry listed under
    skipped_scopes. That is a safe, explicit "nothing can be sourced here
    right now" — never a location-only search whose companies could not be
    honestly attributed to any campaign industry.

    `tiers` should be built via leadgen.sourcing.contact_discovery.
    title_tiers_from_campaigns(campaigns) — the SAME authoritative
    config/campaigns.yaml-derived hierarchy every other real Hunter wiring
    in this project already uses, never a hand-copied list.

    Makes no network call — only the returned adapters' .fetch() does."""
    plan = plan_industry_scoped_sourcing(campaigns, industry_mapping.mapping)

    adapters = [
        build_hunter_industry_scoped_adapter(
            location, hunter_client, tiers, conn, cost_policy,
            canonical_industry=canonical, hunter_industry_values=values,
            country_code=country_code, run_id=run_id,
            contact_discovery_fallback=contact_discovery_fallback,
            contact_discovery_fallback_name=contact_discovery_fallback_name,
        )
        for canonical, values in plan.mapped
    ]

    return LocationSourcingPlan(
        adapters=adapters,
        sourced_scopes=plan.sourced_scopes,
        skipped_scopes=list(plan.unmapped),
    )


# =============================================================================
# 2026-09-11 "company discovery must become provider-independent" addition.
#
# The two functions below are ADDITIVE — build_hunter_industry_scoped_adapter()
# and plan_hunter_sourcing_for_location() above are completely UNCHANGED and
# remain fully valid (Hunter-only, zero fallback, exactly as before). These
# new functions are a separate, parallel entry point that ALSO considers a
# configured fallback source (OpenStreetMap Overpass, leadgen/sourcing/
# osm_company_discovery.py) for canonical industries Hunter cannot cover, or
# as a resilience fallback when Hunter itself is unavailable/exhausted/
# returns nothing for an industry it does map. Nothing here changes what the
# OLD functions do; scripts/run_location_sourcing_cycle.py's commented
# example is the only real caller, and it is not activated by default.
# =============================================================================


# 2026-09-14 "config-driven source priority" addition (this task's §3):
# the ORDER company-discovery sources are tried in is no longer hard-coded
# as "Hunter, then OSM" in this file's Python — it comes from
# config/company_discovery_sources.yaml's `priority` list (loaded via
# leadgen.campaigns.loader.load_company_discovery_source_priority()) and is
# threaded through as `source_priority` below. This is the mapping from a
# source's registered NAME (as it appears in that config file and in
# config/cost_policy.yaml) to the real provider object THIS function knows
# how to build for it — adding a genuinely new third source later means
# adding one more entry here and to the config file's `priority` list,
# never reordering Python code.
# 2026-09-17 "make Hunter a preferred, not required, source" addition:
# Overture Places joins the default order as Hunter -> Overture -> LA open
# data. OSM Overpass is deliberately NOT in this default order (though its
# adapter/module remains fully implemented, tested, and registered in
# `available_providers` below, so a human could still add
# "osm_overpass_company_discovery" to a priority list explicitly) — its
# 2026-09-13 real confirmation found it B2B-unsuitable for this ICP, and
# this task's own instruction is to keep it disabled and out of the
# required production path, not to remove it from the codebase.
#
# 2026-09-19 "finish production integration around pipelinelabs" addition:
# apify_company_discovery joins the default order right after Hunter, per
# this task's explicit desired order (Hunter -> Apify -> Overture -> LA
# open data). Even though it is now enabled/approved (the client's chosen
# active fallback - config/cost_policy.yaml), its cost_tier: paid with
# paid_usage_authorized: false means it is never actually reachable
# through the normal cost_policy gate today - this default order is ready
# for the moment a human separately authorizes real Apify spend.
DEFAULT_SOURCE_PRIORITY = [
    HunterDiscoverProvider.NAME,
    ApifyCompanyDiscoveryProvider.NAME,
    OverturePlacesCompanyDiscoveryProvider.NAME,
    LaOpenDataCompanyDiscoveryProvider.NAME,
]


def build_fallback_aware_industry_scoped_adapter(
    location: LocationCoverage,
    hunter_client: HunterClient,
    tiers: TitleTierLists,
    conn: sqlite3.Connection,
    cost_policy: CostPolicyConfig,
    *,
    canonical_industry: str,
    hunter_industry_values: list[str] | None,
    osm_shop_tags: list[str] | None,
    osm_transport: OverpassTransport | None,
    la_naics_codes: list[str] | None = None,
    la_transport: SocrataTransport | None = None,
    overture_categories: list[str] | None = None,
    overture_bbox: tuple[float, float, float, float] | None = None,
    overture_transport: OverturePlacesTransport | None = None,
    overture_name_evidence_terms: list[str] | None = None,
    apify_categories: list[str] | None = None,
    apify_runner=None,
    apify_company_actor_config: dict | None = None,
    apify_contact_actor_config: dict | None = None,
    domain_resolution_provider: DomainResolutionProvider | None = None,
    minelead_email_finder_provider: EmailFinderProvider | None = None,
    source_priority: list[str] | None = None,
    country_code: str = "US",
    run_id: str | None = None,
    contact_discovery_fallback: ContactDiscoveryProvider | None = None,
    contact_discovery_fallback_name: str = "website_team_page_scraper",
) -> HunterSourceAdapter:
    """ONE canonical industry, this location — company discovery via
    FallbackCompanyDiscoveryProvider composing whichever of (Hunter,
    Overture Places, OSM, LA open data) actually has a confirmed mapping for
    THIS industry (at least one must, or this function refuses to build a
    search without any real source — same "never search without industry
    attribution" discipline as build_hunter_industry_scoped_adapter()),
    tried in `source_priority` order (defaults to DEFAULT_SOURCE_PRIORITY —
    Hunter, then Overture, then LA open data — when not given; a real
    caller should pass config/company_discovery_sources.yaml's `priority`
    list instead of relying on that default). Contact discovery/email
    finding for whatever company any source found is completely UNCHANGED —
    the same Hunter Domain Search (+ optional scraper fallback) + Hunter
    Email Finder chain build_hunter_industry_scoped_adapter() already uses
    (this task's §7/§8: "company discovery fallback sources are never a
    replacement for the existing contact-discovery architecture").
    `domain_resolution_provider` (2026-09-16) is passed straight through to
    HunterSourceAdapterConfig — see its own docstring; None (the default)
    means a company discovered with no domain (e.g. from Overture or the LA
    open-data source) is safely skipped rather than guessed. `overture_bbox`
    (2026-09-17) is the real numeric WGS84 bounding box for this location
    (config/overture_geography_bbox.yaml) — Overture is skipped (not built)
    if either `overture_categories` or `overture_bbox` is missing, same
    "never search without a confirmed input" discipline as every other
    source here."""
    # Overture needs BOTH a category mapping AND a real bbox for this
    # location to count toward "at least one buildable source" - a
    # category mapping alone (with no configured bbox) can never actually
    # be built (see below), so it must not silence this guard on its own.
    overture_buildable = bool(overture_categories) and overture_bbox is not None
    apify_buildable = bool(apify_categories) and apify_runner is not None and bool(apify_company_actor_config)
    if (
        not hunter_industry_values and not osm_shop_tags and not la_naics_codes
        and not overture_buildable and not apify_buildable
    ):
        raise ValueError(
            f"refusing to build a fallback-aware adapter for {canonical_industry!r} with NO confirmed "
            "mapping from any configured source (Hunter, Apify, Overture, OSM, or LA open data) — must be "
            "reported as relevant_but_currently_unsourceable, never searched without any industry attribution"
        )

    hunter_provider = None
    if hunter_industry_values:
        discover_filters = location_coverage_to_hunter_discover_filter(location, country_code=country_code)
        discover_filters["industry"] = {"include": list(hunter_industry_values)}
        hunter_provider = HunterDiscoverProvider(
            hunter_client, discover_filters,
            known_country=location.country, known_industry=canonical_industry,
        )

    osm_provider = None
    if osm_shop_tags and osm_transport is not None:
        osm_provider = OsmOverpassCompanyDiscoveryProvider(
            osm_transport, city=location.city_or_area or "", country=location.country or "",
            shop_tags=osm_shop_tags, known_industry=canonical_industry,
        )

    la_provider: CompanyDiscoveryProvider | None = None
    if la_naics_codes and la_transport is not None:
        la_provider = LaOpenDataCompanyDiscoveryProvider(
            la_transport, city=location.city_or_area or "",
            naics_codes=la_naics_codes, known_industry=canonical_industry,
        )

    overture_provider: CompanyDiscoveryProvider | None = None
    if overture_categories and overture_bbox is not None and overture_transport is not None:
        overture_provider = OverturePlacesCompanyDiscoveryProvider(
            overture_transport, bbox=overture_bbox, categories=overture_categories,
            known_industry=canonical_industry, country=location.country,
            name_evidence_terms=overture_name_evidence_terms,
        )

    # 2026-09-19 addition: pipelinelabs/leads-finder-with-emails-apollo-
    # lusha-zoominfo (config/apify_actors.yaml) - geography (city) is
    # threaded in here from `location`, same as every other source;
    # industry comes from `apify_categories` (config/
    # apify_industry_mapping.yaml, resolved by the caller). Buildable only
    # with a real runner AND actor config - never invents either.
    apify_company_provider: CompanyDiscoveryProvider | None = None
    if apify_categories and apify_runner is not None and apify_company_actor_config:
        apify_company_provider = ApifyCompanyDiscoveryProvider(
            apify_runner,
            actor_id=apify_company_actor_config["actor_id"],
            actor_input={
                "companyIndustryIncludes": list(apify_categories),
                **({"companyLocationCityIncludes": [location.city_or_area]} if location.city_or_area else {}),
            },
            field_map=apify_company_actor_config["field_map"],
            known_industry=canonical_industry, country=location.country,
            max_items=apify_company_actor_config.get("max_items", 10),
            max_total_charge_usd=apify_company_actor_config.get("max_total_charge_usd", 1.0),
        )

    # Config-driven order (§3): a source name in `source_priority` with no
    # provider registered below (a future source not yet implemented, or a
    # typo in the config file) is silently skipped here — never invented,
    # never causes a crash. A registered source not mentioned in
    # `source_priority` at all is never tried, even if it has a mapping —
    # the priority list is authoritative for ORDER AND INCLUSION.
    available_providers = {
        HunterDiscoverProvider.NAME: hunter_provider,
        OsmOverpassCompanyDiscoveryProvider.NAME: osm_provider,
        LaOpenDataCompanyDiscoveryProvider.NAME: la_provider,
        OverturePlacesCompanyDiscoveryProvider.NAME: overture_provider,
        ApifyCompanyDiscoveryProvider.NAME: apify_company_provider,
    }
    priority = source_priority if source_priority is not None else DEFAULT_SOURCE_PRIORITY
    sources = [(name, available_providers[name]) for name in priority if name in available_providers]

    company_discovery_provider = FallbackCompanyDiscoveryProvider(
        conn, cost_policy, sources=sources, run_id=run_id,
    )

    domain_search_provider = HunterDomainSearchProvider(hunter_client, tiers, conn)
    hunter_email_finder_provider = HunterEmailFinderProvider(hunter_client, conn)

    # 2026-09-18 addition: Minelead joins as a SECONDARY email-finding
    # fallback, tried only when Hunter Email Finder itself is unavailable/
    # exhausted/unsupported/finds nothing (ChainedEmailFinderProvider's own
    # ordering — see leadgen/sourcing/chained_email_finder.py). Passing
    # minelead_email_finder_provider=None (the default) makes this behave
    # exactly like a bare HunterEmailFinderProvider, so every existing
    # caller/test is unaffected.
    email_finder_provider_name = HunterEmailFinderProvider.NAME
    email_finder_provider: EmailFinderProvider = hunter_email_finder_provider
    if minelead_email_finder_provider is not None:
        email_finder_provider_name = ChainedEmailFinderProvider.NAME
        email_finder_provider = ChainedEmailFinderProvider(
            conn, cost_policy,
            sources=[
                (HunterEmailFinderProvider.NAME, hunter_email_finder_provider),
                (MineleadEmailFinderProvider.NAME, minelead_email_finder_provider),
            ],
            run_id=run_id,
        )

    contact_discovery_providers: list[tuple[str, ContactDiscoveryProvider]] = [
        (HunterDomainSearchProvider.NAME, domain_search_provider)
    ]
    # 2026-09-19 addition: Apify (pipelinelabs) as a contact-discovery
    # fallback, positioned right after Hunter Domain Search — both return
    # a full contact (name + title + email) in one call, unlike the free
    # website-scraper fallback (name only). This means Apify effectively
    # sits BEFORE the free scraper and the Hunter Email Finder/Minelead
    # email-only chain in practice: discover_contact() stops at the first
    # source that returns any candidate, so a company Apify successfully
    # finds a contact for never reaches the scraper or the email-finder
    # chain at all — a deliberate ordering choice (this task's own listed
    # order interleaves Apify with Hunter Email Finder/Minelead, but those
    # are EMAIL-FINDERS that require an already-known name, a capability
    # Apify's own real filters do not support — see leadgen/sourcing/
    # apify_contact_discovery.py's module docstring for the full
    # reasoning). The mandatory title gate, verification chain, and every
    # other existing gate remain completely unmodified and authoritative
    # regardless of which source found the contact (this task's §4).
    #
    # 2026-09-07 FIX ("resolve the manual replenishment run's real
    # blockers", item 2): this used to also require `apify_categories`
    # (this canonical industry's OWN Apify COMPANY-discovery mapping,
    # e.g. only CBD & Wellness/Industrial Products/Toys & Games today) —
    # an unrelated coupling. ApifyContactDiscoveryProvider runs against an
    # ALREADY-discovered company (searched by company NAME via
    # `company_name_filter_key`, confirmed above/apify_contact_discovery.py's
    # own module docstring — no `companyIndustryIncludes`/industry filter is
    # ever built into `actor_input_template` here), so it is equally usable
    # for a company Hunter discovered (e.g. Tobacco & Smoking, Soap & Bath —
    # industries with NO Apify company mapping at all) as for one Apify
    # itself discovered. A real 2026-09-07 manual run confirmed the cost of
    # this bug: 11 Hunter-discovered companies (Tobacco & Smoking) fell
    # straight through to the disabled `website_team_page_scraper` fallback
    # because this branch was skipped for them, even though Apify contact
    # discovery was fully configured and already being used successfully
    # for OTHER industries in the very same run. The condition now only
    # checks whether Apify itself is configured at all — never whether
    # THIS industry happens to also use Apify for company discovery.
    if apify_runner is not None and apify_contact_actor_config:
        title_filter = list(tiers.primary) + list(tiers.secondary) + list(tiers.executive)
        apify_contact_provider = ApifyContactDiscoveryProvider(
            apify_runner,
            actor_id=apify_contact_actor_config["actor_id"],
            actor_input_template={
                "personTitleIncludes": title_filter,
                **({"personLocationCityIncludes": [location.city_or_area]} if location.city_or_area else {}),
                **({"personLocationCountryIncludes": [location.country]} if location.country else {}),
            },
            field_map=apify_contact_actor_config["field_map"],
            company_name_filter_key=apify_contact_actor_config.get("company_name_filter_key"),
            max_items=apify_contact_actor_config.get("max_items", 5),
            max_total_charge_usd=apify_contact_actor_config.get("max_total_charge_usd", 1.0),
        )
        contact_discovery_providers.append((ApifyContactDiscoveryProvider.NAME, apify_contact_provider))
    if contact_discovery_fallback is not None:
        contact_discovery_providers.append((contact_discovery_fallback_name, contact_discovery_fallback))

    return HunterSourceAdapter(
        conn,
        HunterSourceAdapterConfig(
            company_discovery_provider_name=FallbackCompanyDiscoveryProvider.NAME,
            company_discovery_provider=company_discovery_provider,
            contact_discovery_providers=contact_discovery_providers,
            email_finder_provider_name=email_finder_provider_name,
            email_finder_provider=email_finder_provider,
            tiers=tiers,
            cost_policy=cost_policy,
            domain_resolution_provider=domain_resolution_provider,
        ),
        run_id=run_id,
    )


def overture_name_evidence_terms_by_industry(
    campaigns: list[Campaign], overture_industry_mapping: OvertureIndustryMappingConfig | None,
) -> dict[str, list[str]]:
    """{industry: evidence terms} for every require_name_evidence industry -
    the union of company_keyword_includes + company_name_includes of every
    active campaign whose leadsfinder_keywords.stamp_industry is that
    industry (deduplicated, order kept). An empty list means "required but
    no vocabulary configured" - the caller then builds no Overture source."""
    if overture_industry_mapping is None:
        return {}
    result: dict[str, list[str]] = {}
    for industry in overture_industry_mapping.require_name_evidence:
        terms: list[str] = []
        for c in campaigns:
            kw = c.leadsfinder_keywords
            if c.active and kw and kw.stamp_industry == industry:
                terms.extend(list(kw.company_keyword_includes or []) + list(kw.company_name_includes or []))
        result[industry] = list(dict.fromkeys(t for t in terms if t))
    return result


def plan_fallback_aware_sourcing_for_location(
    location: LocationCoverage,
    hunter_client: HunterClient,
    tiers: TitleTierLists,
    conn: sqlite3.Connection,
    cost_policy: CostPolicyConfig,
    *,
    campaigns: list[Campaign],
    hunter_industry_mapping: HunterIndustryMappingConfig,
    osm_industry_mapping: OsmIndustryMappingConfig | None = None,
    osm_transport: OverpassTransport | None = None,
    la_industry_mapping: LaNaicsIndustryMappingConfig | None = None,
    la_transport: SocrataTransport | None = None,
    overture_industry_mapping: OvertureIndustryMappingConfig | None = None,
    overture_geography_bbox: OvertureGeographyBboxConfig | None = None,
    overture_transport: OverturePlacesTransport | None = None,
    apify_industry_mapping: ApifyIndustryMappingConfig | None = None,
    apify_runner=None,
    apify_company_actor_config: dict | None = None,
    apify_contact_actor_config: dict | None = None,
    domain_resolution_provider: DomainResolutionProvider | None = None,
    minelead_email_finder_provider: EmailFinderProvider | None = None,
    source_priority: list[str] | None = None,
    country_code: str = "US",
    run_id: str | None = None,
    contact_discovery_fallback: ContactDiscoveryProvider | None = None,
    contact_discovery_fallback_name: str = "website_team_page_scraper",
) -> LocationSourcingPlan:
    """The provider-independent entry point (2026-09-11): plans sourcing
    using Hunter's mapping AND (if given) Overture's/OSM's/LA open-data's
    mapping, combined via leadgen.sourcing.company_discovery.
    combine_industry_sourcing_plans() (source-count-agnostic — works
    identically for any number of plans) so a canonical industry is only
    relevant_but_currently_unsourceable (skipped_scopes) when NO configured
    source has a confirmed mapping for it — never merely because Hunter's
    own taxonomy lacks one (this task's §16).

    `source_priority` (2026-09-14) is the CONFIG-DRIVEN order sources are
    tried in — pass config/company_discovery_sources.yaml's `priority` list
    (via leadgen.campaigns.loader.load_company_discovery_source_priority())
    for a real run; omitting it falls back to
    build_fallback_aware_industry_scoped_adapter's DEFAULT_SOURCE_PRIORITY
    (Hunter, then Overture, then LA open data) so existing callers/tests are
    unaffected.

    `overture_geography_bbox` (2026-09-17, config/overture_geography_bbox.yaml)
    supplies the real numeric bbox for `location.city_or_area` — Overture is
    silently not built for a location with no entry there, same "never
    search without a confirmed input" discipline as every other source.

    If every optional mapping/transport is omitted (the default), this
    behaves identically to plan_hunter_sourcing_for_location() in terms of
    WHICH industries are covered (Hunter-only) — the only difference is
    company discovery for each runs through FallbackCompanyDiscoveryProvider's
    single-source chain rather than a bare HunterDiscoverProvider, so
    Hunter's own runtime unavailability/quota exhaustion for a given call is
    still recorded the same way, just one layer of indirection down."""
    overture_bbox = (overture_geography_bbox.bbox.get(location.city_or_area or "") if overture_geography_bbox else None)
    # Overture cannot be built at all without a real bbox for THIS location
    # (see build_fallback_aware_industry_scoped_adapter's overture_buildable
    # check) - so its mapping must not count toward "sourceable" in the
    # planning stage either, or an Overture-only industry would be reported
    # as covered here and then fail to build below. Treated as an empty
    # mapping for this location, never a crash, never a silent guess.
    effective_overture_mapping = (overture_industry_mapping.mapping if overture_industry_mapping and overture_bbox else {})
    # 2026-10-23: industries whose Overture categories are mixed need the
    # owning specialist campaign's own vocabulary as per-place evidence
    # (OvertureIndustryMappingConfig.require_name_evidence). No vocabulary
    # configured -> that industry gets no Overture source at all (fail
    # closed), never an unfiltered mixed-category search.
    overture_evidence_terms = overture_name_evidence_terms_by_industry(campaigns, overture_industry_mapping)
    effective_overture_mapping = {
        industry: values for industry, values in effective_overture_mapping.items()
        if industry not in overture_evidence_terms or overture_evidence_terms[industry]
    }

    hunter_plan = plan_industry_scoped_sourcing(campaigns, hunter_industry_mapping.mapping)
    osm_plan = plan_industry_scoped_sourcing(campaigns, (osm_industry_mapping.mapping if osm_industry_mapping else {}))
    la_plan = plan_industry_scoped_sourcing(campaigns, (la_industry_mapping.mapping if la_industry_mapping else {}))
    overture_plan = plan_industry_scoped_sourcing(campaigns, effective_overture_mapping)
    apify_plan = plan_industry_scoped_sourcing(campaigns, (apify_industry_mapping.mapping if apify_industry_mapping else {}))
    combined = combine_industry_sourcing_plans(hunter_plan, apify_plan, overture_plan, osm_plan, la_plan)

    hunter_values_by_industry = dict(hunter_plan.mapped)
    osm_values_by_industry = dict(osm_plan.mapped)
    la_values_by_industry = dict(la_plan.mapped)
    overture_values_by_industry = dict(overture_plan.mapped)
    apify_values_by_industry = dict(apify_plan.mapped)

    adapters = [
        build_fallback_aware_industry_scoped_adapter(
            location, hunter_client, tiers, conn, cost_policy,
            canonical_industry=canonical,
            hunter_industry_values=hunter_values_by_industry.get(canonical),
            osm_shop_tags=osm_values_by_industry.get(canonical),
            osm_transport=osm_transport,
            la_naics_codes=la_values_by_industry.get(canonical),
            la_transport=la_transport,
            overture_categories=overture_values_by_industry.get(canonical),
            overture_bbox=overture_bbox,
            overture_transport=overture_transport,
            overture_name_evidence_terms=overture_evidence_terms.get(canonical),
            apify_categories=apify_values_by_industry.get(canonical),
            apify_runner=apify_runner,
            apify_company_actor_config=apify_company_actor_config,
            apify_contact_actor_config=apify_contact_actor_config,
            domain_resolution_provider=domain_resolution_provider,
            minelead_email_finder_provider=minelead_email_finder_provider,
            source_priority=source_priority,
            country_code=country_code, run_id=run_id,
            contact_discovery_fallback=contact_discovery_fallback,
            contact_discovery_fallback_name=contact_discovery_fallback_name,
        )
        for canonical, _ in combined.mapped
    ]

    return LocationSourcingPlan(
        adapters=adapters,
        sourced_scopes=combined.sourced_scopes,
        skipped_scopes=list(combined.unmapped),
    )
