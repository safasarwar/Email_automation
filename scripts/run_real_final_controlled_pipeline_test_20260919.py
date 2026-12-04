"""ONE-TIME CONTROLLED REAL END-TO-END PIPELINE TEST — authorized
2026-09-19 ("final controlled pipeline test" — item 19: prove discovery ->
normalization -> dedup -> geography -> industry provenance -> contact
discovery -> title qualification -> email selection -> verification ->
suppression -> campaign routing -> assignment -> final validation ->
Google Sheets export -> tracking, end to end, for real, at the smallest
safe scope).

Scope, exactly as instructed:
    United States -> California -> Los Angeles (config/location_coverage.yaml)
    ONE canonical industry: Automotive (already Hunter-mapped, and the same
    industry a prior real smoke test (2026-09-11) already proved works end
    to end — reused here deliberately for RELIABILITY at this final gate,
    not novelty)
    Capped to 3 companies (well within the "no more than 2-5" instruction)
    Currently supported/ACTIVE sources only:
      - company discovery: build_fallback_aware_industry_scoped_adapter()
        (Hunter primary; Apify/Overture/OSM/LA all correctly stay
        unreachable — Apify is cost_tier: paid/unauthorized, and no
        transport is supplied for Overture/OSM/LA here, so this run
        exercises exactly "Hunter succeeds, no unnecessary fallback call")
      - contact discovery: Hunter Domain Search (no Apify runner supplied —
        cost_tier: paid/unauthorized would block it anyway; this proves
        Hunter's own primary path, the same one a real run would use first)
      - email finding: Hunter Email Finder -> Minelead (ChainedEmailFinderProvider,
        real MINELEAD_API_KEY - only reached if Hunter's inline result has
        no email, which is not expected for Domain Search's normal case)
      - verification: the REAL currently-active chain (Hunter inline ->
        Hunter standalone -> Abstract -> verification_fallback_chain),
        copied from scripts/run_pipeline.py's own _build_verification_provider()
      - export: the REAL GoogleSheetsWriter, against the REAL configured
        campaign Sheet(s)

Does NOT activate the scheduler. Does NOT mark Los Angeles "completed"
(same reasoning as every prior real smoke test in this project — a
1-of-N-industry test must not block the other industries from ever being
sourced later).

Run: python scripts/run_real_final_controlled_pipeline_test_20260919.py
"""

from __future__ import annotations

import dataclasses
import os
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import (
    load_campaigns,
    load_cost_policy,
    load_data_policy,
    load_hunter_industry_mapping,
    load_location_coverage_config,
    load_pipeline_config,
)
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation
from leadgen.common.ids import now_iso
from leadgen.common.quota_policy import evaluate_provider_quota, pools_for_provider
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.observability.run_log import find_duplicate_exports_for_run
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.company_discovery import CompanyDiscoveryResult, plan_industry_scoped_sourcing
from leadgen.sourcing.contact_discovery import title_tiers_from_campaigns
from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter
import leadgen.sourcing.hunter_location_source as hunter_location_source
from leadgen.sourcing.location_coverage import record_location_coverage_stats, select_next_sourcing_location
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

SELECTED_INDUSTRY = "Automotive"
CAP = 3  # max companies allowed past company-discovery into contact discovery


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _CappedDiscoveryProvider:
    """Wraps a real CompanyDiscoveryProvider and truncates its results to
    at most `cap` companies. SCRIPT-LOCAL safety net for this one test
    only — never part of the reusable pipeline (same pattern as every
    prior real smoke test in this project)."""

    def __init__(self, inner, cap: int):
        self.inner = inner
        self.cap = cap
        self.real_result_count: int | None = None

    def discover(self) -> CompanyDiscoveryResult:
        result = self.inner.discover()
        self.real_result_count = len(result.companies)
        if len(result.companies) > self.cap:
            return dataclasses.replace(result, companies=result.companies[: self.cap])
        return result


def _build_verification_provider(conn, cost_policy):
    """Copied verbatim in spirit from scripts/run_pipeline.py's own
    function of the same name — the REAL, currently-active verification
    chain, not a test double."""
    from leadgen.verification.abstract_api_verify import AbstractApiVerificationProvider
    from leadgen.verification.abstract_api_verify import RequestsHttpTransport as AbstractHttpTransport
    from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING, ChainedVerificationProvider
    from leadgen.verification.hunter_email_verifier import HunterEmailVerifierProvider

    hunter_key = os.environ.get("HUNTER_API_KEY")
    abstract_key = os.environ.get("ABSTRACT_API_KEY") or os.environ.get("ABSTRACT_API_EMAIL_VALIDATION_KEY")
    hunter_provider = HunterEmailVerifierProvider(HunterClient(hunter_key, RequestsHttpTransport())) if hunter_key else None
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

    print(f"=== REAL final controlled end-to-end pipeline test starting: {now_iso()} ===")
    print(f"Scope: California -> Los Angeles, industry={SELECTED_INDUSTRY!r}, cap={CAP} companies")
    print()

    config_dir = REPO_ROOT / "config"
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
        cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
        data_policy = load_data_policy(config_dir / "data_policy.yaml")
        location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
        industry_mapping = load_hunter_industry_mapping(config_dir / "hunter_industry_mapping.yaml")
    except Exception as exc:
        print(f"FATAL: could not load configuration: {exc}")
        return 2

    print("=== Startup validation (CLAUDE.md §20) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"])
        print("valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s) — refusing to run:")
        for error in exc.errors:
            print(f"  - {error}")
        return 2

    affected_campaigns = [c.campaign_id for c in campaigns if c.active and SELECTED_INDUSTRY in (c.icp_rules.industry_in or [])]
    print(f"Campaigns whose icp_rules.industry_in includes {SELECTED_INDUSTRY!r}: {affected_campaigns}")

    plan = plan_industry_scoped_sourcing(campaigns, industry_mapping.mapping)
    mapped_dict = dict(plan.mapped)
    if SELECTED_INDUSTRY not in mapped_dict:
        print(f"FATAL: {SELECTED_INDUSTRY!r} not mapped in hunter_industry_mapping.yaml")
        return 2

    tiers = title_tiers_from_campaigns(campaigns)

    print()
    print("=== Cost/quota pre-flight ===")
    for provider_name in ("hunter_discover", "hunter_domain_search", "hunter_email_finder", "verification_fallback_chain", "minelead_email_finder", "email_finder_fallback_chain"):
        p = cost_policy.providers.get(provider_name)
        print(f"  {provider_name}: enabled={p.enabled if p else None} approved={p.approved if p else None} cost_tier={p.cost_tier if p else None}")
    for provider_name in ("apify_company_discovery", "apify_contact_discovery"):
        p = cost_policy.providers.get(provider_name)
        print(f"  {provider_name}: enabled={p.enabled} approved={p.approved} cost_tier={p.cost_tier} "
              f"paid_usage_authorized={p.paid_usage_authorized} (expected: blocked, never actually reachable)")

    api_key = os.environ.get("HUNTER_API_KEY")
    minelead_key = os.environ.get("MINELEAD_API_KEY")
    if not api_key:
        print("FATAL: HUNTER_API_KEY not set — refusing to run.")
        return 2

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

    client = HunterClient(api_key, RequestsHttpTransport())

    minelead_provider = None
    if minelead_key:
        from leadgen.sourcing.minelead_email_finder import MineleadEmailFinderProvider
        from leadgen.sourcing.minelead_email_finder import RequestsHttpTransport as MineleadHttpTransport
        minelead_provider = MineleadEmailFinderProvider(minelead_key, MineleadHttpTransport(), conn)

    real_adapter = hunter_location_source.build_fallback_aware_industry_scoped_adapter(
        location, client, tiers, conn, cost_policy,
        canonical_industry=SELECTED_INDUSTRY, hunter_industry_values=mapped_dict[SELECTED_INDUSTRY],
        osm_shop_tags=None, osm_transport=None,
        minelead_email_finder_provider=minelead_provider,
        # apify_runner intentionally omitted (None) - cost_policy would
        # block it anyway (cost_tier: paid, paid_usage_authorized: false);
        # this proves the "Hunter succeeds, no unnecessary fallback" path.
    )
    capped_provider = _CappedDiscoveryProvider(real_adapter.config.company_discovery_provider, CAP)
    capped_config = dataclasses.replace(real_adapter.config, company_discovery_provider=capped_provider)
    adapter = HunterSourceAdapter(conn, capped_config)

    verification_provider_name, verification_provider, verification_status_mapping = _build_verification_provider(conn, cost_policy)
    print(f"Verification provider: {verification_provider_name}")
    print(f"Email-finder provider: {real_adapter.config.email_finder_provider_name}")
    print(f"Company-discovery provider: {real_adapter.config.company_discovery_provider_name}")

    credentials_path = os.environ["GOOGLE_SHEETS_CREDENTIALS_FILE"]
    sheet_writer = GoogleSheetsWriter(credentials_path)

    print()
    print("=== Running the REAL, unmodified pipeline (run_pipeline) — LIVE (dry_run=False) ===")
    try:
        run = run_pipeline(
            conn,
            source_adapters=[adapter],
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
        print("!!! The real run raised an exception mid-batch. Full traceback: !!!")
        traceback.print_exc()
        run = None

    print()
    print(f"Real Discover result: {capped_provider.real_result_count} companies "
          f"({min(capped_provider.real_result_count or 0, CAP)} proceeded past the cap)")

    if run is not None:
        print()
        print(f"=== run.run_id: {run.run_id} ===")
        print("=== run_pipeline() counts ===")
        for key, value in (run.counts or {}).items():
            print(f"  {key}: {value}")

        counts = run.counts or {}
        discovered = counts.get("discovered", 0)
        duplicates = counts.get("duplicates", 0)
        record_location_coverage_stats(
            conn, location,
            businesses_discovered=discovered,
            canonical_leads_created=max(discovered - duplicates, 0),
            duplicates=duplicates,
            suppressed=counts.get("suppressed", 0),
            unmatched=counts.get("unmatched", 0),
            exportable=sum((counts.get("assigned") or {}).values()),
            run_id=run.run_id,
        )
        print()
        print("=== Duplicate-export check (scoped to THIS run_id only) ===")
        dupes = find_duplicate_exports_for_run(conn, run.run_id)
        print("  none" if not dupes else dupes)

        print()
        print("=== Per-lead detail for this run ===")
        assignments = []
        for c in campaigns:
            if c.campaign_id in affected_campaigns:
                assignments.extend([a for a in repository.list_campaign_assignments_for_run(conn, run.run_id) if a.campaign_id == c.campaign_id])
        for a in assignments:
            lead = repository.get_lead(conn, a.lead_id)
            print(f"  lead_id={a.lead_id} campaign={a.campaign_id} status={a.assignment_status} "
                  f"email={lead.email if lead else None!r} email_status={lead.email_verification_status if lead else None!r}")
    else:
        print("No run.counts available (the run did not complete).")

    conn.close()
    print()
    print(f"=== Done: {now_iso()} ===")
    return 0 if run is not None else 1


class _NotConfiguredEnrichment:
    def fetch(self, lead, fields):
        from leadgen.common.provider_status import ProviderStatus
        from leadgen.enrichment.enrich import EnrichmentResult
        return EnrichmentResult(status=ProviderStatus.BLOCKED_BY_COST_POLICY, fields={})


if __name__ == "__main__":
    raise SystemExit(main())
