"""ONE-TIME MANUAL RUN - 2026-09-08. Not a scheduled entrypoint, not a
pipeline-code change. User request: sweep the newly-expanded US location
pool specifically for camp-07 (Candles & Home Fragrance, customcandle
packaging.com) using ONLY already-approved, zero-cost, ToS-compliant
sources (Overture Places' real `candle_store` category, OSM's authorized
`candles` tag) - explicitly NOT the Google Maps scraper actor requested
earlier (declined: ToS violation regardless of payment, plus it would
have required bypassing the title-tier B2B qualification gate, which was
also declined). Job-title/ICP/verification/suppression standards are
completely UNCHANGED - this script tries hard to reach a real count of 20
exportable leads by covering MUCH more geography, never by lowering the
qualification bar.

Reuses the exact same, already-tested, unmodified
leadgen.pipeline.run_campaign_deficit_driven_sourcing_cycle() and the same
real provider wiring every other script in this project uses. Uses the
SAME location-sourcing lock as the scheduled 08:00 task (refuses to run
concurrently with it, never bypasses it). Does NOT touch Task Scheduler,
does NOT modify config, does NOT mark any whole location "completed".

Run: python scripts/run_manual_candle_leads_20260908.py
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import scripts.run_location_sourcing_cycle as sourcing_wiring  # noqa: E402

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
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import finalize_interrupted_runs  # noqa: E402
from leadgen.pipeline import run_campaign_deficit_driven_sourcing_cycle  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

TARGET_CAMPAIGN_IDS = ["camp-07"]  # Candles & Home Fragrance ONLY - the user's real request
GOAL_EXPORTS = 20  # aspirational - never forced; a real shortfall is reported honestly

# Generous bounds - covering essentially the whole remaining, untried part
# of the 31-city pool, since real evidence today showed candle stores are
# a genuinely scarce category (0 qualifying found across LA/Houston/
# Dallas/Austin's Candles unit today). Still bounded, still a manual run,
# never unbounded.
MAX_UNITS_TOTAL = 30
MAX_LOCATIONS = 30
MAX_COMPANIES_PER_INDUSTRY = 6

_LOCK_PATH = sourcing_wiring._LOCK_PATH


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

    print(f"=== MANUAL candle_store (camp-07) sweep starting: {now_iso()} ===")
    print(f"Goal: {GOAL_EXPORTS}+ real, verified, exportable leads - never forced/fabricated if unreachable.")
    print(f"Bounds: max_units_total={MAX_UNITS_TOTAL} max_locations={MAX_LOCATIONS} max_companies_per_industry={MAX_COMPANIES_PER_INDUSTRY}")
    print("Sources: Overture Places (candle_store) + OSM (candles, authorized) only - NOT the Google Maps actor.")
    print("Does NOT modify Task Scheduler, does NOT trigger either scheduled task, does NOT mark any location 'completed'.")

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

    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"])
        print("Startup validation: valid")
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
    conn = connect(db_path)
    init_db(conn)
    repository.sync_campaigns(conn, all_campaigns)

    interrupted = finalize_interrupted_runs(conn)
    if interrupted:
        print(f"Finalized {len(interrupted)} previously-interrupted run(s): {interrupted}")

    camp07 = next(c for c in all_campaigns if c.campaign_id == "camp-07")
    exported_before = repository.count_current_exported_assignments_for_campaign(conn, "camp-07", since_iso=None)
    print(f"\ncamp-07 total real exported leads BEFORE this run: {exported_before}")

    target_campaigns = [camp07]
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
        campaigns=all_campaigns,  # full real campaign list - multi-campaign eligibility stays intact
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

    print(f"\n=== RESULT: status={result.status} ===")
    print(f"Locations visited: {result.locations_visited}")
    for u in result.units:
        print(f"  {u.location_label} / {u.industry!r}: outcome={u.outcome} discovered={u.discovered} exported={u.exported}")

    exported_after = repository.count_current_exported_assignments_for_campaign(conn, "camp-07", since_iso=None)
    print(f"\ncamp-07 total real exported leads AFTER this run: {exported_after}")
    print(f"Net new real exports this run: {exported_after - exported_before}")
    if exported_after < GOAL_EXPORTS:
        print(f"NOTE: goal of {GOAL_EXPORTS} was NOT reached ({exported_after} total) - reporting honestly, nothing fabricated.")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
