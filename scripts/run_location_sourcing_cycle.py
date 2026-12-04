"""Production entrypoint for the geographic SOURCING cycle. Since
2026-09-08 ("continuous campaign-coverage/replenishment" requirement) this
script has TWO modes, selected via --mode:

  --mode deficit (DEFAULT, and what the scheduled 08:00 task now runs):
    Runs in two phases. PHASE 1 (2026-09-11): the KEYWORD leads-finder
    pass (_run_keyword_leads_finder_pass()) — runs EVERY scheduled cycle
    for EVERY specialist campaign (05 e-liquid, 06 cigarette/tobacco, 07
    candle, 08 soap) that declares config/campaigns.yaml
    `leadsfinder_keywords`, whether or not that campaign currently shows a
    deficit (the client's requirement: a steady daily inflow to ALL
    campaigns, building inventory/reserve, not only reacting once a
    campaign runs short). Asks the pipelinelabs/leads-finder Actor for a
    small, config-sized, resumable batch of USA companies matching that
    campaign's product keywords (the method the client used manually for
    soap/e-liquid) and feeds it through the full run_pipeline().
    Self-limits on the tracked Apify free-budget pool; covers each
    campaign's search one US-state slice at a time (tracked in SQLite, and
    restarted automatically when the campaign's keywords are edited) so no
    lead/spend repeats day to day.
    PHASE 2:
    leadgen.pipeline.run_campaign_deficit_driven_sourcing_cycle() —
    CAMPAIGN DEMAND drives sourcing. Every ACTIVE campaign's real,
    RESERVE-AWARE sourcing_deficit (target_tracking.compute_sourcing_
    deficits() — today's own daily_remaining, or a thinner-than-configured
    future-cycle buffer, whichever is larger) is computed fresh; every
    campaign with a real deficit is targeted in ONE call (no live campaign
    is silently ignored because a different campaign's city/provider
    combination happened to satisfy IT first — CLAUDE.md's core
    requirement for this task). Walks the FULL configured US location
    pool (config/location_coverage.yaml — no longer a 5-city ceiling, see
    that file's own 2026-09-08 entries) for exactly those campaigns' own
    industries, advancing to the next configured city the moment one
    location's relevant units are exhausted — a location being exhausted
    is NOT the same as a campaign being exhausted (CLAUDE.md item 3).
    Bounded per invocation (--max-units-total / --max-locations, both
    REQUIRED, no unbounded default) and fully resumable — a later
    invocation (the NEXT scheduled 08:00 run) picks up exactly where this
    one left off via the same real, persisted location_industry_units
    checkpoint table run_bounded_location_sourcing_cycle() already uses,
    so nothing is re-sourced and no provider credit is re-spent.

  --mode broad: the ORIGINAL, still fully supported, single-active-
    location COMPREHENSIVE cycle (leadgen.pipeline.
    run_bounded_location_sourcing_cycle()) — see below for its own
    documented behavior. Useful for deliberately building out full,
    all-industry coverage at one specific city regardless of which
    campaigns currently have a deficit there. Requires --confirm-location
    and --max-industries, exactly as before this task.

--mode broad's documented behavior (2026-09-02 client requirement: USA ->
one active state at a time -> sequential city/area coverage, tracked in
SQLite's location_coverage table):

This is a SEPARATE concept from scripts/run_outreach_cycle.py's outreach
REUSE cycle (retained campaign matches for already-known leads) — the two
must never be mixed, and neither triggers the other.

Chain this script runs for real (Hunter/Apify wiring ACTIVATED 2026-09-20;
bounded/resumable batching ADDED 2026-09-21):

    config/location_coverage.yaml -> active state -> next city/area
      -> Hunter -> Apify -> Overture -> LA Open Data, ONE call per unique
         confirmed-mapped canonical campaign industry, each filtered to
         that city/area — never one call per campaign, never a
         location-only call
      -> at most --max-industries of those canonical-industry UNITS are
         actually processed THIS execution (2026-09-21 controlled-live
         safeguard, see below) — each one's completion is persisted
         (leadgen/storage/repository.py location_industry_units)
         IMMEDIATELY after it finishes, before the next unit is attempted,
         so a crash mid-run loses at most the one unit in flight
      -> the existing, UNMODIFIED lead pipeline (sourcing -> normalize ->
         dedup -> eligibility -> enrichment -> verification -> routing ->
         outreach selection -> export) runs per unit
      -> coverage statistics recorded back onto that location's row after
         each unit
      -> that location is marked completed ONLY once EVERY one of its
         units has actually been processed (never after just one bounded
         batch) — the next queued city becomes eligible automatically on
         a LATER run, once this one's units are all done

Canonical industries with NO confirmed mapping from ANY configured source
are reported as relevant_but_currently_unsourceable scopes and are NOT
sourced. There is deliberately no location-only fallback. If NOTHING is
mapped, the cycle stops with status "no_mapped_industries" and leaves the
location in_progress rather than falsely marking it covered.

CONTROLLED-LIVE SAFEGUARD (2026-09-21, item 3 of the "finish production
automation wiring" follow-up task): this script now REFUSES to perform any
real sourcing — in EITHER --dry-run or --live mode — unless the operator
explicitly passes:

    --max-industries N        (REQUIRED, N >= 1 - the bounded batch size;
                                there is no unbounded default, and an
                                unbounded first live run is refused)
    --confirm-location "STATE/CITY"   (REQUIRED - must exactly match the
                                location select_next_sourcing_location()
                                actually picks next, e.g. "CA/Los Angeles" -
                                a defense against unknowingly sourcing a
                                different location than intended)

Optionally:

    --max-companies-per-industry N   (further caps how many companies each
                                unit's own company-discovery step may
                                return this run - never increases any
                                provider's own configured limit, only
                                decreases it; see _cap_adapter_companies())

--dry-run respects the exact same --max-industries bound as --live (only
the final Google Sheets write is skipped) — it does NOT silently process
every mapped industry, and it does NOT persist unit/location completion
(leadgen.pipeline.run_bounded_location_sourcing_cycle()'s own dry_run
handling) — so validating repeatedly via --dry-run can never accidentally
lock a location out of being completed for real later.

Run (deficit mode - the new default, and what the scheduler now invokes):
    python scripts/run_location_sourcing_cycle.py
       --max-units-total 6 --max-locations 3
       [--campaigns camp-05,camp-06] [--max-companies-per-industry N]
       [--dry-run | --live]

Run (broad mode - the original, still-supported comprehensive cycle):
    python scripts/run_location_sourcing_cycle.py --mode broad
       --confirm-location "CA/Los Angeles" --max-industries 3
       [--max-companies-per-industry N] [--dry-run | --live]
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import leadgen.campaigns.target_tracking as target_tracking
from leadgen import config as leadgen_config
from leadgen.campaigns.loader import (
    load_campaigns,
    load_company_discovery_source_priority,
    load_cost_policy,
    load_data_policy,
    load_hunter_industry_mapping,
    load_la_naics_industry_mapping,
    load_location_coverage_config,
    load_osm_industry_mapping,
    load_overture_geography_bbox,
    load_overture_industry_mapping,
    load_pipeline_config,
)
from leadgen.campaigns.schema import CostPolicyConfig, PipelineConfig
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation
from leadgen.common import keep_awake
from leadgen.common.ids import new_id, now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.run_lock import RunLock, RunLockHeld
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.observability.run_log import finalize_interrupted_runs
from leadgen.pipeline import (
    run_bounded_location_sourcing_cycle,
    run_campaign_deficit_driven_sourcing_cycle,
    run_pipeline,
)
from leadgen.sourcing.base import SourcingResult
from leadgen.sourcing.company_discovery import (
    IndustryMappingError,
    combine_industry_sourcing_plans,
    plan_industry_scoped_sourcing,
)
from leadgen.sourcing.location_coverage import select_next_sourcing_location
from leadgen.sourcing.us_states import state_full_name
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult

# 2026-09-20 "finish production automation wiring" task, item 22: only one
# sourcing run at a time. Its OWN lock, separate from the outreach-reuse
# cycle's (CLAUDE.md: the two cycles must never be mixed/block each other).
_LOCK_PATH = REPO_ROOT / "data" / "locks" / "location_sourcing_cycle.lock"


class _NotConfiguredEnrichmentProvider:
    """Same reasoning as scripts/run_pipeline.py's own stand-in: no real
    enrichment provider is approved yet. Structurally unreachable while
    the source adapter factory below returns None (no leads ever reach
    this stage), kept for when real sourcing is eventually activated."""

    def fetch(self, lead, fields):
        return EnrichmentResult(status=ProviderStatus.BLOCKED_BY_COST_POLICY, fields={})


class _NotConfiguredVerificationProvider:
    def verify(self, email: str) -> VerificationCallResult:
        return VerificationCallResult(provider_status="blocked_by_cost_policy", reason="no real verification provider configured yet")


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _CappedDiscoveryProvider:
    """2026-09-21 controlled-live safeguard (--max-companies-per-industry):
    wraps a real CompanyDiscoveryProvider and truncates its result to at
    most `cap` companies BEFORE contact discovery ever runs on the extras -
    truncating after the fact would not save any provider cost, since
    contact discovery already ran for every company by then. Same pattern
    already proven in this project's own real controlled-test scripts
    (e.g. scripts/run_real_final_controlled_pipeline_test_20260919.py)."""

    def __init__(self, inner, cap: int):
        self.inner = inner
        self.cap = cap

    def discover(self):
        result = self.inner.discover()
        if len(result.companies) > self.cap:
            return dataclasses.replace(result, companies=result.companies[: self.cap])
        return result


def _cap_adapter_companies(adapter, cap: int | None):
    """Returns `adapter` unchanged if cap is None (no additional limit
    requested) - otherwise a new HunterSourceAdapter wrapping the SAME
    config with its company_discovery_provider capped. Never mutates the
    original adapter."""
    if cap is None:
        return adapter
    from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter

    capped_config = dataclasses.replace(
        adapter.config, company_discovery_provider=_CappedDiscoveryProvider(adapter.config.company_discovery_provider, cap),
    )
    return HunterSourceAdapter(adapter.conn, capped_config, run_id=adapter.run_id)


def _build_location_source_adapter_factory(
    cost_policy: CostPolicyConfig, campaigns, industry_mapping, osm_industry_mapping,
    la_industry_mapping, overture_industry_mapping, overture_geography_bbox,
    company_discovery_source_priority, conn, pipeline_config: PipelineConfig,
    budget_workflow_run_id: str | None = None,
):
    """ACTIVATED 2026-09-20 ("finish production automation wiring" task,
    item 1/9). Returns a real factory wired to Hunter (primary) -> Apify
    (pipelinelabs, cost_tier: free_budget - see config/cost_policy.yaml) ->
    Overture Places -> LA Open Data, per config/company_discovery_sources
    .yaml's configured priority. OSM is deliberately left OUT (this task's
    explicit instruction) - its adapter/module stays fully implemented and
    available, simply never passed to source_priority here.

    Every source's OWN cost_policy entry is checked independently by
    FallbackCompanyDiscoveryProvider at call time (unchanged) - this
    function grants no approval of its own; it only wires together
    providers that are ALREADY configured enabled/approved. If
    HUNTER_API_KEY is not set this returns None (sourcing stays inert) -
    the same "prepared but not activated" fallback this file has always had
    for missing credentials, never a crash.

    Apify's max_items (both company and contact actor configs) is capped
    to leadgen.campaigns.target_tracking.compute_recommended_apify_max_items()
    - the smallest useful batch given every active campaign's CURRENT
    unmet daily deficit, never more than config/apify_actors.yaml's own
    ceiling (this task's item 12/13: "do not request 100 when 12 is
    needed"). Apify's real, free, read-only account-usage endpoint is
    refreshed once here automatically (refresh_apify_budget_pool) so the
    quota gate has a fresh observation - no manual step required for a
    scheduled run (this task's item 11)."""
    import os

    import yaml

    from leadgen.campaigns.loader import load_apify_industry_mapping
    from leadgen.campaigns.target_tracking import compute_recommended_apify_max_items
    from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
    from leadgen.sourcing.apify_client import (
        THIRD_QUOTA_ACCOUNT,
        ApifyClient,
        RequestsHttpTransport as ApifyHttpTransport,
        refresh_apify_budget_pool,
        select_apify_account,
    )
    from leadgen.sourcing.apify_company_discovery import RealApifyRunner
    from leadgen.sourcing.contact_discovery import title_tiers_from_campaigns
    from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
    from leadgen.sourcing.hunter_location_source import plan_fallback_aware_sourcing_for_location
    from leadgen.sourcing.la_open_data_company_discovery import RequestsSocrataTransport
    from leadgen.sourcing.minelead_email_finder import MineleadEmailFinderProvider
    from leadgen.sourcing.minelead_email_finder import RequestsHttpTransport as MineleadHttpTransport
    from leadgen.sourcing.osm_company_discovery import RequestsOverpassTransport
    from leadgen.sourcing.overture_places_company_discovery import PyArrowOverturePlacesTransport
    from leadgen.sourcing.scraping import RequestsFetcher, WebsiteTeamPageProvider

    api_key = os.environ.get("HUNTER_API_KEY")
    if not api_key:
        return None

    client = HunterClient(api_key, RequestsHttpTransport())
    tiers = title_tiers_from_campaigns(campaigns)
    scraper_fallback = WebsiteTeamPageProvider(RequestsFetcher())

    # 2026-09-07 EXPLICIT HUMAN AUTHORIZATION: "I am explicitly authorizing
    # you to activate the existing OSM candle source path... Enable OSM
    # only for legitimate candle/home-fragrance company discovery."
    # 2026-09-08 (later, same-day follow-up) EXPLICIT HUMAN AUTHORIZATION,
    # extended: "you can enable and use OSM specifically for candles and
    # vape/E cigarette industries" — given AFTER being told OSM's own real
    # 2026-09-13 confirmation for shop=e-cigarette returned 5-for-5
    # consumer retail storefronts (Vaper Venue, Skye's The Limit Vapor
    # Shop, Chill N Vape Lounge, Dab Nation, 1321 Venice), not packaging-
    # buying manufacturers — that finding is NOT reversed, it is a real,
    # known tradeoff the human explicitly accepted. Every OTHER OSM-mapped
    # industry (Pet Products, Toys & Games, Stationery, Cannabis / Pre-
    # Roll) stays exactly as disabled/unauthorized as before — this
    # authorization is scoped to exactly these two industries, not a
    # blanket OSM enable. Rather than edit config/osm_industry_mapping.yaml
    # itself (which would silently also enable those other industries, and
    # would erase the documented "unsuitable, human decision required"
    # status this real investigation produced for them), the loaded
    # mapping is filtered down to ONLY the authorized canonical industries
    # right here, at the wiring layer, before it is ever passed to
    # plan_fallback_aware_sourcing_for_location(). Company discovery via
    # OSM is still just ONE stage - the existing title-tier scoring,
    # minimum_score, exclusions, verification hard gate (§12A), and
    # suppression checks (§13) are completely unmodified and still the
    # only thing that can ever qualify a company found this way; an OSM
    # industry-tag match alone is never sufficient (CLAUDE.md §14 -
    # industry_match is one scoring factor among several) — real retail
    # vape shops are expected to mostly fail the title-tier gate (no
    # Procurement/Purchasing/Buyer/Owner contact discoverable), which is
    # the qualification bar working as designed, not a bug.
    _OSM_AUTHORIZED_INDUSTRIES = {"Candles & Home Fragrance", "Vape & E-Cigarette"}
    osm_transport = RequestsOverpassTransport()
    osm_industry_mapping = dataclasses.replace(
        osm_industry_mapping,
        mapping={k: v for k, v in osm_industry_mapping.mapping.items() if k in _OSM_AUTHORIZED_INDUSTRIES},
    )

    # Overture Places and LA Open Data ACTIVATED (config/cost_policy.yaml,
    # 2026-09-20) - both real, confirmed-working transports, per this
    # task's item 9.
    la_transport = RequestsSocrataTransport()
    overture_transport = PyArrowOverturePlacesTransport()

    minelead_key = os.environ.get("MINELEAD_API_KEY")
    minelead_provider = MineleadEmailFinderProvider(minelead_key, MineleadHttpTransport(), conn) if minelead_key else None

    # Apify (pipelinelabs) - free_budget tier, no runtime config edit
    # needed (config/cost_policy.yaml, leadgen/common/cost_policy.py).
    apify_industry_mapping = load_apify_industry_mapping(REPO_ROOT / "config" / "apify_industry_mapping.yaml")
    apify_runner = None
    apify_company_actor_config = None
    apify_contact_actor_config = None
    apify_selection = select_apify_account(conn, cost_policy)
    apify_token = apify_selection.api_token
    cost_policy = apify_selection.cost_policy
    if apify_token:
        if apify_selection.quota_account != "apify":
            print(f"  Apify: primary account (APIFY_API_TOKEN_1) confirmed exhausted - "
                  f"using fallback account (quota_account={apify_selection.quota_account!r})")
        apify_client = ApifyClient(apify_token, ApifyHttpTransport())
        apify_runner = RealApifyRunner(apify_client)
        if apify_selection.quota_account == THIRD_QUOTA_ACCOUNT:
            budget_config = apify_selection.cost_policy.apify_paid_budgets.get("token_3")
            if budget_config is not None:
                apify_runner = BudgetGuardedApifyRunner(
                    apify_runner, conn, budget_config, apify_selection.cost_policy, run_id=budget_workflow_run_id,
                    workflow_name="run_location_sourcing_cycle", campaign_id=None,
                    task="company_or_contact_or_domain_discovery",
                )
        refresh_apify_budget_pool(conn, apify_client, quota_account=apify_selection.quota_account)  # free, read-only
        with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
            apify_actors_raw = yaml.safe_load(fh)
        apify_company_actor_config = dict(apify_actors_raw["company_discovery_actors"]["pipelinelabs_leads_finder"])
        apify_contact_actor_config = dict(apify_actors_raw["contact_discovery_actors"]["pipelinelabs_leads_finder"])
        # Item 12/13: smallest useful batch, never more than the configured
        # ceiling - shared across company+contact actor configs since the
        # existing architecture builds one shared config per location run,
        # not per canonical industry (see this function's own docstring).
        recommended_max_items = compute_recommended_apify_max_items(
            conn, campaigns, pipeline_config,
            configured_default=min(apify_company_actor_config.get("max_items", 10), apify_contact_actor_config.get("max_items", 5)),
        )
        apify_company_actor_config["max_items"] = recommended_max_items
        apify_contact_actor_config["max_items"] = recommended_max_items
        print(f"  Apify max_items capped to {recommended_max_items} (smallest useful batch for today's unmet campaign deficits)")

    # 2026-09-07 "resolve the manual replenishment run's real blockers"
    # task, item 3: a real Overture-discovered company with no domain
    # (confirmed real gap - see leadgen/sourcing/apify_domain_resolution.py's
    # module docstring) gets one evidence-based resolution attempt via the
    # SAME already-approved Apify actor/account, before being skipped.
    # Reuses apify_company_actor_config's own field_map (website ->
    # companyDomain) - no separate/duplicated actor config. None when Apify
    # itself isn't configured (no APIFY_API_TOKEN) - same "prepared but not
    # activated" convention as every other optional source here.
    domain_resolution_provider = None
    if apify_runner is not None and apify_company_actor_config is not None:
        from leadgen.sourcing.apify_domain_resolution import ApifyDomainResolutionProvider

        domain_resolution_provider = ApifyDomainResolutionProvider(
            conn, cost_policy, apify_runner,
            actor_id=apify_company_actor_config["actor_id"],
            field_map=apify_company_actor_config["field_map"],
            company_name_filter_key=apify_contact_actor_config.get("company_name_filter_key") or "companyNameIncludes",
            max_total_charge_usd=apify_company_actor_config.get("max_total_charge_usd", 1.0),
        )

    return lambda location: plan_fallback_aware_sourcing_for_location(
        location, client, tiers, conn, cost_policy,
        campaigns=campaigns, hunter_industry_mapping=industry_mapping,
        osm_industry_mapping=osm_industry_mapping, osm_transport=osm_transport,
        la_industry_mapping=la_industry_mapping, la_transport=la_transport,
        overture_industry_mapping=overture_industry_mapping,
        overture_geography_bbox=overture_geography_bbox, overture_transport=overture_transport,
        apify_industry_mapping=apify_industry_mapping, apify_runner=apify_runner,
        apify_company_actor_config=apify_company_actor_config,
        apify_contact_actor_config=apify_contact_actor_config,
        minelead_email_finder_provider=minelead_provider,
        source_priority=company_discovery_source_priority,
        contact_discovery_fallback=scraper_fallback,
        domain_resolution_provider=domain_resolution_provider,
    )


def _build_bounceverify_provider(conn, cost_policy: CostPolicyConfig, budget_workflow_run_id: str | None = None):
    """2026-10-12 TEMPORARY "BounceVerify-first" arrangement - see
    scripts/run_pipeline.py's identical function for the full rationale
    (duplicated here, not cross-imported, matching this pair of scripts'
    existing convention of each independently owning its own copy of
    _build_verification_provider).

    `budget_workflow_run_id` (2026-10-17, optional): when select_apify_
    account() selects the third, genuinely PAID account (apify_client.
    THIRD_QUOTA_ACCOUNT), the real runner is wrapped in leadgen/common/
    apify_paid_budget.py's BudgetGuardedApifyRunner so every real
    BounceVerify call against it is checked by that account's circuit
    breaker immediately before spending anything - exactly like accounts
    1/2, BounceVerify's OWN cost_policy/max_total_charge_usd gates are
    completely unaffected; this is a second, independent layer. None (the
    caller's own choice) means "no per-workflow correlation id available" -
    the per-workflow $ /count caps then simply see zero prior calls for
    this specific call, which is always at least as strict as having a
    real id (never less safe)."""
    import yaml

    from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
    from leadgen.sourcing.apify_client import THIRD_QUOTA_ACCOUNT, ApifyClient
    from leadgen.sourcing.apify_client import RequestsHttpTransport as ApifyHttpTransport
    from leadgen.sourcing.apify_client import select_apify_account
    from leadgen.sourcing.apify_company_discovery import RealApifyRunner
    from leadgen.verification.bounceverify_verify import BounceVerifyConfig, BounceVerifyProvider

    selection = select_apify_account(conn, cost_policy)
    if not selection.api_token:
        return None

    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actors_raw = yaml.safe_load(fh)
    actor_cfg = actors_raw["email_verification_actors"]["bounceverify_email_verifier"]

    client = ApifyClient(selection.api_token, ApifyHttpTransport())
    runner = RealApifyRunner(client)
    if selection.quota_account == THIRD_QUOTA_ACCOUNT:
        budget_config = selection.cost_policy.apify_paid_budgets.get("token_3")
        if budget_config is not None:
            runner = BudgetGuardedApifyRunner(
                runner, conn, budget_config, selection.cost_policy, run_id=budget_workflow_run_id,
                workflow_name="run_location_sourcing_cycle", campaign_id=None, task="bounceverify_email_verification",
            )
    return BounceVerifyProvider(
        runner, BounceVerifyConfig(actor_id=actor_cfg["actor_id"], max_total_charge_usd=actor_cfg["max_total_charge_usd"]),
    )


def _build_verification_provider(
    conn, cost_policy: CostPolicyConfig, verification_mode: str = "provider_chain",
    budget_workflow_run_id: str | None = None,
):
    """Returns (provider_name, provider, status_mapping) for verify_email()
    - see scripts/run_pipeline.py's identical function for the full
    rationale. ACTIVATED 2026-09-11 (hunter_email_verifier +
    abstract_api_email_verification); EmailAwesome added 2026-09-10 (client
    supplied the key + working curl, chain step after Abstract - see
    leadgen/verification/emailawesome_verify.py); MailVeri deliberately
    excluded (mailveri_provider=None) - confirmed non-functional across five
    real calls, see leadgen/verification/mailveri_verify.py. mx_host_lookup
    (2026-09-14, bounce-investigation follow-up) is always wired to a real
    DnsPythonMxHostLookup — local DNS, zero-cost, purely additive visibility
    metadata, never consulted by the export gate — see
    ChainedVerificationProvider's docstring.

    `verification_mode` (2026-10-09, optional, defaults to "provider_chain" -
    see scripts/run_pipeline.py's identical parameter for the full
    rationale): "local_only" builds the same ChainedVerificationProvider
    with every real leg set to None, which that class already treats as
    "skip, no call" - no new code path, just a deliberate choice of legs."""
    import os

    from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
    from leadgen.verification.abstract_api_verify import AbstractApiVerificationProvider
    from leadgen.verification.abstract_api_verify import RequestsHttpTransport as AbstractHttpTransport
    from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING, ChainedVerificationProvider
    from leadgen.verification.emailawesome_verify import EmailAwesomeVerificationProvider
    from leadgen.verification.emailawesome_verify import RequestsHttpTransport as EmailAwesomeHttpTransport
    from leadgen.verification.hunter_email_verifier import HunterEmailVerifierProvider
    from leadgen.verification.local_fallback_verify import CachingMxResolver, DnsPythonMxResolver
    from leadgen.verification.mx_provider import DnsPythonMxHostLookup

    # 2026-10-09 "functional local verifier" - see scripts/run_pipeline.py's
    # identical wiring for the full rationale. Free, local DNS, used by the
    # terminal local check in both modes; never weakens the export gate.
    mx_resolver = CachingMxResolver(DnsPythonMxResolver())

    if verification_mode == "local_only":
        print("  Verification mode: LOCAL-ONLY (config/pipeline.yaml verification_mode=local_only) - "
              "Hunter/Abstract/EmailAwesome/MailVeri will NOT be called; only local conservative checks run "
              "(syntax, disposable-domain, role-account, real MX presence), which can never produce a "
              "'verified' result (CLAUDE.md §12A).")
        chain = ChainedVerificationProvider(
            conn, cost_policy, hunter_provider=None, abstract_provider=None,
            emailawesome_provider=None, mailveri_provider=None,
            mx_host_lookup=DnsPythonMxHostLookup(), mx_resolver=mx_resolver,
        )
        return "verification_fallback_chain", chain, CHAINED_VERIFICATION_STATUS_MAPPING

    hunter_key = os.environ.get("HUNTER_API_KEY")
    abstract_key = os.environ.get("ABSTRACT_API_KEY") or os.environ.get("ABSTRACT_API_EMAIL_VALIDATION_KEY")
    emailawesome_key = os.environ.get("EMAILAWESOME_API_KEY") or os.environ.get("emailawesome_api_key")
    hunter_provider = HunterEmailVerifierProvider(HunterClient(hunter_key, RequestsHttpTransport())) if hunter_key else None
    abstract_provider = AbstractApiVerificationProvider(abstract_key, AbstractHttpTransport()) if abstract_key else None
    emailawesome_provider = (
        EmailAwesomeVerificationProvider(emailawesome_key, EmailAwesomeHttpTransport()) if emailawesome_key else None
    )
    # 2026-10-17 strict provider priority: the PAID Apify BounceVerify actor is
    # the LAST resort in this one chain - ChainedVerificationProvider only
    # tries it once every configured provider above is genuinely exhausted
    # or unauthorized for this email (never on an inconclusive result, a
    # transient error, or an unknown quota state).
    bounceverify_provider = _build_bounceverify_provider(conn, cost_policy, budget_workflow_run_id)
    print("  Verification order: EmailAwesome -> Hunter verifier -> Abstract -> (MailVeri, disabled) -> "
          f"BounceVerify/Apify LAST RESORT ({'configured' if bounceverify_provider is not None else 'not configured'}) "
          "-> local conservative check")
    if (hunter_provider is None and abstract_provider is None and emailawesome_provider is None
            and bounceverify_provider is None):
        return "no_real_verification_provider_configured", _NotConfiguredVerificationProvider(), {}
    chain = ChainedVerificationProvider(
        conn, cost_policy, hunter_provider=hunter_provider, abstract_provider=abstract_provider,
        emailawesome_provider=emailawesome_provider, mailveri_provider=None,
        bounceverify_provider=bounceverify_provider,
        mx_host_lookup=DnsPythonMxHostLookup(), mx_resolver=mx_resolver,
    )
    return "verification_fallback_chain", chain, CHAINED_VERIFICATION_STATUS_MAPPING


_KEYWORD_LEADS_FINDER_FIELD_MAP = {
    "first_name": "firstName", "last_name": "lastName", "job_title": "title", "email": "email",
    "company_name": "companyName", "company_domain": "companyDomain", "source_record_id": "linkedinUrl",
}


_WHOLE_USA_SLICE = "*"  # sentinel slice = no state filter (used only when no slice list is supplied)
_MAX_SLICE_HOPS_PER_RUN = 4  # exhausted slices a single campaign may skip past in ONE run


def _campaign_buyer_titles(campaign) -> list[str]:
    """The campaign's own ICP title lists (primary + secondary + executive),
    de-duplicated in order — sent to the Actor as personTitleIncludes so it
    returns people who can actually score for this campaign instead of
    random employees (HR/IT/accounting) that fail the ICP title tier."""
    rules = campaign.icp_rules
    seen: dict[str, None] = {}
    for title in [*rules.title_keywords_primary, *rules.title_keywords_secondary, *rules.title_keywords_executive]:
        seen.setdefault(title, None)
    return list(seen)


def _keyword_signature(campaign, titles: list[str], function_excludes: list[str] | None = None) -> str:
    """Stable hash of everything that defines the Actor's saved-search
    fingerprint for this campaign (keywords, company-name terms, buyer
    titles, and - only when the title-independent role filter is on - the
    excluded functions). Editing any of them changes it, which restarts the
    campaign's state slices (repository.next_keyword_slice). Without
    function_excludes the hash is byte-identical to before 2026-10-30."""
    import hashlib
    import json

    kw = campaign.leadsfinder_keywords
    parts = [sorted(kw.company_keyword_includes), sorted(kw.company_name_includes), sorted(titles)]
    if function_excludes:
        parts.append(sorted(function_excludes))
    payload = json.dumps(parts, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _run_keyword_leads_finder_pass(
    conn, campaigns_with_keywords, all_campaigns, pipeline_config, cost_policy, data_policy,
    verification_provider_name, verification_provider, verification_status_mapping,
    sheet_writer, *, dry_run, runner=None, slice_states=None, budget_workflow_run_id=None,
):
    """KEYWORD leads-finder pass (2026-09-11) — runs at the START of the
    deficit cycle, before the location walk, on EVERY scheduled run. For
    EVERY SPECIALIST campaign in `campaigns_with_keywords` (05/06/07/08 —
    every active campaign that declares config/campaigns.yaml
    `leadsfinder_keywords`), REGARDLESS of whether it currently shows a
    deficit — the client's requirement is a steady daily inflow of fresh
    keyword-sourced leads to ALL campaigns, building each one's
    inventory/reserve rather than only reacting once a campaign runs
    short. It asks the pipelinelabs/leads-finder Actor for a small,
    config-sized batch of USA companies matching that campaign's keywords
    (emailStatus "verified" applied by the adapter) AND its buyer job
    titles, one per-US-state SLICE at a time (`slice_states`, from
    config/location_coverage.yaml). The Actor does not paginate off
    customOffset (2026-09-18 finding), so slice exhaustion is tracked in
    SQLite (leadsfinder_keyword_slices): an exhausted slice hops to the next
    the same run; when every slice is exhausted the cycle wraps once with
    resetProgress=true. Feeds each batch through
    the COMPLETE, unmodified run_pipeline() — every gate (suppression,
    2-pass dedup, Phase-1 eligibility, the verification hard gate incl.
    EmailAwesome, Phase-3 routing + multi-campaign, outreach selection,
    export) applies exactly as for every other source.

    Self-limiting: skips cleanly (partial-run, logged — CLAUDE.md §7) when
    the tracked Apify free-budget pool is exhausted/unknown, when the cost
    policy blocks the provider, or when APIFY_API_TOKEN is absent.
    `pipeline_config.leadsfinder_keyword_max_items_per_campaign` = 0
    disables the pass entirely.

    `runner` is the injection seam for tests — a real
    RealApifyRunner is built from APIFY_API_TOKEN when it is None (the
    production path); a test passes a fake one and pre-seeds the Apify
    budget pool itself."""
    import math
    import os

    import yaml

    from leadgen.common.cost_policy import evaluate_provider
    from leadgen.common.quota_policy import evaluate_provider_quota
    from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource

    max_items = max(int(pipeline_config.leadsfinder_keyword_max_items_per_campaign), 0)
    specialists = [
        c for c in campaigns_with_keywords
        if c.leadsfinder_keywords
        and (c.leadsfinder_keywords.company_keyword_includes or c.leadsfinder_keywords.company_name_includes)
    ]

    print()
    print("=== Keyword leads-finder pass (specialist campaigns, BEFORE the location walk) ===")
    if max_items < 1:
        print("  skipped: leadsfinder_keyword_max_items_per_campaign is 0 (config/pipeline.yaml)")
        return
    if not specialists:
        print("  skipped: no target campaign this cycle declares leadsfinder_keywords with a current deficit")
        return

    provider_name = KeywordLeadsFinderSource.NAME  # "apify_keyword_leads_finder"
    decision = evaluate_provider(provider_name, cost_policy)
    if not decision.allowed:
        print(f"  BLOCKED by cost policy ({decision.reason}) - skipped")
        return

    if runner is None:
        from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
        from leadgen.sourcing.apify_client import THIRD_QUOTA_ACCOUNT, ApifyClient
        from leadgen.sourcing.apify_client import RequestsHttpTransport as ApifyHttpTransport
        from leadgen.sourcing.apify_client import refresh_apify_budget_pool
        from leadgen.sourcing.apify_client import select_apify_account
        from leadgen.sourcing.apify_company_discovery import RealApifyRunner

        apify_selection = select_apify_account(conn, cost_policy)
        token = apify_selection.api_token
        cost_policy = apify_selection.cost_policy
        if not token:
            print("  skipped: no APIFY_API_TOKEN_1/APIFY_API_TOKEN_2/APIFY_API_TOKEN_3 configured "
                  "(no database write, no Apify call)")
            return
        if apify_selection.quota_account != "apify":
            print(f"  Apify: primary account (APIFY_API_TOKEN_1) confirmed exhausted - "
                  f"using fallback account (quota_account={apify_selection.quota_account!r})")

        client = ApifyClient(token, ApifyHttpTransport())
        runner = RealApifyRunner(client)
        if apify_selection.quota_account == THIRD_QUOTA_ACCOUNT:
            budget_config = apify_selection.cost_policy.apify_paid_budgets.get("token_3")
            if budget_config is not None:
                runner = BudgetGuardedApifyRunner(
                    runner, conn, budget_config, apify_selection.cost_policy, run_id=budget_workflow_run_id,
                    workflow_name="run_location_sourcing_cycle", campaign_id=None, task="keyword_leads_finder",
                )
        refresh_apify_budget_pool(conn, client, quota_account=apify_selection.quota_account)  # free, read-only

    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actor_cfg = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]
    actor_id = actor_cfg["actor_id"]
    max_charge = float(actor_cfg.get("max_total_charge_usd", 1.0))
    # Honest per-call budget guard, in whole US-cents (the pool unit):
    # ~$1.5 per 1000 leads -> 0.15 cents/lead, rounded up.
    min_pool_remaining = max(1, math.ceil(max_items * 0.15))

    slices = list(slice_states) if slice_states else [_WHOLE_USA_SLICE]

    # 2026-10-19 "fair, least-recently-pulled-first keyword pass" fix - real
    # 2026-10-19 production finding: with the paid account's 5-calls-per-run
    # cap, camp-05 used 4 calls hopping California -> New York -> Illinois ->
    # Texas (all 100% duplicates for weeks) and camp-06 the 5th, so camp-07/08
    # never got a single search. Now:
    #   * campaigns take turns in ROUNDS - one call per still-active
    #     campaign per round - so every specialist gets its first call before
    #     any one of them gets a second;
    #   * each campaign's next state is the least-recently-pulled one
    #     (repository.next_keyword_slice(order="least_recently_pulled")):
    #     states never pulled under its current keywords first, then the
    #     oldest pull - a state that just returned duplicates goes to the
    #     back of the queue instead of being first again tomorrow.
    # Per-campaign stop rules are unchanged: a pull with genuinely new
    # candidates (or a dry run) ends that campaign's turn for today; an
    # exhausted or duplicate-only pull lets it take another turn next round,
    # bounded by _MAX_SLICE_HOPS_PER_RUN; any not-searched call stops the
    # whole pass.
    # 2026-10-25: specialists take turns in order of their UNMET SHARE of
    # their own target (sourcing deficit / mailboxes), largest first - real
    # finding: in config order camp-05/06 used the per-pass keyword cap in
    # every pass and camp-07/08 (the emptiest) never got a call. Ties keep
    # config order.
    _deficits = target_tracking.compute_sourcing_deficits(conn, all_campaigns, pipeline_config)
    specialists = sorted(
        specialists, key=lambda c: -(_deficits.get(c.campaign_id, 0) / max(len(c.mailboxes), 1)),
    )
    turns = [
        {"campaign": c, "kw": c.leadsfinder_keywords, "titles": _campaign_buyer_titles(c),
         "tried": set(), "done": False}
        for c in specialists
    ]

    # 2026-10-23 ADAPTIVE allocation + query variations (config/
    # keyword_discovery.yaml, leadgen/sourcing/keyword_variations.py) - real
    # production finding: for 5+ days every keyword pull for camp-05..08 was
    # 100% duplicates, yet the pass ran first every morning and used the
    # paid account's whole 5-calls-per-run cap, so the location walk (the
    # only path that was still finding new companies) got nothing. Now a
    # campaign whose last `lookback_pulls` recorded pulls ALL produced zero
    # genuinely new candidates is "unproductive": it gets at most
    # `probe_calls_when_unproductive` calls this run, spent on something
    # UNTRIED - a state slice never pulled under its current keywords, else
    # its next untried query variation (generated from its OWN configured
    # keywords; every result still passes the router's evidence rule). The
    # calls it does not use are left for the location walk. A campaign with
    # too little history, or any recent new candidate, keeps the previous
    # behaviour exactly.
    from leadgen.sourcing.domain_exclusion import build_exclusion_list
    from leadgen.sourcing.keyword_variations import generate_query_variations, load_keyword_discovery_config

    kd_config = load_keyword_discovery_config(REPO_ROOT / "config" / "keyword_discovery.yaml")
    role_excludes = kd_config.function_excludes if kd_config.title_independent else None
    for turn in turns:
        cid = turn["campaign"].campaign_id
        if kd_config.title_independent:
            # config/keyword_discovery.yaml role_filter: no buyer-title list and no
            # seniority filter - only irrelevant functions are excluded at the source.
            turn["titles"] = []
        yields = repository.recent_keyword_pull_yields(conn, cid, kd_config.lookback_pulls)
        turn["unproductive"] = len(yields) >= kd_config.lookback_pulls and sum(yields) == 0
        turn["calls_left"] = kd_config.probe_calls_when_unproductive if turn["unproductive"] else None
        turn["variations"] = generate_query_variations(turn["kw"].company_keyword_includes or [], kd_config)
        turn["tried_terms"] = set()
        repository.sync_query_terms(conn, cid, turn["variations"])
        # A query term whose LAST search found genuinely new candidates is
        # continued first (its saved search pages forward) - never abandoned
        # for state slices that are only returning duplicates.
        productive_term = repository.next_query_term(conn, cid, [v.term for v in turn["variations"]])
        turn["term_first"] = bool(productive_term and productive_term["times_searched"] > 0
                                  and (productive_term["last_useful_new"] or 0) > 0)
        if turn["unproductive"]:
            print(f"  {cid}: last {len(yields)} keyword pulls produced 0 new candidates -> UNPRODUCTIVE: at most "
                  f"{turn['calls_left']} probe call(s) this run on an untried slice/query; the rest of the "
                  f"capped calls stay with the location walk")
    pool_exhausted = False
    keyword_calls_made = 0
    # 2026-10-29: domains returned by earlier searches in THIS pass - added to
    # every later search's exclusion list (config/keyword_discovery.yaml
    # domain_exclusion), on top of every domain already in the database.
    pass_domains: set[str] = set()
    for _round in range(_MAX_SLICE_HOPS_PER_RUN):
        if pool_exhausted or all(t["done"] for t in turns):
            break
        for turn in turns:
            if pool_exhausted:
                break
            if kd_config.max_calls_per_pass is not None and keyword_calls_made >= kd_config.max_calls_per_pass:
                print(f"  keyword pass reached its per-pass cap ({kd_config.max_calls_per_pass} call(s), "
                      f"config/keyword_discovery.yaml) - the remaining capped calls are left for the location walk")
                pool_exhausted = True
                break
            if turn["done"]:
                continue
            if turn["calls_left"] is not None and turn["calls_left"] <= 0:
                turn["done"] = True
                continue
            campaign, kw, titles = turn["campaign"], turn["kw"], turn["titles"]

            quota = evaluate_provider_quota(conn, provider_name, cost_policy, min_remaining=min_pool_remaining)
            if not quota.allowed:
                print(f"  {campaign.campaign_id}: Apify free-budget pool exhausted/unknown "
                      f"({quota.reason}) - stopping the keyword pass (partial, safe)")
                pool_exhausted = True
                break

            next_slice = repository.next_keyword_slice(
                conn, campaign.campaign_id, slices, signature=_keyword_signature(campaign, titles, role_excludes),
                skip=turn["tried"], order="least_recently_pulled",
            )
            query_term = None
            if turn.pop("term_first", False):
                next_slice = None  # continue the productive query term first (see setup above)
                use_term = True
            else:
                use_term = turn["unproductive"]
            if turn["unproductive"] and next_slice is not None and not repository.keyword_states_never_pulled(
                conn, campaign.campaign_id, [next_slice[0]],
            ):
                next_slice = None  # nothing untried among the state slices - try a query variation instead
            if use_term and next_slice is None:
                term_row = repository.next_query_term(
                    conn, campaign.campaign_id, [v.term for v in turn["variations"]], skip=turn["tried_terms"],
                )
                if term_row is None:
                    print(f"  {campaign.campaign_id}: keyword pool UNPRODUCTIVE and no untried state slice or query "
                          f"variation left - no keyword call this run (calls left for the location walk)")
                    turn["done"] = True
                    continue
                query_term = term_row["term"]
                turn["tried_terms"].add(query_term)
                slice_name, reset_progress = _WHOLE_USA_SLICE, False
            elif next_slice is None:
                print(f"  {campaign.campaign_id}: every configured slice already tried this run - stopping")
                turn["done"] = True
                continue
            else:
                slice_name, reset_progress = next_slice
                turn["tried"].add(slice_name)
            excluded_domains = None
            if kd_config.exclude_known_domains:
                # Never truncated and never skipped: if the list cannot be built
                # or exceeds the configured guard, NO keyword call is made.
                try:
                    exclusion = build_exclusion_list(conn, pass_domains)
                except Exception as exc:  # noqa: BLE001 - reported; the pass then makes no paid call
                    print(f"  keyword pass STOPPED before any further call: known-domain exclusion list could not be "
                          f"built ({type(exc).__name__}) - no unfiltered search is made")
                    pool_exhausted = True
                    break
                if kd_config.max_excluded_domains is not None and len(exclusion.domains) > kd_config.max_excluded_domains:
                    print(f"  keyword pass STOPPED before any further call: {len(exclusion.domains)} known domains "
                          f"exceed domain_exclusion.max_excluded_domains={kd_config.max_excluded_domains} "
                          "(config/keyword_discovery.yaml) - the list is never truncated and no unfiltered search is made")
                    pool_exhausted = True
                    break
                excluded_domains = exclusion.domains
                print(f"  {campaign.campaign_id}: excluding {len(excluded_domains)} known company domain(s) - "
                      f"{exclusion.from_production} in the database, {exclusion.from_batch} from earlier searches "
                      f"this pass, {exclusion.dropped_invalid} unusable value(s) skipped")
            if turn["calls_left"] is not None:
                turn["calls_left"] -= 1
            keyword_calls_made += 1
            adapter = KeywordLeadsFinderSource(
                runner, actor_id=actor_id, field_map=_KEYWORD_LEADS_FINDER_FIELD_MAP,
                company_keyword_includes=[query_term] if query_term else kw.company_keyword_includes,
                company_name_includes=[] if query_term else kw.company_name_includes,
                canonical_industry=kw.stamp_industry, campaign_id=campaign.campaign_id,
                state=None if slice_name == _WHOLE_USA_SLICE else slice_name,
                title_includes=titles, reset_progress=reset_progress,
                max_items=max_items, max_total_charge_usd=max_charge,
                company_keyword_mode=kd_config.company_keyword_mode,  # None unless phrase_mode.enabled
                company_domain_excludes=excluded_domains,  # None unless domain_exclusion.enabled
                function_excludes=role_excludes,  # None unless role_filter.enabled
            )
            run = run_pipeline(
                conn, source_adapters=[adapter],
                campaigns=all_campaigns,  # FULL list - multi-campaign eligibility (CLAUDE.md §3)
                pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
                enrichment_provider_name="no_real_enrichment_provider_configured",
                enrichment_provider=_NotConfiguredEnrichmentProvider(),
                verification_provider_name=verification_provider_name,
                verification_provider=verification_provider,
                verification_status_mapping=verification_status_mapping,
                content_store=_EmptyContentStore(), sheet_writer=sheet_writer, dry_run=dry_run,
            )
            # 2026-10-17: a call that was never actually searched (budget
            # circuit breaker / quota refusal, or a provider failure) must
            # never be recorded or reported as an empty search. Leave the
            # slice untouched and stop the whole pass.
            if adapter.last_status is not None and adapter.last_status != ProviderStatus.AVAILABLE:
                rejected = (" - the Actor refused the request WITH the known-domain exclusion list; it is not "
                            "retried without it" if excluded_domains and adapter.last_status == ProviderStatus.INVALID_REQUEST
                            else "")
                print(f"  {campaign.campaign_id} ({kw.stamp_industry}) slice={slice_name}: NOT SEARCHED - "
                      f"{adapter.last_status.value} (budget/quota refusal or provider failure - see "
                      f"apify_paid_budget_calls / processing_errors){rejected}; slice left untouched, stopping the keyword pass")
                pool_exhausted = True
                break
            pass_domains |= adapter.returned_domains
            if excluded_domains and adapter.excluded_domain_hits:
                # The results of THIS call are still processed normally (dedup
                # drops the known ones) - but no further paid keyword call is made.
                print(f"  {campaign.campaign_id}: {adapter.excluded_domain_hits} result(s) at EXCLUDED domains - the "
                      "Actor did not honour companyDomainExcludes; stopping the keyword pass after this call "
                      "(no unfiltered or repeated paid search)")
                pool_exhausted = True
            counts = run.counts or {}
            exported = counts.get("exported", 0)
            if isinstance(exported, dict):
                exported = sum(exported.values())
            discovered = int(counts.get("discovered", 0) or 0)
            duplicates = int(counts.get("duplicates", 0) or 0)
            # `useful_new` = genuinely new, non-duplicate candidates this pull
            # produced (2026-10-07 slice-advancement rule, unchanged): zero
            # means this state had nothing to contribute today - hop on next
            # round, without persisting it as exhausted. Recorded (2026-10-19)
            # so the next run keeps a productive state first and moves a
            # duplicate-only one to the back.
            useful_new = max(discovered - duplicates, 0)
            qualified = repository.qualified_leads_for_run(conn, run.run_id)
            if not dry_run:
                # 2026-10-24: per-search yield history (new AND qualified
                # leads), read by the adaptive ordering and the daily report.
                repository.record_search_yield(
                    conn, search_kind="keyword_term" if query_term else "keyword_slice",
                    outcome="searched", run_id=run.run_id, campaign_id=campaign.campaign_id,
                    query_term=query_term, state=None if query_term or slice_name == _WHOLE_USA_SLICE else slice_name,
                    canonical_industry=kw.stamp_industry, discovered=discovered, duplicates=duplicates,
                    qualified_leads=qualified, exported=exported if isinstance(exported, int) else 0,
                )
            if not dry_run and query_term:
                repository.record_query_term_pull(
                    conn, campaign.campaign_id, query_term,
                    items_returned=adapter.items_returned, exhausted=adapter.slice_exhausted,
                    useful_new=useful_new, run_id=run.run_id, qualified=qualified, duplicates=duplicates,
                )
            elif not dry_run:
                repository.record_keyword_slice_pull(
                    conn, campaign.campaign_id, slice_name,
                    items_returned=adapter.items_returned, exhausted=adapter.slice_exhausted, run_id=run.run_id,
                    useful_new=useful_new,
                )
            if query_term:
                slice_name = f"query={query_term!r} (from {next(v.source_keyword for v in turn['variations'] if v.term == query_term)!r}, USA-wide)"
            no_useful_yield = useful_new == 0
            notes = ""
            if reset_progress:
                notes += "  [all slices had been exhausted -> wrapped, resetProgress=true]"
            if adapter.slice_exhausted:
                notes += "  [slice exhausted -> next state on this campaign's next turn]"
            elif no_useful_yield and not dry_run:
                notes += "  [no new candidates this slice -> next state on this campaign's next turn]"
            print(f"  {campaign.campaign_id} ({kw.stamp_industry}) slice={slice_name}: "
                  f"actor_returned={adapter.items_returned}  discovered={counts.get('discovered', 0)} "
                  f"duplicates={counts.get('duplicates', 0)} unmatched={counts.get('unmatched', 0)} qualified={qualified} "
                  f"verified+exported={exported}  run_id={run.run_id}{notes}")

            if dry_run or not (adapter.slice_exhausted or no_useful_yield):
                turn["done"] = True


def _industry_pass_targets(conn, campaigns, pipeline_config, apify_mapping, explicit_campaigns=None):
    """[(canonical_industry, actor_industry_values, priority)] for the
    campaigns WITHOUT a keyword list that still have a sourcing deficit,
    restricted to industries with a CONFIRMED Actor taxonomy value
    (config/apify_industry_mapping.yaml - never a guessed value). Priority =
    the summed unmet share (deficit / mailboxes) of the campaigns sharing
    that industry, largest first."""
    deficits = target_tracking.compute_sourcing_deficits(conn, campaigns, pipeline_config)
    broad = [
        c for c in campaigns
        if c.active and not c.leadsfinder_keywords and deficits.get(c.campaign_id, 0) > 0
        and (explicit_campaigns is None or c.campaign_id in explicit_campaigns)
    ]
    priority: dict[str, float] = {}
    for c in broad:
        share = deficits[c.campaign_id] / max(len(c.mailboxes), 1)
        for industry in c.icp_rules.industry_in or []:
            if apify_mapping.get(industry):
                priority[industry] = priority.get(industry, 0.0) + share
    return [(ind, list(apify_mapping[ind]), pr) for ind, pr in sorted(priority.items(), key=lambda kv: (-kv[1], kv[0]))]


def _run_industry_leads_finder_pass(
    conn, all_campaigns, pipeline_config, cost_policy, data_policy,
    verification_provider_name, verification_provider, verification_status_mapping,
    sheet_writer, *, dry_run, slice_states, max_calls, explicit_campaigns=None,
    runner=None, budget_workflow_run_id=None,
):
    """2026-10-25 nationwide discovery for camp-01..04: until now they had no
    state-level or nationwide path - only the 55-city walk, which costs two
    paid calls per company (company search, then contact search) and mostly
    found places with no website. One call here returns people with the
    broad campaigns' approved buyer titles at companies in ONE confirmed
    Actor industry in ONE US state; the next run continues with the next
    least-recently-searched state (states never searched first). Bounded by
    `max_calls` (config/nationwide_discovery.yaml) and every Apify
    account-3 budget cap. Gated by the existing apify_company_discovery
    cost-policy entry (same Actor, same account). Leads flow through the
    complete, unmodified run_pipeline() with ALL campaigns, so routing,
    multi-campaign retention and every gate are unchanged."""
    import hashlib
    import json
    import math

    import yaml

    from leadgen.campaigns.loader import load_apify_industry_mapping
    from leadgen.common.cost_policy import evaluate_provider
    from leadgen.common.quota_policy import evaluate_provider_quota
    from leadgen.sourcing.nationwide import IndustryLeadsFinderSource, industry_slice_key

    print()
    print("=== Industry leads-finder pass (state-level, campaigns without a keyword list) ===")
    gate_name = "apify_company_discovery"
    decision = evaluate_provider(gate_name, cost_policy)
    if not decision.allowed:
        print(f"  BLOCKED by cost policy ({decision.reason}) - skipped")
        return
    mapping = load_apify_industry_mapping(REPO_ROOT / "config" / "apify_industry_mapping.yaml").mapping
    targets = _industry_pass_targets(conn, all_campaigns, pipeline_config, mapping, explicit_campaigns)
    if not targets:
        print("  skipped: no deficient campaign without a keyword list has an industry with a confirmed Actor value")
        return
    print(f"  industries (priority order): {[(t[0], round(t[2], 2)) for t in targets]}")

    if runner is None:
        from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
        from leadgen.sourcing.apify_client import THIRD_QUOTA_ACCOUNT, ApifyClient
        from leadgen.sourcing.apify_client import RequestsHttpTransport as ApifyHttpTransport
        from leadgen.sourcing.apify_client import refresh_apify_budget_pool, select_apify_account
        from leadgen.sourcing.apify_company_discovery import RealApifyRunner

        selection = select_apify_account(conn, cost_policy)
        cost_policy = selection.cost_policy
        if not selection.api_token:
            print("  skipped: no Apify token configured")
            return
        client = ApifyClient(selection.api_token, ApifyHttpTransport())
        runner = RealApifyRunner(client)
        if selection.quota_account == THIRD_QUOTA_ACCOUNT:
            budget_config = selection.cost_policy.apify_paid_budgets.get("token_3")
            if budget_config is not None:
                runner = BudgetGuardedApifyRunner(
                    runner, conn, budget_config, selection.cost_policy, run_id=budget_workflow_run_id,
                    workflow_name="run_location_sourcing_cycle", campaign_id=None, task="industry_leads_finder",
                )
        refresh_apify_budget_pool(conn, client, quota_account=selection.quota_account)  # free, read-only

    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actor_cfg = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]
    max_items = max(int(pipeline_config.leadsfinder_keyword_max_items_per_campaign), 1)
    max_charge = float(actor_cfg.get("max_total_charge_usd", 1.0))
    min_pool_remaining = max(1, math.ceil(max_items * 0.15))
    broad = [c for c in all_campaigns if c.active and not c.leadsfinder_keywords]
    titles = list(dict.fromkeys(t for c in broad for t in _campaign_buyer_titles(c)))

    tried: dict[str, set] = {t[0]: set() for t in targets}
    calls = 0
    for _round in range(_MAX_SLICE_HOPS_PER_RUN):
        progressed = False
        for industry, actor_industries, _priority in targets:
            if calls >= max_calls:
                print(f"  industry pass reached its per-pass cap ({max_calls} call(s)) - remaining calls left for the walk")
                return
            quota = evaluate_provider_quota(conn, gate_name, cost_policy, min_remaining=min_pool_remaining)
            if not quota.allowed:
                print(f"  Apify budget pool exhausted/unknown ({quota.reason}) - stopping the industry pass (partial, safe)")
                return
            key = industry_slice_key(industry)
            signature = hashlib.sha256(json.dumps([actor_industries, titles]).encode()).hexdigest()[:16]
            next_slice = repository.next_keyword_slice(
                conn, key, slice_states, signature=signature, skip=tried[industry], order="least_recently_pulled",
            )
            if next_slice is None:
                continue
            state, reset_progress = next_slice
            tried[industry].add(state)
            calls += 1
            adapter = IndustryLeadsFinderSource(
                runner, actor_industries=actor_industries, actor_id=actor_cfg["actor_id"],
                field_map=_KEYWORD_LEADS_FINDER_FIELD_MAP, canonical_industry=industry, campaign_id=key,
                state=state, title_includes=titles, reset_progress=reset_progress,
                max_items=max_items, max_total_charge_usd=max_charge,
            )
            run = run_pipeline(
                conn, source_adapters=[adapter], campaigns=all_campaigns,
                pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
                enrichment_provider_name="no_real_enrichment_provider_configured",
                enrichment_provider=_NotConfiguredEnrichmentProvider(),
                verification_provider_name=verification_provider_name,
                verification_provider=verification_provider,
                verification_status_mapping=verification_status_mapping,
                content_store=_EmptyContentStore(), sheet_writer=sheet_writer, dry_run=dry_run,
            )
            if adapter.last_status is not None and adapter.last_status != ProviderStatus.AVAILABLE:
                print(f"  {industry} / {state}: NOT SEARCHED - {adapter.last_status.value}; slice left untouched, "
                      f"stopping the industry pass")
                return
            counts = run.counts or {}
            discovered = int(counts.get("discovered", 0) or 0)
            duplicates = int(counts.get("duplicates", 0) or 0)
            exported = counts.get("exported", 0)
            exported = sum(exported.values()) if isinstance(exported, dict) else int(exported or 0)
            qualified = repository.qualified_leads_for_run(conn, run.run_id)
            if not dry_run:
                repository.record_keyword_slice_pull(
                    conn, key, state, items_returned=adapter.items_returned, exhausted=adapter.slice_exhausted,
                    run_id=run.run_id, useful_new=max(discovered - duplicates, 0),
                )
                repository.record_search_yield(
                    conn, search_kind="industry_state", outcome="searched", run_id=run.run_id, campaign_id=key,
                    canonical_industry=industry, state=state, discovered=discovered, duplicates=duplicates,
                    qualified_leads=qualified, exported=exported,
                )
            progressed = True
            print(f"  {industry} / {state}: actor_returned={adapter.items_returned} discovered={discovered} "
                  f"duplicates={duplicates} qualified={qualified} exported={exported}  run_id={run.run_id}"
                  f"{'  [state exhausted]' if adapter.slice_exhausted else ''}")
        if not progressed:
            print("  every industry's state slices already tried this run - stopping")
            return


def keyword_pass_decision(args) -> str:
    """"run" (default), "skip" (--skip-keyword-pass: location walk only) or
    "invalid" (combined with --keyword-pass-only, which would do nothing)."""
    skip = bool(getattr(args, "skip_keyword_pass", False))
    only = bool(getattr(args, "keyword_pass_only", False))
    if skip and only:
        return "invalid"
    return "skip" if skip else "run"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument("--dry-run", action="store_true", help="run sourcing for real but skip the final Google Sheets write")
    run_mode.add_argument("--live", action="store_true", help="force a real run (writes to Google Sheets) regardless of the config default")
    parser.add_argument(
        "--mode", choices=["deficit", "broad"], default="deficit",
        help="'deficit' (DEFAULT, what the scheduled 08:00 task now runs): campaign-demand-driven "
             "replenishment across every active campaign's real, reserve-aware sourcing_deficit "
             "(leadgen.pipeline.run_campaign_deficit_driven_sourcing_cycle()). 'broad': the original "
             "single-active-location comprehensive cycle (leadgen.pipeline."
             "run_bounded_location_sourcing_cycle()), unchanged - requires --confirm-location and "
             "--max-industries instead of the deficit-mode flags below.",
    )
    # --- deficit mode flags (2026-09-08) ---
    parser.add_argument(
        "--max-units-total", type=int, default=None, metavar="N",
        help="deficit mode, REQUIRED before any real sourcing occurs: the maximum number of "
             "(location, industry) units this ONE execution may process in total, across every "
             "location it visits. No unbounded default.",
    )
    parser.add_argument(
        "--max-locations", type=int, default=None, metavar="N",
        help="deficit mode, REQUIRED before any real sourcing occurs: the maximum number of distinct "
             "configured locations this ONE execution may visit. No unbounded default - bounded work "
             "per invocation, resumable across future scheduled runs.",
    )
    parser.add_argument(
        "--campaigns", default=None, metavar="camp-05,camp-06",
        help="deficit mode only: restrict replenishment to this explicit, comma-separated campaign_id "
             "list. Default (omitted): every ACTIVE campaign with a real, current sourcing_deficit "
             "(reserve-aware) is targeted automatically - 'and other camps' are never silently "
             "excluded just because they were not named here.",
    )
    parser.add_argument(
        "--keyword-states", default=None, metavar='"Indiana,Maryland"',
        help="deficit mode only: restrict the keyword leads-finder pass to these full state names (each "
             "must be in config/location_coverage.yaml), tried in the order given. Default: every "
             "configured state, in config order.",
    )
    parser.add_argument(
        "--keyword-pass-only", action="store_true",
        help="deficit mode only: run ONLY the keyword leads-finder pass, then stop - no location walk "
             "(so no further sourcing calls of any kind this run).",
    )
    parser.add_argument(
        "--skip-keyword-pass", action="store_true",
        help="deficit mode only: skip the keyword leads-finder pass and run ONLY the location walk "
             "(2026-10-23: lets a manual run spend its capped calls on the walk when the keyword "
             "pools are returning only duplicates). The scheduled task never passes this.",
    )
    # --- broad mode flags (unchanged since 2026-09-21) ---
    parser.add_argument(
        "--max-industries", type=int, default=None, metavar="N",
        help="broad mode, REQUIRED before any real sourcing occurs (dry-run or live): the maximum "
             "number of canonical-industry units this ONE execution may process. No unbounded "
             "default - an unbounded first live run is refused (2026-09-21 controlled-live safeguard).",
    )
    parser.add_argument(
        "--confirm-location", default=None, metavar="STATE/CITY",
        help='broad mode, REQUIRED before any real sourcing occurs: the exact location this run is '
             'scoped to, e.g. "CA/Los Angeles" - must match what select_next_sourcing_location() '
             "actually picks next, or the run refuses to proceed.",
    )
    parser.add_argument(
        "--max-companies-per-industry", type=int, default=None, metavar="N",
        help="optional further cap on companies discovered per industry unit this run - never "
             "increases any provider's own configured limit, only decreases it.",
    )
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== Location sourcing cycle starting: {now_iso()} ===")

    config_dir = REPO_ROOT / "config"
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
        cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
        data_policy = load_data_policy(config_dir / "data_policy.yaml")
        location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
        industry_mapping = load_hunter_industry_mapping(config_dir / "hunter_industry_mapping.yaml")
        osm_industry_mapping = load_osm_industry_mapping(config_dir / "osm_industry_mapping.yaml")
        la_industry_mapping = load_la_naics_industry_mapping(config_dir / "la_naics_industry_mapping.yaml")
        overture_industry_mapping = load_overture_industry_mapping(config_dir / "overture_industry_mapping.yaml")
        overture_geography_bbox = load_overture_geography_bbox(config_dir / "overture_geography_bbox.yaml")
        company_discovery_source_priority = load_company_discovery_source_priority(config_dir / "company_discovery_sources.yaml")
    except Exception as exc:
        print(f"FATAL: could not load configuration: {exc}")
        print("Nothing was processed.")
        return 2

    required_env_vars = ["GOOGLE_SHEETS_CREDENTIALS_FILE"]

    print("=== Startup validation (CLAUDE.md §20) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, required_env_vars, cost_policy=cost_policy)
        print("valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s) — refusing to run:")
        for error in exc.errors:
            print(f"  - {error}")
        print("Nothing was processed.")
        return 2

    print(f"Location config: country={location_config.country!r} "
          f"starting_state={location_config.starting_state!r} "
          f"states={[s.state for s in location_config.states]}")

    try:
        hunter_plan = plan_industry_scoped_sourcing(campaigns, industry_mapping.mapping)
        osm_plan = plan_industry_scoped_sourcing(campaigns, osm_industry_mapping.mapping)
        la_plan = plan_industry_scoped_sourcing(campaigns, la_industry_mapping.mapping)
        overture_plan = plan_industry_scoped_sourcing(campaigns, overture_industry_mapping.mapping)
        plan = combine_industry_sourcing_plans(hunter_plan, overture_plan, osm_plan, la_plan)
    except IndustryMappingError as exc:
        print(f"FATAL: config/hunter_industry_mapping.yaml, config/osm_industry_mapping.yaml, "
              f"config/la_naics_industry_mapping.yaml, or config/overture_industry_mapping.yaml is invalid: {exc}")
        print("Nothing was processed.")
        return 2

    total = len(plan.mapped) + len(plan.unmapped)
    hunter_mapped_names = {canonical for canonical, _ in hunter_plan.mapped}
    overture_mapped_names = {canonical for canonical, _ in overture_plan.mapped}
    osm_mapped_names = {canonical for canonical, _ in osm_plan.mapped}
    print(f"Industry scopes: {len(plan.mapped)}/{total} canonical campaign industries have a confirmed "
          f"source (Hunter and/or the Overture/OSM/LA-open-data fallbacks) -> {len(plan.mapped)} "
          f"company-discovery operation(s) per location, at most one real call each per source "
          f"(2026-09-11 provider-independent sourcing)")
    for canonical, values in plan.mapped:
        if canonical in hunter_mapped_names:
            via = "Hunter"
        elif canonical in overture_mapped_names:
            via = "Overture fallback only (Hunter has no mapping)"
        elif canonical in osm_mapped_names:
            via = "OSM fallback only (Hunter/Overture have no mapping)"
        else:
            via = "LA open-data fallback only (Hunter/Overture/OSM have no mapping)"
        print(f"  will source: {canonical} -> {values} (via {via})")
    for canonical in plan.unmapped:
        print(f"  relevant_but_currently_unsourceable (valid ICP industry, no confirmed Hunter mapping or "
              f"other confirmed permitted source, never sourced location-only): {canonical}")
    if not plan.mapped:
        print("  NOTE: nothing is mapped, so a real cycle would source nothing and leave the")
        print("        location in_progress — it would NOT fall back to location-only discovery.")

    lock = RunLock(_LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: another location sourcing cycle run is already in progress ({exc}) — skipping this trigger cleanly.")
        print("Nothing was processed. The next scheduled trigger will try again.")
        return 0

    # 2026-09-10 "prevent power/sleep from silently destroying production
    # runs" fix (leadgen.common.keep_awake) - real 2026-09-09 incident:
    # this exact task was killed mid-run when Windows put the machine to
    # sleep on battery ~2 minutes in. Request-only, fails safe, never
    # blocks a real run.
    keep_awake.prevent_system_sleep()
    try:
        return _main_locked(
            args, campaigns, pipeline_config, cost_policy, data_policy, location_config,
            industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
            overture_geography_bbox, company_discovery_source_priority,
        )
    finally:
        keep_awake.allow_system_sleep()
        lock.release()


def _main_locked(
    args, campaigns, pipeline_config, cost_policy, data_policy, location_config,
    industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
    overture_geography_bbox, company_discovery_source_priority,
) -> int:
    db_path = REPO_ROOT / "data" / "leadgen.db"
    try:
        conn = connect(db_path)
        init_db(conn)
        repository.sync_campaigns(conn, campaigns)
    except Exception as exc:
        print(f"FATAL: could not open/prepare the database at {db_path}: {exc}")
        print("Nothing was processed.")
        return 2

    # 2026-09-21 "interrupted production run" recovery (see
    # leadgen/observability/run_log.py's finalize_interrupted_runs() module
    # comment) - safe here specifically because the run lock is already
    # held; any `runs` row still status="running" at this point belongs to
    # a PAST process. This is exactly what real production run
    # 2e4552cdcc1d41f895e97a711eea55de (the crashed first bounded LA run)
    # needs finalized.
    interrupted = finalize_interrupted_runs(conn)
    if interrupted:
        print(f"Finalized {len(interrupted)} previously-interrupted run(s) as status='interrupted': {interrupted}")

    if args.mode == "deficit":
        return _run_deficit_mode(
            args, conn, campaigns, pipeline_config, cost_policy, data_policy, location_config,
            industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
            overture_geography_bbox, company_discovery_source_priority,
        )
    return _run_broad_mode(
        args, conn, campaigns, pipeline_config, cost_policy, data_policy, location_config,
        industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
        overture_geography_bbox, company_discovery_source_priority,
    )


def _run_broad_mode(
    args, conn, campaigns, pipeline_config, cost_policy, data_policy, location_config,
    industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
    overture_geography_bbox, company_discovery_source_priority,
) -> int:
    """--mode broad (the original, unchanged since 2026-09-21): a single
    active location, comprehensive (all confirmed-mapped industries)
    coverage-building cycle. See this module's own docstring."""
    # 2026-10-17: one correlation id for this whole script invocation,
    # scoped to leadgen/common/apify_paid_budget.py's per-workflow caps
    # (the third, paid Apify account only) - see _build_bounceverify_
    # provider()'s identical comment.
    budget_workflow_run_id = new_id()
    factory = _build_location_source_adapter_factory(
        cost_policy, campaigns, industry_mapping, osm_industry_mapping, la_industry_mapping,
        overture_industry_mapping, overture_geography_bbox, company_discovery_source_priority, conn,
        pipeline_config, budget_workflow_run_id,
    )
    if factory is None:
        print()
        print("Location sourcing is PREPARED but NOT ACTIVATED for this run — no HUNTER_API_KEY")
        print("configured. No database write and no Hunter call occurred.")
        conn.close()
        return 0

    dry_run = True if args.dry_run else (False if args.live else pipeline_config.dry_run_default)
    print(f"Mode: broad / {'DRY RUN — sourcing runs for real, Sheets write and completion checkpoints skipped' if dry_run else 'LIVE'}")

    # --- controlled-live safeguard (2026-09-21) - required BEFORE any real
    # sourcing, in either mode: an explicit, bounded scope. Peeking at
    # select_next_sourcing_location() here is safe/idempotent to call again
    # inside run_bounded_location_sourcing_cycle() below - an already-
    # 'in_progress' location is simply re-selected, never re-queued.
    if args.max_industries is None:
        print()
        print("FATAL: --max-industries is required before any real sourcing may run (dry-run or live).")
        print("There is no unbounded default - pass an explicit, small bound, e.g. --max-industries 1")
        print("Nothing was processed.")
        conn.close()
        return 2
    if args.max_industries < 1:
        print(f"FATAL: --max-industries must be >= 1, got {args.max_industries}")
        print("Nothing was processed.")
        conn.close()
        return 2
    if not args.confirm_location:
        print()
        print('FATAL: --confirm-location "STATE/CITY" is required before any real sourcing may run.')
        print("Nothing was processed.")
        conn.close()
        return 2

    peeked_location = select_next_sourcing_location(conn, location_config)
    if peeked_location is None:
        print()
        print("Nothing to source: every configured state/location is already completed or blocked.")
        conn.close()
        return 0
    actual_location_label = f"{peeked_location.state}/{peeked_location.city_or_area}"
    if actual_location_label != args.confirm_location:
        print()
        print(f"FATAL: --confirm-location {args.confirm_location!r} does not match the location this run "
              f"would actually source next ({actual_location_label!r}). Refusing to proceed - re-confirm "
              "the real target before retrying.")
        print("Nothing was processed.")
        conn.close()
        return 2
    print(f"Confirmed scope: location={actual_location_label!r} max_industries={args.max_industries} "
          f"max_companies_per_industry={args.max_companies_per_industry!r}")

    # 2026-10-12 same real production bug fix as _run_deficit_mode() below -
    # see that function's own comment for the full explanation. Must be
    # resolved here too since run_bounded_location_sourcing_cycle() below
    # also threads `cost_policy` straight into run_pipeline()'s contact
    # discovery stage.
    from leadgen.sourcing.apify_client import select_apify_account
    cost_policy = select_apify_account(conn, cost_policy).cost_policy

    credentials_path = leadgen_config.google_sheets_credentials_file()
    sheet_writer = GoogleSheetsWriter(credentials_path)
    verification_provider_name, verification_provider, verification_status_mapping = _build_verification_provider(
        conn, cost_policy, pipeline_config.verification_mode, budget_workflow_run_id,
    )

    # 2026-09-22 "campaign fulfillment must be deficit-driven" fix: print
    # every active campaign's real, current daily deficit BEFORE this run -
    # this is what the deficit-aware industry ordering inside
    # run_bounded_location_sourcing_cycle() actually uses to decide which
    # pending unit(s) to spend this run's max_industries budget on.
    print()
    print("=== Campaign daily deficits before this cycle ===")
    deficits_before = target_tracking.compute_all_campaign_target_statuses(conn, campaigns, pipeline_config)
    for campaign_id in sorted(deficits_before):
        status = deficits_before[campaign_id]
        print(f"  {campaign_id}: target={status.target.daily_target} exported_today={status.daily_exported} "
              f"remaining={status.daily_remaining}")

    capped_factory = factory
    if args.max_companies_per_industry is not None:
        def capped_factory(location, _inner_factory=factory, _cap=args.max_companies_per_industry):
            plan = _inner_factory(location)
            return dataclasses.replace(
                plan, adapters=[_cap_adapter_companies(a, _cap) for a in plan.adapters],
            )

    result = run_bounded_location_sourcing_cycle(
        conn, location_config, capped_factory,
        campaigns=campaigns, pipeline_config=pipeline_config, cost_policy=cost_policy,
        data_policy=data_policy,
        enrichment_provider_name="no_real_enrichment_provider_configured",
        enrichment_provider=_NotConfiguredEnrichmentProvider(),
        verification_provider_name=verification_provider_name,
        verification_provider=verification_provider,
        verification_status_mapping=verification_status_mapping,
        content_store=_EmptyContentStore(),
        sheet_writer=sheet_writer,
        max_units_per_run=args.max_industries,
        dry_run=dry_run,
    )

    print()
    print("=== Location sourcing cycle summary ===")
    print(f"status:   {result.status}")
    if result.location is not None:
        print(f"location: {result.location.country} / {result.location.state} / {result.location.city_or_area}")
    print(f"units processed this run: {result.units_processed_this_run}")
    print(f"units pending remaining:  {result.units_pending_remaining}")
    print(f"sourced industry scopes (all confirmed-mapped for this location): {result.sourced_scopes}")
    print(f"relevant_but_currently_unsourceable industry scopes (no confirmed mapping/source): {result.skipped_scopes}")
    for run_id in result.run_ids:
        print(f"run_id: {run_id}")

    print()
    print("=== Campaign daily deficits after this cycle (demonstrates every campaign was evaluated) ===")
    deficits_after = target_tracking.compute_all_campaign_target_statuses(conn, campaigns, pipeline_config)
    for campaign_id in sorted(deficits_after):
        status = deficits_after[campaign_id]
        note = "target met" if status.daily_remaining <= 0 else f"shortfall={status.daily_remaining}"
        print(f"  {campaign_id}: target={status.target.daily_target} exported_today={status.daily_exported} ({note})")
        if status.daily_remaining > 0 and status.shortfall_reasons:
            print(f"    reasons: {status.shortfall_reasons}")

    conn.close()
    return 0


def _run_deficit_mode(
    args, conn, campaigns, pipeline_config, cost_policy, data_policy, location_config,
    industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
    overture_geography_bbox, company_discovery_source_priority,
) -> int:
    """--mode deficit (2026-09-08 "continuous campaign-coverage/
    replenishment" task — the NEW default, and what the scheduled 08:00
    task now runs): leadgen.pipeline.run_campaign_deficit_driven_sourcing_
    cycle(), targeting every campaign target_tracking.compute_sourcing_
    deficits() reports a real, current deficit for (reserve-aware; see
    that function's own docstring) — or an explicit --campaigns subset.

    The source_adapter_factory passed to the cycle is scoped to ONLY the
    resolved target campaigns (same pattern the manual controlled-
    validation script this task's report references already used) - this
    controls WHICH industries get sourced at each location; run_campaign_
    deficit_driven_sourcing_cycle() itself is always given the FULL,
    real, active campaign list separately for routing, so a company that
    also legitimately matches an untargeted campaign still gets that real
    assignment (CLAUDE.md §3)."""
    dry_run = True if args.dry_run else (False if args.live else pipeline_config.dry_run_default)
    print(f"Mode: deficit / {'DRY RUN — sourcing runs for real, Sheets write and completion checkpoints skipped' if dry_run else 'LIVE'}")

    if args.max_units_total is None:
        print()
        print("FATAL: --max-units-total is required before any real sourcing may run (dry-run or live).")
        print("There is no unbounded default - pass an explicit, small bound, e.g. --max-units-total 6")
        print("Nothing was processed.")
        conn.close()
        return 2
    if args.max_units_total < 1:
        print(f"FATAL: --max-units-total must be >= 1, got {args.max_units_total}")
        print("Nothing was processed.")
        conn.close()
        return 2
    if args.max_locations is None:
        print()
        print("FATAL: --max-locations is required before any real sourcing may run (dry-run or live).")
        print("There is no unbounded default - pass an explicit, small bound, e.g. --max-locations 3")
        print("Nothing was processed.")
        conn.close()
        return 2
    if args.max_locations < 1:
        print(f"FATAL: --max-locations must be >= 1, got {args.max_locations}")
        print("Nothing was processed.")
        conn.close()
        return 2

    print()
    print("=== Every active campaign's replenishment status BEFORE this cycle "
          "(target + reserve, reserve-aware - CLAUDE.md item 4/11) ===")
    replenishment_before = target_tracking.compute_all_campaign_replenishment_statuses(conn, campaigns, pipeline_config)
    for campaign_id in sorted(replenishment_before):
        s = replenishment_before[campaign_id]
        print(f"  {campaign_id}: daily_target={s.target_status.target.daily_target} "
              f"exported_today={s.target_status.daily_exported} daily_remaining={s.target_status.daily_remaining} "
              f"usable_inventory={s.usable_inventory} reserve_target={s.reserve_target} "
              f"sourcing_deficit={s.sourcing_deficit}")

    explicit_campaigns = None
    if args.campaigns:
        explicit_campaigns = [c.strip() for c in args.campaigns.split(",") if c.strip()]
        unknown = [cid for cid in explicit_campaigns if cid not in {c.campaign_id for c in campaigns}]
        if unknown:
            print()
            print(f"FATAL: --campaigns names unknown campaign_id(s) not in config/campaigns.yaml: {unknown}")
            print("Nothing was processed.")
            conn.close()
            return 2

    # 2026-10-12 real production bug fix: _build_location_source_adapter_
    # factory() and _run_keyword_leads_finder_pass() each independently
    # call select_apify_account() and reassign cost_policy WITHIN THEIR OWN
    # local scope - that swap never propagated back to THIS function's own
    # `cost_policy` variable, which is what actually gets threaded into
    # run_campaign_deficit_driven_sourcing_cycle() -> run_pipeline() ->
    # leadgen/sourcing/contact_discovery.py's evaluate_provider_quota()
    # call for "apify_contact_discovery". Real symptom confirmed in
    # processing_errors 2026-10-12: contact discovery kept reporting
    # quota_insufficient against the PRIMARY account's stale, exhausted
    # 474/500 figure even after company discovery/the keyword pass had
    # already correctly switched to the fallback account - companies were
    # being discovered via the fallback account while their contacts could
    # never be found via Apify at all, falling through to the disabled
    # website_team_page_scraper. Resolving the swap ONCE here, before any
    # downstream call, fixes every consumer of `cost_policy` in this
    # function at once (the inner calls inside the two functions above
    # become redundant-but-harmless re-confirmations of the same decision).
    from leadgen.sourcing.apify_client import select_apify_account
    cost_policy = select_apify_account(conn, cost_policy).cost_policy

    # 2026-10-17: one correlation id for this whole script invocation,
    # scoped to leadgen/common/apify_paid_budget.py's per-workflow caps
    # (the third, paid Apify account only) - shared across the keyword
    # pass AND the location walk below, exactly like `cost_policy`'s own
    # resolved-once-here convention just above.
    budget_workflow_run_id = new_id()

    credentials_path = leadgen_config.google_sheets_credentials_file()
    sheet_writer = GoogleSheetsWriter(credentials_path)
    verification_provider_name, verification_provider, verification_status_mapping = _build_verification_provider(
        conn, cost_policy, pipeline_config.verification_mode, budget_workflow_run_id,
    )

    # KEYWORD leads-finder pass (2026-09-11) — runs on EVERY scheduled
    # cycle for EVERY specialist campaign that declares leadsfinder_keywords
    # (05/06/07/08), regardless of whether that campaign currently shows a
    # deficit: the client's requirement is a steady DAILY inflow of fresh
    # keyword-sourced leads to ALL campaigns — building each one's
    # inventory/reserve, not only reacting once a campaign runs short. It
    # still self-limits on the tracked Apify free-budget pool and pages
    # forward via each campaign's persisted offset. (When --campaigns is
    # given it is honoured; the scheduled task passes no --campaigns, so
    # all four specialists run.)
    keyword_campaigns = [
        c for c in campaigns
        if c.active and c.leadsfinder_keywords
        and (explicit_campaigns is None or c.campaign_id in explicit_campaigns)
    ]
    # 2026-10-25 NATIONWIDE scope: the keyword (and industry) passes slice
    # over every US state + DC (config/nationwide_discovery.yaml), not just
    # the 24 states the CITY walk's config/location_coverage.yaml lists.
    # Missing/empty file -> the previous configured-states behaviour.
    from leadgen.sourcing.nationwide import load_nationwide_config

    nationwide = load_nationwide_config(REPO_ROOT / "config" / "nationwide_discovery.yaml")
    configured_states = nationwide.states or [state_full_name(s.state) for s in location_config.states]
    print(f"Nationwide scope: {len(configured_states)} state slice(s) for the keyword/industry passes")
    keyword_states = configured_states
    if getattr(args, "keyword_states", None):
        keyword_states = [s.strip() for s in args.keyword_states.split(",") if s.strip()]
        unknown_states = [s for s in keyword_states if s not in configured_states]
        if unknown_states or not keyword_states:
            print()
            print(f"FATAL: --keyword-states names state(s) not in config/location_coverage.yaml: {unknown_states}")
            print("Nothing was processed.")
            conn.close()
            return 2
        print(f"Keyword pass restricted to states (in order): {keyword_states}")

    keyword_decision = keyword_pass_decision(args)
    if keyword_decision == "invalid":
        print()
        print("FATAL: --skip-keyword-pass and --keyword-pass-only together would do nothing. Nothing was processed.")
        conn.close()
        return 2
    if keyword_decision == "skip":
        print()
        print("=== Keyword leads-finder pass: SKIPPED (--skip-keyword-pass) ===")
    else:
        _run_keyword_leads_finder_pass(
            conn, keyword_campaigns, campaigns, pipeline_config, cost_policy, data_policy,
            verification_provider_name, verification_provider, verification_status_mapping,
            sheet_writer, dry_run=dry_run,
            slice_states=keyword_states,
            budget_workflow_run_id=budget_workflow_run_id,
        )

    if getattr(args, "keyword_pass_only", False):
        print()
        print("--keyword-pass-only: stopping after the keyword pass - no location walk this run.")
        conn.close()
        return 0

    # 2026-10-25: state-level INDUSTRY pass for the campaigns that have no
    # keyword list (camp-01..04) - see _run_industry_leads_finder_pass().
    if nationwide.industry_pass_enabled and nationwide.industry_pass_max_calls_per_pass > 0:
        _run_industry_leads_finder_pass(
            conn, campaigns, pipeline_config, cost_policy, data_policy,
            verification_provider_name, verification_provider, verification_status_mapping,
            sheet_writer, dry_run=dry_run, slice_states=keyword_states,
            max_calls=nationwide.industry_pass_max_calls_per_pass,
            explicit_campaigns=explicit_campaigns, budget_workflow_run_id=budget_workflow_run_id,
        )

    # The location walk that follows is still deficit-driven. Re-compute
    # AFTER the keyword pass so its exports are reflected.
    replenishment_now = target_tracking.compute_all_campaign_replenishment_statuses(conn, campaigns, pipeline_config)
    if explicit_campaigns is not None:
        target_campaign_ids = explicit_campaigns
    else:
        target_campaign_ids = [cid for cid, s in replenishment_now.items() if s.sourcing_deficit > 0]

    if not target_campaign_ids:
        print()
        print("Location walk: nothing further to source — every active campaign has now met today's "
              "target and its configured reserve (the keyword leads-finder pass above still ran for "
              "every specialist campaign). No live campaign is being silently skipped.")
        conn.close()
        return 0

    print()
    print(f"Location-walk target campaigns this cycle: {target_campaign_ids}")

    target_campaigns = [c for c in campaigns if c.campaign_id in target_campaign_ids]
    factory = _build_location_source_adapter_factory(
        cost_policy, target_campaigns, industry_mapping, osm_industry_mapping, la_industry_mapping,
        overture_industry_mapping, overture_geography_bbox, company_discovery_source_priority, conn,
        pipeline_config, budget_workflow_run_id,
    )
    if factory is None:
        print()
        print("Location sourcing is PREPARED but NOT ACTIVATED for this run — no HUNTER_API_KEY")
        print("configured. (The keyword leads-finder pass above already ran independently.)")
        conn.close()
        return 0

    capped_factory = factory
    if args.max_companies_per_industry is not None:
        def capped_factory(location, _inner_factory=factory, _cap=args.max_companies_per_industry):
            plan = _inner_factory(location)
            return dataclasses.replace(
                plan, adapters=[_cap_adapter_companies(a, _cap) for a in plan.adapters],
            )

    print()
    print(f"Bounds: max_units_total={args.max_units_total} max_locations={args.max_locations} "
          f"max_companies_per_industry={args.max_companies_per_industry!r}")

    result = run_campaign_deficit_driven_sourcing_cycle(
        conn, location_config, capped_factory,
        campaigns=campaigns,  # FULL real campaign list - multi-campaign eligibility (CLAUDE.md §3) stays intact
        target_campaign_ids=target_campaign_ids,
        pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
        enrichment_provider_name="no_real_enrichment_provider_configured",
        enrichment_provider=_NotConfiguredEnrichmentProvider(),
        verification_provider_name=verification_provider_name,
        verification_provider=verification_provider,
        verification_status_mapping=verification_status_mapping,
        content_store=_EmptyContentStore(),
        sheet_writer=sheet_writer,
        max_units_total=args.max_units_total, max_locations=args.max_locations,
        dry_run=dry_run,
    )

    print()
    print("=== Campaign-driven replenishment cycle summary ===")
    print(f"status: {result.status}")
    print(f"locations visited (in order): {result.locations_visited}")
    print(f"units processed this run: {len(result.units)}")
    for u in result.units:
        print(f"  {u.location_label} / {u.industry!r}: outcome={u.outcome} discovered={u.discovered} "
              f"exported={u.exported} (run_id={u.run_id})")
    for run_id in result.run_ids:
        print(f"run_id: {run_id}")

    print()
    print("=== Every active campaign's replenishment status AFTER this cycle ===")
    replenishment_after = target_tracking.compute_all_campaign_replenishment_statuses(conn, campaigns, pipeline_config)
    for campaign_id in sorted(replenishment_after):
        s = replenishment_after[campaign_id]
        note = "target+reserve met" if s.sourcing_deficit <= 0 else f"sourcing_deficit={s.sourcing_deficit}"
        print(f"  {campaign_id}: exported_today={s.target_status.daily_exported} "
              f"usable_inventory={s.usable_inventory} ({note})")
        if s.sourcing_deficit > 0 and s.target_status.shortfall_reasons:
            print(f"    reasons: {s.target_status.shortfall_reasons}")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
