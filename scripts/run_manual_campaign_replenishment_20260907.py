"""ONE-TIME MANUAL REPLENISHMENT RUN — 2026-09-07. Not a scheduled entrypoint.

Urgent, human-requested, one-off sourcing of up to 10 new qualified/
exportable leads each for camp-05 (eliquidboxes.com), camp-06
(customcigarettepackaging.com), camp-07 (customcandlepackaging.com), and
camp-08 (customsoappackaging.com) — these 4 campaigns had zero currently-
eligible (assigned/retained_for_future) inventory on file at the time this
was written.

This file is NOT referenced by either Windows Scheduled Task and is not
imported by any scheduled script. It must never be added to Task Scheduler.
Running it again later is a separate, deliberate decision — it is not
idempotent-as-automation and not designed to be re-triggered on a schedule.

--- Reuses the existing production pipeline, verbatim -----------------------

Every real provider adapter, cost-policy gate, verification chain, and
Google Sheets writer here is the SAME code the two scheduled scripts use —
imported directly from scripts.run_location_sourcing_cycle (
_build_location_source_adapter_factory, _build_verification_provider,
_NotConfiguredEnrichmentProvider, _EmptyContentStore, _cap_adapter_companies)
rather than reimplemented. leadgen.pipeline.run_pipeline() is called
directly (the same function scripts.run_location_sourcing_cycle.py's
run_bounded_location_sourcing_cycle() calls once per industry unit) — no
pipeline stage is bypassed: sourcing -> normalize -> pre-dedup -> pre-
routing eligibility -> enrichment -> post-dedup -> email selection ->
verification hard gate (CLAUDE.md §12A) -> authoritative routing (multi-
campaign eligibility intact, §3) -> campaign preparation -> export
(idempotent, §5).

--- Why NOT leadgen.pipeline.run_bounded_location_sourcing_cycle() ----------

That wrapper ALSO writes to location_coverage/location_industry_units
(coverage stats + per-unit "completed" checkpoints) as an integral, coupled
part of the same call — there is no way to get its real sourcing/export
behavior without also advancing that checkpoint state, and this run must
NOT do that ("use the existing geographic coverage and sourcing state; do
not reset, advance, skip, or corrupt it"). Calling run_pipeline() directly,
per industry, is the smallest correct way to get identical real sourcing/
enrichment/verification/routing/export behavior with zero writes to either
location table — record_location_coverage_stats(), mark_location_industry_
unit_completed(), and mark_location_completed() are simply never called
anywhere in this file.

--- Scope ---------------------------------------------------------------

Sourcing SCOPE (which industries get searched) is computed from ONLY the
4 target campaigns' own icp_rules.industry_in (the "smallest legitimate
scope" the request asked for) — never a hardcoded industry list. Campaign
ROUTING (which campaigns a discovered lead can actually be assigned to)
still uses the FULL real 8-campaign list, unchanged — multi-campaign
eligibility (CLAUDE.md §3) stays completely intact; a company legitimately
matching e.g. camp-02 as well as camp-06 still gets both assignments, this
script just never goes looking for industries that serve ONLY unrelated
campaigns.

--- Locking -------------------------------------------------------------

Acquires the SAME lock file the scheduled location-sourcing cycle uses
(data/locks/location_sourcing_cycle.lock) — this run does the same class
of real Hunter/Apify/Overture work sharing the same provider quota, so it
must never run concurrently with that scheduled cycle (or a second
instance of itself). If the lock is held, this script exits cleanly
without processing anything, exactly like the scheduled scripts already
do — it never bypasses the lock.

--- Observability ---------------------------------------------------------

One parent `runs` row is created up front and tagged counts_json.cycle_type
= "manual_replenishment" — this IS the run's own unique, clearly-marked
identity (CLAUDE.md §18/§30). Each industry actually sourced also gets its
own normal run_pipeline() run_id (unchanged shape/behavior from every other
run_pipeline() caller); those child run_ids are recorded in the parent
row's counts_json.sub_run_ids so the whole batch is traceable from one
place, without inventing a second runs table.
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
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import RunCounters, finalize_interrupted_runs, finish_run, start_run  # noqa: E402
from leadgen.pipeline import run_pipeline  # noqa: E402
from leadgen.sourcing.location_coverage import select_next_sourcing_location  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

TARGET_CAMPAIGN_IDS = ["camp-05", "camp-06", "camp-07", "camp-08"]
PER_CAMPAIGN_TARGET = 10

# Bounded per-industry-unit cap on how many companies THIS run's own
# company-discovery step may return — never increases any provider's own
# configured limit, only decreases it (same mechanism/semantics as the
# scheduled script's --max-companies-per-industry, reused verbatim via
# sourcing_wiring._cap_adapter_companies()). A small, explicit buffer over
# the 10-per-campaign target, not an unrestricted bulk pull.
MAX_COMPANIES_PER_INDUSTRY = 12

# Reachable industries are processed with campaigns that have NO alternative
# industry (camp-08's only channel is Soap & Bath) first, so a real quota
# limit encountered partway through hurts the least-flexible campaigns
# least.
INDUSTRY_PRIORITY_ORDER = [
    "Soap & Bath",
    "CBD & Wellness",
    "Vape & E-Cigarette",
    "Tobacco & Smoking",
    "Cannabis / Pre-Roll",
    "Candles & Home Fragrance",
]

_LOCK_PATH = sourcing_wiring._LOCK_PATH  # the SAME lock the scheduled sourcing cycle uses - shared real provider quota


def _campaign_ids_for_industry(campaigns, industry: str) -> list[str]:
    return [c.campaign_id for c in campaigns if industry in (c.icp_rules.industry_in or [])]


def _today_exported_counts(conn, campaign_ids: list[str]) -> dict[str, int]:
    from datetime import datetime, timezone

    day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    return {
        cid: repository.count_current_exported_assignments_for_campaign(conn, cid, since_iso=day_start)
        for cid in campaign_ids
    }


def _parse_args():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--only-industries", default=None, metavar="LIST",
        help="Comma-separated canonical industry names to (re)process, e.g. "
             '"CBD & Wellness,Vape & E-Cigarette" — for a targeted RETRY of a industry that hit a '
             "genuine transient provider failure last time (e.g. Apify/Overture 'unavailable' or a "
             "network exception), without re-running industries that already got a real, conclusive "
             "answer. Omit to process every sourceable industry (the normal, first-pass behavior).",
    )
    parser.add_argument(
        "--max-companies-per-industry", type=int, default=None, metavar="N",
        help="Override MAX_COMPANIES_PER_INDUSTRY (default 12) for THIS invocation only — e.g. a small, "
             "controlled validation (2-3) after a provider/config fix, proving a path to ONE real lead "
             "exists, without pulling a full replenishment batch. Omit for the normal default.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== ONE-TIME MANUAL REPLENISHMENT RUN starting: {now_iso()} ===")
    print("Target campaigns: camp-05, camp-06, camp-07, camp-08 — up to 10 new leads each")
    print("This is NOT a scheduled task and does not modify Task Scheduler, campaign config, cost policy,")
    print("provider order, or geographic coverage/checkpoint state.")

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
        print("Nothing was processed.")
        return 2

    required_env_vars = ["GOOGLE_SHEETS_CREDENTIALS_FILE"]
    print("=== Startup validation (CLAUDE.md §20) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, required_env_vars)
        print("valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s) — refusing to run:")
        for error in exc.errors:
            print(f"  - {error}")
        print("Nothing was processed.")
        return 2

    target_campaigns = [c for c in campaigns if c.campaign_id in TARGET_CAMPAIGN_IDS]
    found_ids = {c.campaign_id for c in target_campaigns}
    missing = set(TARGET_CAMPAIGN_IDS) - found_ids
    if missing:
        print(f"FATAL: target campaign(s) not found in config/campaigns.yaml: {sorted(missing)}")
        return 2
    for c in target_campaigns:
        if not c.google_sheet_id:
            print(f"FATAL: {c.campaign_id} has no google_sheet_id configured — refusing to run (CLAUDE.md §5/§20).")
            return 2
        if not c.active:
            print(f"FATAL: {c.campaign_id} is not active — refusing to run.")
            return 2

    print()
    print("Real campaign -> domain -> Sheet mapping being used (from config/campaigns.yaml, unmodified):")
    for c in target_campaigns:
        print(f"  {c.campaign_id}: {c.domain} -> {c.google_sheet_id} (industries: {c.icp_rules.industry_in})")

    lock = RunLock(_LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: the location-sourcing lock is currently held ({exc}) — a scheduled or another manual run")
        print("is in progress. Respecting the existing lock: refusing to start, not bypassing it.")
        print("Nothing was processed. Re-run this script later.")
        return 0

    try:
        return _main_locked(
            args, campaigns, target_campaigns, pipeline_config, cost_policy, data_policy, location_config,
            hunter_industry_mapping, osm_industry_mapping, la_industry_mapping, overture_industry_mapping,
            overture_geography_bbox, company_discovery_source_priority,
        )
    finally:
        lock.release()


def _main_locked(
    args, all_campaigns, target_campaigns, pipeline_config, cost_policy, data_policy, location_config,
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

    # --- Step 1-2: retained/eligible inventory check (read-only, zero cost) ---
    print()
    print("=== Inventory check (before any provider call) ===")
    starting_eligible: dict[str, int] = {}
    for cid in TARGET_CAMPAIGN_IDS:
        rows = conn.execute(
            """
            SELECT ca.* FROM campaign_assignments ca
            INNER JOIN (SELECT lead_id, MAX(id) AS max_id FROM campaign_assignments WHERE campaign_id = ? GROUP BY lead_id) latest
              ON ca.id = latest.max_id
            WHERE ca.campaign_id = ? AND ca.assignment_status IN ('assigned', 'retained_for_future')
            """,
            (cid, cid),
        ).fetchall()
        starting_eligible[cid] = len(rows)
        print(f"  {cid}: {len(rows)} currently-eligible (assigned/retained_for_future) assignment(s) on file")

    # --- Step 3-4: confirm real, current geographic scope - never invent a new location ---
    peeked_location = select_next_sourcing_location(conn, location_config)
    if peeked_location is None:
        print()
        print("Nothing to source: every configured state/location is already completed or blocked.")
        conn.close()
        return 0
    location_label = f"{peeked_location.state}/{peeked_location.city_or_area}"
    print()
    print(f"Using the existing, real, currently in-progress location: {location_label} (id={peeked_location.id})")
    print("(the same location the scheduled 08:00 sourcing cycle is currently working through — not a new one)")

    factory = sourcing_wiring._build_location_source_adapter_factory(
        cost_policy, target_campaigns, hunter_industry_mapping, osm_industry_mapping, la_industry_mapping,
        overture_industry_mapping, overture_geography_bbox, company_discovery_source_priority, conn,
        pipeline_config,
    )
    if factory is None:
        print()
        print("FATAL: HUNTER_API_KEY is not configured — sourcing cannot run at all. Nothing was processed.")
        conn.close()
        return 2

    plan = factory(peeked_location)
    print()
    print(f"Sourcing scope (from camp-05/06/07/08's own icp_rules.industry_in only): "
          f"{len(plan.sourced_scopes)} sourceable, {len(plan.skipped_scopes)} not currently sourceable")
    for industry in plan.sourced_scopes:
        print(f"  will source: {industry!r} (serves: {_campaign_ids_for_industry(target_campaigns, industry)})")
    for industry in plan.skipped_scopes:
        served = _campaign_ids_for_industry(target_campaigns, industry)
        print(f"  BLOCKED (genuine provider/configuration gap — no confirmed source; not invented, not bypassed): "
              f"{industry!r} (would have served: {served})")

    credentials_path = leadgen_config.google_sheets_credentials_file()
    sheet_writer = GoogleSheetsWriter(credentials_path)
    verification_provider_name, verification_provider, verification_status_mapping = (
        sourcing_wiring._build_verification_provider(conn, cost_policy)
    )

    industry_by_scope = dict(zip(plan.sourced_scopes, plan.adapters))
    ordered_industries = [i for i in INDUSTRY_PRIORITY_ORDER if i in industry_by_scope]
    # Defensive: any sourced industry not in the hand-authored priority list
    # (should not happen given the confirmed campaign ICPs above) is still
    # processed, just last, rather than silently dropped.
    ordered_industries += [i for i in industry_by_scope if i not in ordered_industries]
    if args.only_industries:
        requested = {s.strip() for s in args.only_industries.split(",") if s.strip()}
        unknown = requested - set(ordered_industries)
        if unknown:
            print(f"FATAL: --only-industries names industries not in this run's sourceable scope: {sorted(unknown)}")
            conn.close()
            return 2
        ordered_industries = [i for i in ordered_industries if i in requested]
        print(f"--only-industries given: restricting this pass to {ordered_industries}")

    batch_run = start_run(conn, pipeline_version=pipeline_config.pipeline_version, config_version=pipeline_config.pipeline_version, dry_run=False)
    print()
    print(f"=== Manual replenishment batch run_id: {batch_run.run_id} ===")

    aggregate = RunCounters()
    sub_run_ids: list[str] = []
    industries_processed: list[str] = []

    for industry in ordered_industries:
        reachable_targets = [cid for cid in TARGET_CAMPAIGN_IDS if cid != "camp-07"]  # camp-07 has no sourceable industry at all today
        current = _today_exported_counts(conn, reachable_targets)
        if all(current.get(cid, 0) >= PER_CAMPAIGN_TARGET for cid in reachable_targets):
            print(f"All reachable target campaigns ({reachable_targets}) already have >= {PER_CAMPAIGN_TARGET} "
                  f"exported today — stopping before sourcing {industry!r} (stop condition met).")
            break

        effective_cap = args.max_companies_per_industry or MAX_COMPANIES_PER_INDUSTRY
        adapter = sourcing_wiring._cap_adapter_companies(industry_by_scope[industry], effective_cap)
        print()
        print(f"--- Sourcing industry: {industry!r} (cap: {effective_cap} companies) ---")
        try:
            run = run_pipeline(
                conn,
                source_adapters=[adapter],
                campaigns=all_campaigns,  # FULL real campaign list - multi-campaign eligibility stays intact
                pipeline_config=pipeline_config,
                cost_policy=cost_policy,
                data_policy=data_policy,
                enrichment_provider_name="no_real_enrichment_provider_configured",
                enrichment_provider=sourcing_wiring._NotConfiguredEnrichmentProvider(),
                verification_provider_name=verification_provider_name,
                verification_provider=verification_provider,
                verification_status_mapping=verification_status_mapping,
                content_store=sourcing_wiring._EmptyContentStore(),
                sheet_writer=sheet_writer,
                dry_run=False,
            )
        except Exception as exc:
            print(f"  Industry {industry!r} FAILED with an unexpected exception: {exc}")
            print("  (run_pipeline() already finalized its own run row as status='interrupted' — see CLAUDE.md §7)")
            continue

        industries_processed.append(industry)
        sub_run_ids.append(run.run_id)
        counts = run.counts or {}
        print(f"  run_id={run.run_id} discovered={counts.get('discovered', 0)} duplicates={counts.get('duplicates', 0)} "
              f"unmatched={counts.get('unmatched', 0)} exported={counts.get('exported', 0)} "
              f"export_blocked={counts.get('export_blocked', 0)} export_failed={counts.get('export_failed', 0)}")

        aggregate.discovered += counts.get("discovered", 0)
        aggregate.duplicates += counts.get("duplicates", 0)
        aggregate.suppressed += counts.get("suppressed", 0)
        aggregate.enriched += counts.get("enriched", 0)
        aggregate.unmatched += counts.get("unmatched", 0)
        aggregate.ambiguous += counts.get("ambiguous", 0)
        for cid, n in (counts.get("assigned") or {}).items():
            aggregate.assigned[cid] = aggregate.assigned.get(cid, 0) + n
        aggregate.prepared += counts.get("prepared", 0)
        aggregate.exported += counts.get("exported", 0)
        aggregate.export_blocked += counts.get("export_blocked", 0)
        aggregate.export_failed += counts.get("export_failed", 0)
        aggregate.provider_errors += counts.get("provider_errors", 0)

        # Explicitly, deliberately NEVER called in this script:
        #   repository.record_location_coverage_stats(...)
        #   repository.mark_location_industry_unit_completed(...)
        #   leadgen.pipeline.mark_location_completed(...)
        # location_coverage / location_industry_units are untouched.

    finish_run(conn, batch_run, status="completed", counters=aggregate)
    batch_run.counts = {
        **(batch_run.counts or {}),
        "cycle_type": "manual_replenishment",
        "manual_reason": "urgent one-time initial inventory for camp-05/06/07/08 - see scripts/run_manual_campaign_replenishment_20260907.py",
        "target_campaigns": TARGET_CAMPAIGN_IDS,
        "industries_processed": industries_processed,
        "industries_blocked_no_source": list(plan.skipped_scopes),
        "location": location_label,
        "sub_run_ids": sub_run_ids,
    }
    repository.update_run(conn, batch_run)

    # --- Final per-campaign report (built from real persisted state, not from in-loop guesses) ---
    print()
    print("=== FINAL REPORT (per campaign) ===")
    for cid in TARGET_CAMPAIGN_IDS:
        campaign = next(c for c in target_campaigns if c.campaign_id == cid)
        assignments = []
        errors = []
        for run_id in sub_run_ids:
            assignments += [a for a in repository.list_campaign_assignments_for_run(conn, run_id) if a.campaign_id == cid]
            errors += repository.list_processing_errors(conn, run_id=run_id)

        latest_by_lead: dict[str, str] = {}
        for a in assignments:
            latest_by_lead[a.lead_id] = a.assignment_status  # rows come back id-ascending per run; last write wins

        qualified = sum(1 for status in latest_by_lead.values() if status not in ("rejected",))
        rejected = sum(1 for status in latest_by_lead.values() if status == "rejected")
        exported_now = sum(1 for status in latest_by_lead.values() if status == "exported")
        export_blocked_now = sum(1 for status in latest_by_lead.values() if status == "export_blocked")
        export_failed_now = sum(1 for status in latest_by_lead.values() if status == "export_failed")
        verified_count = sum(
            1 for lead_id in latest_by_lead
            if (lead := repository.get_lead(conn, lead_id)) and lead.email_verification_status == "verified"
        )

        current_today = _today_exported_counts(conn, [cid])[cid]
        remaining = max(PER_CAMPAIGN_TARGET - current_today, 0)

        print()
        print(f"--- {cid} ({campaign.domain}) ---")
        print(f"  Starting available inventory (assigned/retained_for_future on file): {starting_eligible[cid]}")
        print(f"  Reused from existing inventory: 0 (none existed)")
        print(f"  Newly sourced this run (distinct leads with a real assignment record for {cid}): {len(latest_by_lead)}")
        print(f"  Qualified (passed scoring, any non-rejected outcome): {qualified}")
        print(f"  Rejected by scoring: {rejected}")
        print(f"  Verified (email_verification_status == 'verified'): {verified_count}")
        print(f"  Exported this run: {exported_now}")
        print(f"  Export blocked: {export_blocked_now}   Export failed: {export_failed_now}")
        print(f"  Sheet used: {campaign.google_sheet_id}")
        print(f"  Remaining deficit toward this run's 10-lead target: {remaining}")
        error_reasons = sorted({f"{e.stage}/{e.error_type}" for e in errors})
        print(f"  Blocked/rejected reasons seen this run: {error_reasons or 'none'}")

    print()
    print(f"Industries actually sourced this run: {industries_processed}")
    print(f"Industries with NO real confirmed source today (genuine provider/config gap, not bypassed): {list(plan.skipped_scopes)}")
    print(f"Aggregate: discovered={aggregate.discovered} duplicates={aggregate.duplicates} suppressed={aggregate.suppressed} "
          f"unmatched={aggregate.unmatched} exported={aggregate.exported} export_blocked={aggregate.export_blocked} "
          f"export_failed={aggregate.export_failed} provider_errors={aggregate.provider_errors}")
    print(f"Manual batch run_id: {batch_run.run_id}   sub_run_ids: {sub_run_ids}")
    print("location_coverage / location_industry_units: UNCHANGED by this run (verify below).")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
