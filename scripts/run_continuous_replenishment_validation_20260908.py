"""ONE-TIME CONTROLLED VALIDATION - 2026-09-08 "continuous campaign-
coverage/replenishment" task. Not a scheduled entrypoint (the scheduler
now runs scripts/run_location_sourcing_cycle.py --mode deficit instead -
see that script and scripts/run_location_sourcing_cycle.cmd).

Proves, with a small, explicitly bounded, real live run against all FOUR
live campaigns (camp-05/06/07/08) simultaneously, that:

  1. every campaign's real, current, RESERVE-AWARE sourcing_deficit
     (leadgen.campaigns.target_tracking.compute_sourcing_deficits()) is
     evaluated independently before anything is sourced - no campaign is
     silently skipped because another campaign's own deficit happened to
     be satisfied first.
  2. the cycle (leadgen.pipeline.run_campaign_deficit_driven_sourcing_
     cycle()) genuinely reaches configured US locations beyond the
     previous 5-city pool (config/location_coverage.yaml now has 31
     cities/24 states) when a campaign's own industry is exhausted at the
     locations already tried.
  3. sourcing continues through every legitimate, currently-approved,
     free source (Hunter -> Apify (free_budget) -> Overture -> OSM
     (candles/vape only) -> LA Open Data) via the SAME real provider
     wiring every other production script in this project uses.
  4. any real qualifying company found is fully processed through the
     UNCHANGED, complete pipeline (dedup -> eligibility -> enrichment ->
     verification hard gate §12A -> suppression §13 -> routing -> export)
     - nothing here relaxes qualification/verification/suppression.
  5. a real export lands in the CORRECT campaign's Google Sheet
     (config/campaigns.yaml's own google_sheet_id - never invented).
  6. this run uses its own explicit small bounds and the SAME real
     location-sourcing lock the scheduled 08:00 task uses - it does not
     touch Task Scheduler, does not trigger either scheduled task, and
     does not modify the 07:00/08:00 schedule in any way.

Run: python scripts/run_continuous_replenishment_validation_20260908.py
"""

from __future__ import annotations

import dataclasses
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

TARGET_CAMPAIGN_IDS = ["camp-05", "camp-06", "camp-07", "camp-08"]

# Small, explicit bounds - this is a controlled validation, never a bulk
# run, but the location pool is now real and substantial (31 cities/24
# states) so a slightly larger max_locations than the first (5-city-era)
# validation is used to give a genuine chance of reaching new ground for
# the thinnest-supply campaigns (camp-06/07/08).
MAX_UNITS_TOTAL = 20
MAX_LOCATIONS = 8
MAX_COMPANIES_PER_INDUSTRY = 4

_LOCK_PATH = sourcing_wiring._LOCK_PATH  # the SAME lock the scheduled sourcing cycle uses


class _CappedFactory:
    def __init__(self, inner_factory, cap: int):
        self.inner_factory = inner_factory
        self.cap = cap

    def __call__(self, location):
        plan = self.inner_factory(location)
        return dataclasses.replace(
            plan, adapters=[sourcing_wiring._cap_adapter_companies(a, self.cap) for a in plan.adapters],
        )


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== CONTINUOUS REPLENISHMENT CONTROLLED VALIDATION starting: {now_iso()} ===")
    print(f"Target campaigns: {TARGET_CAMPAIGN_IDS} (all 4 live campaigns evaluated independently)")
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

    lock = RunLock(_LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: the location-sourcing lock is currently held ({exc}) - refusing to start, not bypassing it.")
        return 0

    try:
        return _main_locked(
            campaigns, pipeline_config, cost_policy, data_policy, location_config,
            hunter_industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
            overture_geography_bbox, company_discovery_source_priority,
        )
    finally:
        lock.release()


def _main_locked(
    all_campaigns, pipeline_config, cost_policy, data_policy, location_config,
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
        print(f"Finalized {len(interrupted)} previously-interrupted run(s): {interrupted}")

    print()
    print("=== Every target campaign's replenishment status BEFORE this validation (reserve-aware) ===")
    replenishment_before = target_tracking.compute_all_campaign_replenishment_statuses(conn, all_campaigns, pipeline_config)
    for cid in TARGET_CAMPAIGN_IDS:
        s = replenishment_before.get(cid)
        if s is None:
            print(f"  {cid}: NOT ACTIVE / not found")
            continue
        print(f"  {cid}: daily_target={s.target_status.target.daily_target} exported_today={s.target_status.daily_exported} "
              f"daily_remaining={s.target_status.daily_remaining} usable_inventory={s.usable_inventory} "
              f"reserve_target={s.reserve_target} sourcing_deficit={s.sourcing_deficit}")

    target_campaigns = [c for c in all_campaigns if c.campaign_id in TARGET_CAMPAIGN_IDS]
    print()
    print("Real campaign -> domain -> Sheet mapping (from config/campaigns.yaml, unmodified):")
    for c in target_campaigns:
        print(f"  {c.campaign_id}: {c.domain} -> {c.google_sheet_id} (industries: {c.icp_rules.industry_in})")

    real_factory = sourcing_wiring._build_location_source_adapter_factory(
        cost_policy, target_campaigns, hunter_industry_mapping, osm_industry_mapping, la_industry_mapping,
        overture_industry_mapping, overture_geography_bbox, company_discovery_source_priority, conn,
        pipeline_config,
    )
    if real_factory is None:
        print("FATAL: HUNTER_API_KEY not configured - sourcing cannot run at all.")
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
        campaigns=all_campaigns,  # FULL real campaign list - multi-campaign eligibility (CLAUDE.md §3) stays intact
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
    print("Units processed:")
    for u in result.units:
        print(f"  {u.location_label} / {u.industry!r}: outcome={u.outcome} discovered={u.discovered} exported={u.exported} (run_id={u.run_id})")

    print()
    print("=== Every target campaign's replenishment status AFTER this validation ===")
    replenishment_after = target_tracking.compute_all_campaign_replenishment_statuses(conn, all_campaigns, pipeline_config)
    for cid in TARGET_CAMPAIGN_IDS:
        s = replenishment_after.get(cid)
        if s is None:
            continue
        print(f"  {cid}: exported_today={s.target_status.daily_exported} usable_inventory={s.usable_inventory} "
              f"sourcing_deficit={s.sourcing_deficit}")
        if s.sourcing_deficit > 0 and s.target_status.shortfall_reasons:
            print(f"    reasons: {s.target_status.shortfall_reasons}")

    print()
    print("location_coverage rows touched (real stats recorded, no location marked 'completed' by this script):")
    for state_cfg in location_config.states:
        for loc in repository.list_location_coverage_for_state(conn, "United States", state_cfg.state):
            if loc.businesses_discovered or loc.coverage_status != "not_started":
                print(f"  {loc.state}/{loc.city_or_area}: status={loc.coverage_status} businesses_discovered={loc.businesses_discovered}")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
