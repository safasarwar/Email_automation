"""ONE-TIME CONTROLLED REAL TEST — "prove Hunter is not a single point of
failure" (final production-validation task, item 2).

Goal: with Hunter deliberately made UNAVAILABLE for BOTH company discovery
and contact discovery (no real Hunter Discover / Domain Search call is ever
attempted — no Hunter credits are spent), prove the REAL, unmodified,
already-wired fallback architecture (leadgen/sourcing/hunter_location_source
.py + leadgen/sourcing/company_discovery_fallback.py +
leadgen/sourcing/apify_company_discovery.py / apify_contact_discovery.py)
falls through to a REAL Apify (pipelinelabs) call and completes the full
downstream pipeline: normalization -> dedup -> title gate -> email
selection -> REAL verification -> routing -> export -> tracking.

HOW HUNTER IS MADE "UNAVAILABLE" (use the existing provider-abstraction/
test mechanism, not a real Hunter failure that burns Hunter credits):
`hunter_industry_values=None` is passed to build_fallback_aware_industry_
scoped_adapter(), which — per that function's own existing logic — never
constructs a HunterDiscoverProvider at all (hunter_provider stays None).
FallbackCompanyDiscoveryProvider's existing, already-tested convention
silently skips a None source without ever calling cost_policy/quota/
discover() for it. This script additionally strips HunterDomainSearchProvider
out of contact_discovery_providers after the adapter is built (dataclasses.
replace) for the same reason on the contact-discovery side — leaving Apify
as the ONLY real source for both roles. Zero Hunter Discover or Domain
Search calls occur. Hunter's real EMAIL VERIFICATION role (a separate,
still-active concern per this task's own §4) is untouched — the real
verification_fallback_chain (Hunter standalone -> Abstract -> local) still
runs normally.

NO RUNTIME COST-POLICY EDIT (2026-09-20 revision): config/cost_policy.yaml's
apify_company_discovery / apify_contact_discovery now ship cost_tier:
"free_budget" (CLAUDE.md §12B, extended — see leadgen/common/cost_policy.py
's module comment) — automatic consumption of Apify's real, tracked,
finite free monthly allowance is PERMANENTLY authorized in the checked-in
config itself; paid_usage_authorized stays permanently false and is
enforced (both at call time and at startup) to never combine with this
tier. This script performs NO config-file edit of any kind, temporary or
otherwise — the same standing configuration that ships in this repository
is exactly what a future scheduled run would use, unmodified. The only
thing this script does that a scheduled run would also need is call the
real, free, read-only refresh_apify_budget_pool() once at startup, so the
quota gate has a fresh observation of the real remaining allowance to
check THIS call's bounded cost against (leadgen/common/quota_policy.py's
required_quota_units mechanism) — never a paid or state-changing call.

SCOPE (exactly as instructed): California -> Los Angeles (config/
location_coverage.yaml, reusing the same in_progress row every prior real
smoke test in this project has used and left uncompleted). ONE canonical
industry already Apify-mapped: "Toys & Games" (config/
apify_industry_mapping.yaml -> ["Consumer Goods"] — the exact filter value
a prior real controlled call (2026-09-19) already confirmed surfaces a
genuinely ICP-relevant result for this same geography). Apify max_items
capped to 3 (company) / 2 (contact) — LOWER than config/apify_actors.yaml's
configured defaults (10 / 5), never higher. max_total_charge_usd capped to
$0.05 per call (well under config's $1.00 default) as an extra, tighter
guard for this one-off test, on top of the existing application-level
cumulative budget pool.

IDEMPOTENCY (task item 7): after the one real Apify call, a SECOND
run_pipeline() pass replays the EXACT SAME already-fetched SourcingResult
(captured in memory, no new network call of any kind) through the real
persistence layer, to prove reprocessing cannot create a duplicate
canonical lead, assignment, or Sheet export row.

Run: python scripts/run_real_hunter_failover_apify_test_20260906.py
"""

from __future__ import annotations

import dataclasses
import os
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import yaml
from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config
from leadgen.campaigns.loader import (
    load_apify_industry_mapping,
    load_campaigns,
    load_company_discovery_source_priority,
    load_cost_policy,
    load_data_policy,
    load_location_coverage_config,
    load_pipeline_config,
)
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation
from leadgen.common.ids import now_iso
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.observability.run_log import find_duplicate_exports_for_run
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport as ApifyHttpTransport, refresh_apify_budget_pool
from leadgen.sourcing.apify_company_discovery import RealApifyRunner
from leadgen.sourcing.contact_discovery import title_tiers_from_campaigns
from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport as HunterHttpTransport
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter
import leadgen.sourcing.hunter_location_source as hunter_location_source
from leadgen.sourcing.location_coverage import record_location_coverage_stats, select_next_sourcing_location
from leadgen.sourcing.providers import HunterDomainSearchProvider
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

SELECTED_INDUSTRY = "Toys & Games"
APIFY_CATEGORIES = ["Consumer Goods"]
COMPANY_MAX_ITEMS = 3
CONTACT_MAX_ITEMS = 2
MAX_TOTAL_CHARGE_USD = 0.05


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _NotConfiguredEnrichment:
    def fetch(self, lead, fields):
        from leadgen.common.provider_status import ProviderStatus
        from leadgen.enrichment.enrich import EnrichmentResult
        return EnrichmentResult(status=ProviderStatus.BLOCKED_BY_COST_POLICY, fields={})


class _CapturingAdapter:
    """Wraps a real SourceAdapter, records its one real .fetch() result so a
    SECOND pass can replay it with zero further network calls (idempotency
    proof, task item 7)."""

    def __init__(self, inner):
        self.inner = inner
        self.captured = None

    def fetch(self):
        self.captured = self.inner.fetch()
        return self.captured


class _ReplayAdapter:
    """Returns an already-captured SourcingResult verbatim - makes NO
    external call of any kind."""

    def __init__(self, captured):
        self.captured = captured

    def fetch(self):
        return self.captured


def _build_verification_provider(conn, cost_policy):
    """Copied verbatim in spirit from scripts/run_pipeline.py's own function
    of the same name - the REAL, currently-active verification chain. Hunter's
    verification role stays fully active in this test (this task's §4) even
    though Hunter's DISCOVERY role is deliberately absent."""
    from leadgen.verification.abstract_api_verify import AbstractApiVerificationProvider
    from leadgen.verification.abstract_api_verify import RequestsHttpTransport as AbstractHttpTransport
    from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING, ChainedVerificationProvider
    from leadgen.verification.hunter_email_verifier import HunterEmailVerifierProvider

    hunter_key = os.environ.get("HUNTER_API_KEY")
    abstract_key = os.environ.get("ABSTRACT_API_KEY") or os.environ.get("ABSTRACT_API_EMAIL_VALIDATION_KEY")
    hunter_provider = HunterEmailVerifierProvider(HunterClient(hunter_key, HunterHttpTransport())) if hunter_key else None
    abstract_provider = AbstractApiVerificationProvider(abstract_key, AbstractHttpTransport()) if abstract_key else None
    chain = ChainedVerificationProvider(
        conn, cost_policy, hunter_provider=hunter_provider, abstract_provider=abstract_provider,
        mailveri_provider=None,
    )
    return "verification_fallback_chain", chain, CHAINED_VERIFICATION_STATUS_MAPPING


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== REAL 'Hunter is not a single point of failure' controlled test starting: {now_iso()} ===")
    print(f"Scope: California -> Los Angeles, industry={SELECTED_INDUSTRY!r} (Apify-only company+contact discovery)")
    print()

    config_dir = REPO_ROOT / "config"
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
        cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")  # unmodified, as-shipped
        data_policy = load_data_policy(config_dir / "data_policy.yaml")
        location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
        apify_industry_mapping = load_apify_industry_mapping(config_dir / "apify_industry_mapping.yaml")
        source_priority = load_company_discovery_source_priority(config_dir / "company_discovery_sources.yaml")
    except Exception as exc:
        print(f"FATAL: could not load configuration: {exc}")
        return 2

    print("=== Startup validation (CLAUDE.md §20, now including cost_policy's free_budget/paid_usage_authorized check) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"], cost_policy=cost_policy)
        print("valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s) - refusing to run:")
        for error in exc.errors:
            print(f"  - {error}")
        return 2

    print()
    print("=== Apify cost-policy status (as-shipped in config/cost_policy.yaml - NO edit made by this script) ===")
    for name in ("apify_company_discovery", "apify_contact_discovery"):
        p = cost_policy.providers[name]
        print(f"  {name}: enabled={p.enabled} approved={p.approved} cost_tier={p.cost_tier} "
              f"paid_usage_authorized={p.paid_usage_authorized}")

    if apify_industry_mapping.mapping.get(SELECTED_INDUSTRY) != APIFY_CATEGORIES:
        print(f"FATAL: config/apify_industry_mapping.yaml's mapping for {SELECTED_INDUSTRY!r} "
              f"is not {APIFY_CATEGORIES!r} - refusing to run with an unconfirmed filter value.")
        return 2
    if "apify_company_discovery" not in source_priority:
        print("FATAL: apify_company_discovery is not in config/company_discovery_sources.yaml's priority - "
              "refusing to run a 'prove the configured fallback works' test against an unconfigured order.")
        return 2

    affected_campaigns = [c.campaign_id for c in campaigns if c.active and SELECTED_INDUSTRY in (c.icp_rules.industry_in or [])]
    print(f"Campaigns whose icp_rules.industry_in includes {SELECTED_INDUSTRY!r}: {affected_campaigns}")

    apify_token = leadgen_config.apify_api_token()
    hunter_api_key = os.environ.get("HUNTER_API_KEY")  # verification role only, not discovery
    if not apify_token:
        print("FATAL: APIFY_API_TOKEN not set - refusing to run.")
        return 2

    with open(config_dir / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        apify_actors_raw = yaml.safe_load(fh)
    company_actor_cfg = dict(apify_actors_raw["company_discovery_actors"]["pipelinelabs_leads_finder"])
    contact_actor_cfg = dict(apify_actors_raw["contact_discovery_actors"]["pipelinelabs_leads_finder"])
    # Decrease-only overrides for this one controlled test - never above the
    # configured defaults.
    company_actor_cfg["max_items"] = min(COMPANY_MAX_ITEMS, company_actor_cfg["max_items"])
    company_actor_cfg["max_total_charge_usd"] = min(MAX_TOTAL_CHARGE_USD, company_actor_cfg["max_total_charge_usd"])
    contact_actor_cfg["max_items"] = min(CONTACT_MAX_ITEMS, contact_actor_cfg["max_items"])
    contact_actor_cfg["max_total_charge_usd"] = min(MAX_TOTAL_CHARGE_USD, contact_actor_cfg["max_total_charge_usd"])
    print(f"Company actor config (capped): {company_actor_cfg}")
    print(f"Contact actor config (capped): {contact_actor_cfg}")

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)

    location = select_next_sourcing_location(conn, location_config)
    if location is None:
        print("FATAL: select_next_sourcing_location() returned None.")
        conn.close()
        return 2
    print()
    print(f"Selected location row: {location.country} / {location.state} / {location.city_or_area} (status={location.coverage_status})")

    apify_client = ApifyClient(apify_token, ApifyHttpTransport())
    apify_runner = RealApifyRunner(apify_client)

    print()
    print("=== Refreshing REAL Apify account budget pool (free, read-only) - the ONE automatic step "
          "a scheduled run would also perform, no manual authorization involved ===")
    pre_status = refresh_apify_budget_pool(conn, apify_client)
    pre_pool = repository.get_quota_pool(conn, "apify", "monthly_usage_usd_x100")
    if pre_status.value != "available" or pre_pool is None:
        print(f"FATAL: could not establish a real Apify budget-pool observation (status={pre_status.value}) - "
              "the quota gate will correctly block Apify with quota_unknown and fall through to the next source.")
        conn.close()
        return 2
    print(f"  BEFORE: used=${pre_pool.used / 100:.4f} limit=${pre_pool.limit_value / 100:.2f} "
          f"remaining=${(pre_pool.limit_value - pre_pool.used) / 100:.4f} (observed_at={pre_pool.observed_at})")

    tiers = title_tiers_from_campaigns(campaigns)

    real_adapter = hunter_location_source.build_fallback_aware_industry_scoped_adapter(
        location, HunterClient(hunter_api_key, HunterHttpTransport()) if hunter_api_key else None,
        tiers, conn, cost_policy,
        canonical_industry=SELECTED_INDUSTRY,
        hunter_industry_values=None,  # <-- Hunter deliberately UNAVAILABLE for company discovery
        osm_shop_tags=None, osm_transport=None,
        la_naics_codes=None, la_transport=None,
        overture_categories=None, overture_bbox=None, overture_transport=None,
        apify_categories=APIFY_CATEGORIES, apify_runner=apify_runner,
        apify_company_actor_config=company_actor_cfg, apify_contact_actor_config=contact_actor_cfg,
        source_priority=source_priority,
    )
    print(f"Company-discovery provider: {real_adapter.config.company_discovery_provider_name}")

    # Strip Hunter Domain Search out of contact discovery too - Hunter
    # deliberately UNAVAILABLE for BOTH discovery roles in this test
    # (verification is a separate, still-active concern - see
    # _build_verification_provider below).
    stripped_contact_providers = [
        (name, provider) for name, provider in real_adapter.config.contact_discovery_providers
        if name != HunterDomainSearchProvider.NAME
    ]
    assert len(stripped_contact_providers) == len(real_adapter.config.contact_discovery_providers) - 1, (
        "expected exactly one Hunter Domain Search entry to be stripped"
    )
    hunter_free_config = dataclasses.replace(real_adapter.config, contact_discovery_providers=stripped_contact_providers)
    adapter = HunterSourceAdapter(conn, hunter_free_config)
    print(f"Contact-discovery providers (Hunter-free): {[name for name, _ in stripped_contact_providers]}")
    print(f"Email-finder provider: {adapter.config.email_finder_provider_name} "
          "(never actually invoked - Apify contact discovery already supplies email)")

    verification_provider_name, verification_provider, verification_status_mapping = _build_verification_provider(conn, cost_policy)
    print(f"Verification provider: {verification_provider_name}")

    credentials_path = os.environ["GOOGLE_SHEETS_CREDENTIALS_FILE"]
    sheet_writer = GoogleSheetsWriter(credentials_path)

    capturing_adapter = _CapturingAdapter(adapter)

    print()
    print("=== PASS 1: real run_pipeline() - LIVE (dry_run=False), the one real Apify call ===")
    run = None
    replay_run = None
    try:
        run = run_pipeline(
            conn,
            source_adapters=[capturing_adapter],
            campaigns=campaigns,
            pipeline_config=pipeline_config,
            cost_policy=cost_policy,
            data_policy=data_policy,
            enrichment_provider_name="not_configured",
            enrichment_provider=_NotConfiguredEnrichment(),
            verification_provider_name=verification_provider_name,
            verification_provider=verification_provider,
            verification_status_mapping=verification_status_mapping,
            content_store=_EmptyContentStore(),
            sheet_writer=sheet_writer,
            dry_run=False,
        )
    except Exception:
        print()
        print("!!! PASS 1 raised an exception mid-batch. Full traceback: !!!")
        traceback.print_exc()
        run = None

    if run is not None:
        print()
        print(f"=== PASS 1 run.run_id: {run.run_id} ===")
        for key, value in (run.counts or {}).items():
            print(f"  {key}: {value}")

        print()
        print("=== PASS 2 (idempotency, task item 7): replay the SAME captured result, zero new network calls ===")
        replay_adapter = _ReplayAdapter(capturing_adapter.captured)
        try:
            replay_run = run_pipeline(
                conn,
                source_adapters=[replay_adapter],
                campaigns=campaigns,
                pipeline_config=pipeline_config,
                cost_policy=cost_policy,
                data_policy=data_policy,
                enrichment_provider_name="not_configured",
                enrichment_provider=_NotConfiguredEnrichment(),
                verification_provider_name=verification_provider_name,
                verification_provider=verification_provider,
                verification_status_mapping=verification_status_mapping,
                content_store=_EmptyContentStore(),
                sheet_writer=sheet_writer,
                dry_run=False,
            )
        except Exception:
            print("!!! PASS 2 raised an exception. Full traceback: !!!")
            traceback.print_exc()
            replay_run = None

        if replay_run is not None:
            print(f"=== PASS 2 run.run_id: {replay_run.run_id} ===")
            for key, value in (replay_run.counts or {}).items():
                print(f"  {key}: {value}")

    print()
    print("=== Refreshing REAL Apify account budget pool (free, read-only) - AFTER the call ===")
    post_status = refresh_apify_budget_pool(conn, apify_client)
    post_pool = repository.get_quota_pool(conn, "apify", "monthly_usage_usd_x100")
    if post_status.value == "available" and post_pool is not None:
        print(f"  AFTER:  used=${post_pool.used / 100:.4f} limit=${post_pool.limit_value / 100:.2f} "
              f"remaining=${(post_pool.limit_value - post_pool.used) / 100:.4f} (observed_at={post_pool.observed_at})")
        print(f"  delta since BEFORE reading: ${(post_pool.used - pre_pool.used) / 100:.4f} "
              "(Apify's own account-usage endpoint may lag real-time billing - reported as-observed, not estimated)")
    else:
        print(f"  could not refresh (status={post_status.value}) - reporting the BEFORE reading only, honestly.")

    if run is not None:
        print()
        print("=== Duplicate-export check (PASS 1 run, scoped to THIS run_id only) ===")
        dupes = find_duplicate_exports_for_run(conn, run.run_id)
        print("  none" if not dupes else dupes)

        print()
        print("=== Per-lead detail (PASS 1) ===")
        assignments = []
        for c in campaigns:
            if c.campaign_id in affected_campaigns:
                assignments.extend([a for a in repository.list_campaign_assignments_for_run(conn, run.run_id) if a.campaign_id == c.campaign_id])
        exported_keys = []
        for a in assignments:
            lead = repository.get_lead(conn, a.lead_id)
            sources = repository.list_lead_sources(conn, a.lead_id) if lead else []
            print(f"  lead_id={a.lead_id} campaign={a.campaign_id} status={a.assignment_status} "
                  f"email={lead.email if lead else None!r} email_status={lead.email_verification_status if lead else None!r} "
                  f"verification_provider={lead.email_verification_provider if lead else None!r} "
                  f"source={[s.source for s in sources]!r}")
            if a.assignment_status == "exported":
                exported_keys.append(f"{a.campaign_id}:{a.lead_id}")

        discovered = (run.counts or {}).get("discovered", 0)
        duplicates = (run.counts or {}).get("duplicates", 0)
        record_location_coverage_stats(
            conn, location,
            businesses_discovered=discovered,
            canonical_leads_created=max(discovered - duplicates, 0),
            duplicates=duplicates,
            suppressed=(run.counts or {}).get("suppressed", 0),
            unmatched=(run.counts or {}).get("unmatched", 0),
            exportable=sum(((run.counts or {}).get("assigned") or {}).values()),
            run_id=run.run_id,
        )
        print()
        print(f"=== Tracking recorded for location {location.city_or_area!r} against run_id={run.run_id} ===")

        if replay_run is not None:
            print()
            print("=== PASS 2 idempotency proof: export_records for the SAME export_key still resolve to the ORIGINAL export ===")
            for key in exported_keys:
                record = repository.get_export_record_by_key(conn, key)
                print(f"  export_key={key!r} -> export_id={record.export_id if record else None!r} "
                      f"status={record.status if record else None!r}")
            dupes2 = find_duplicate_exports_for_run(conn, replay_run.run_id)
            print(f"  PASS 2 duplicate-export check (scoped to PASS 2 run_id): {'none' if not dupes2 else dupes2}")
    else:
        print("No PASS 1 run.counts available (the run did not complete).")

    conn.close()
    print()
    print(f"=== Done: {now_iso()} ===")
    return 0 if run is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
