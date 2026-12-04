"""ONE-TIME CONTROLLED VALIDATION — 2026-09-08. Not a scheduled entrypoint.

Proves, with a very small, bounded, real live run, that:
  1. leadgen.pipeline.run_campaign_deficit_driven_sourcing_cycle() (new
     this task) actually reaches configured US locations beyond Los
     Angeles when a campaign's own industry is exhausted there.
  2. camp-06/camp-07/camp-08 (the three campaigns confirmed still blocked
     as of the prior LA-only manual replenishment) can now reach a real
     sourcing/contact-discovery path.

This is NOT a bulk run: max_units_total/max_locations/per-industry company
caps are all small and explicit below — the point is proving the mechanism
reaches new ground, not filling the day's full deficit. Does not touch
Task Scheduler, does not trigger either scheduled task, does not modify
the 07:00/08:00 schedule, does not modify campaign config/business rules,
and does not mark any whole location "completed" (leadgen.pipeline's own
module comment on run_campaign_deficit_driven_sourcing_cycle() — that
remains exclusively the broad scheduled cycle's job). Reuses the exact
same real provider wiring as every other real script in this project
(scripts.run_location_sourcing_cycle's own factory/verification-provider
builders), and the SAME location-sourcing lock (shared real provider
quota with the scheduled 08:00 cycle).

Run: python scripts/run_campaign_deficit_geo_validation_20260908.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import scripts.run_location_sourcing_cycle as sourcing_wiring  # noqa: E402 - real, existing production wiring reused verbatim

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import (  # noqa: E402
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
import leadgen.campaigns.target_tracking as target_tracking  # noqa: E402
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import finalize_interrupted_runs  # noqa: E402
from leadgen.pipeline import run_campaign_deficit_driven_sourcing_cycle  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

TARGET_CAMPAIGN_IDS = ["camp-06", "camp-07", "camp-08"]  # camp-05 already has real inventory - not re-targeted here

# Small, explicit bounds - this is a controlled validation, never a bulk
# run. Widened after the first pass (LA + San Diego, 6 units, bounded_stop
# with no export yet) to genuinely reach every remaining configured city
# at least once for these 3 campaigns' industries - still bounded, still
# small, never unbounded.
MAX_UNITS_TOTAL = 15
MAX_LOCATIONS = 5
MAX_COMPANIES_PER_INDUSTRY = 4

_LOCK_PATH = sourcing_wiring._LOCK_PATH  # the SAME lock the scheduled sourcing cycle uses


class _CappedFactory:
    """Wraps a real location-source-adapter factory, capping each
    resulting adapter's company-discovery step to MAX_COMPANIES_PER_
    INDUSTRY - the same mechanism scripts/run_location_sourcing_cycle.py's
    own --max-companies-per-industry uses, via sourcing_wiring._cap_
    adapter_companies() (never increases any provider's own configured
    limit, only decreases it)."""

    def __init__(self, inner_factory, cap: int):
        self.inner_factory = inner_factory
        self.cap = cap

    def __call__(self, location):
        import dataclasses

        plan = self.inner_factory(location)
        return dataclasses.replace(
            plan, adapters=[sourcing_wiring._cap_adapter_companies(a, self.cap) for a in plan.adapters],
        )


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== ONE-TIME CONTROLLED GEO-DEFICIT VALIDATION starting: {now_iso()} ===")
    print(f"Target campaigns: {TARGET_CAMPAIGN_IDS} (camp-05 already has real inventory from the prior manual run)")
    print(f"Bounds: max_units_total={MAX_UNITS_TOTAL} max_locations={MAX_LOCATIONS} max_companies_per_industry={MAX_COMPANIES_PER_INDUSTRY}")
    print("This does NOT modify Task Scheduler, does NOT trigger either scheduled task, does NOT mark any")
    print("whole location 'completed'.")

    config_dir = REPO_ROOT / "config"
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
        cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
        data_policy = load_data_policy(config_dir / "data_policy.yaml")
        location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
        hunter_industry_mapping = load_hunter_industry_mapping(config_dir / "hunter_industry_mapping.yaml")
        osm_industry_mapping = load_osm_industry_mapping(config_dir / "osm_industry_mapping.yaml")
        la_industry_mapping = load_la_naics_industry_mapping(config_dir / "la_naics_industry_mapping.yaml")
        overture_industry_mapping = load_overture_industry_mapping(config_dir / "overture_industry_mapping.yaml")
        overture_geography_bbox = load_overture_geography_bbox(config_dir / "overture_geography_bbox.yaml")
        company_discovery_source_priority = load_company_discovery_source_priority(config_dir / "company_discovery_sources.yaml")
    except Exception as exc:
        print(f"FATAL: could not load configuration: {exc}")
        return 2

    print("=== Startup validation (CLAUDE.md §20) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"])
        print("valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s):")
        for error in exc.errors:
            print(f"  - {error}")
        return 2

    target_campaigns = [c for c in campaigns if c.campaign_id in TARGET_CAMPAIGN_IDS]
    print()
    print("Real campaign -> domain -> Sheet mapping (from config/campaigns.yaml, unmodified):")
    for c in target_campaigns:
        print(f"  {c.campaign_id}: {c.domain} -> {c.google_sheet_id} (industries: {c.icp_rules.industry_in})")

    lock = RunLock(_LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: the location-sourcing lock is currently held ({exc}) — refusing to start, not bypassing it.")
        return 0

    try:
        return _main_locked(
            campaigns, target_campaigns, pipeline_config, cost_policy, data_policy, location_config,
            hunter_industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
            overture_geography_bbox, company_discovery_source_priority,
        )
    finally:
        lock.release()


def _main_locked(
    all_campaigns, target_campaigns, pipeline_config, cost_policy, data_policy, location_config,
    hunter_industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
    overture_geography_bbox, company_discovery_source_priority,
) -> int:
    db_path = REPO_ROOT / "data" / "leadgen.db"
    try:
        conn = connect(db_path)
        init_db(conn)
        repository.sync_campaigns(conn, all_campaigns)
    except Exception as exc:
        print(f"FATAL: could not open/prepare the database at {db_path}: {exc}")
        return 2

    interrupted = finalize_interrupted_runs(conn)
    if interrupted:
        print(f"Finalized {len(interrupted)} previously-interrupted run(s) as status='interrupted': {interrupted}")

    print()
    print("=== Deficits before this validation ===")
    for cid in TARGET_CAMPAIGN_IDS:
        c = next(x for x in all_campaigns if x.campaign_id == cid)
        status = target_tracking.compute_campaign_target_status(conn, c, pipeline_config)
        print(f"  {cid}: target={status.target.daily_target} exported_today={status.daily_exported} remaining={status.daily_remaining}")

    real_factory = sourcing_wiring._build_location_source_adapter_factory(
        cost_policy, target_campaigns, hunter_industry_mapping, osm_industry_mapping, la_industry_mapping,
        overture_industry_mapping, overture_geography_bbox, company_discovery_source_priority, conn,
        pipeline_config,
    )
    if real_factory is None:
        print("FATAL: HUNTER_API_KEY not configured — sourcing cannot run at all.")
        conn.close()
        return 2

    capped_factory = _CappedFactory(real_factory, MAX_COMPANIES_PER_INDUSTRY)

    credentials_path = leadgen_config.google_sheets_credentials_file()
    sheet_writer = GoogleSheetsWriter(credentials_path)
    verification_provider_name, verification_provider, verification_status_mapping = (
        sourcing_wiring._build_verification_provider(conn, cost_policy)
    )

    result = run_campaign_deficit_driven_sourcing_cycle(
        conn, location_config, capped_factory,
        campaigns=all_campaigns,  # FULL real campaign list - multi-campaign eligibility stays intact
        target_campaign_ids=TARGET_CAMPAIGN_IDS,
        pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
        enrichment_provider_name="no_real_enrichment_provider_configured",
        enrichment_provider=sourcing_wiring._NotConfiguredEnrichmentProvider(),
        verification_provider_name=verification_provider_name,
        verification_provider=verification_provider,
        verification_status_mapping=verification_status_mapping,
        content_store=sourcing_wiring._EmptyContentStore(),
        sheet_writer=sheet_writer,
        max_units_total=MAX_UNITS_TOTAL, max_locations=MAX_LOCATIONS,
        dry_run=False,
    )

    print()
    print(f"=== RESULT: status={result.status} ===")
    print(f"Locations visited (in order): {result.locations_visited}")
    print(f"Units processed:")
    for u in result.units:
        print(f"  {u.location_label} / {u.industry!r}: outcome={u.outcome} discovered={u.discovered} exported={u.exported} (run_id={u.run_id})")
    print()
    print("=== Deficits after this validation ===")
    for cid in TARGET_CAMPAIGN_IDS:
        c = next(x for x in all_campaigns if x.campaign_id == cid)
        status = target_tracking.compute_campaign_target_status(conn, c, pipeline_config)
        print(f"  {cid}: target={status.target.daily_target} exported_today={status.daily_exported} remaining={status.daily_remaining}")

    print()
    print("location_coverage rows touched (real stats recorded, no location marked 'completed' by this script):")
    for state_cfg in location_config.states:
        for loc in repository.list_location_coverage_for_state(conn, "United States", state_cfg.state):
            print(f"  {loc.state}/{loc.city_or_area}: status={loc.coverage_status} businesses_discovered={loc.businesses_discovered}")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
