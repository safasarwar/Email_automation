"""ONE-TIME MANUAL replenishment for camp-05 (eliquidboxes.com) and camp-08
(customsoappackaging.com) — 2026-09-15, user request: "replenishment for
camp 8 and camp 5 atleast 10 leads each ... should not effect the schedule
run for these camps".

NOT a scheduled entrypoint, NOT wired into the automated pipeline. Uses the
SAME real Apify actor + SAME per-campaign keyword config already in
config/campaigns.yaml (leadgen/sourcing/leadsfinder_keyword_source.py) —
the identical method the daily 08:00 keyword-leads-finder pass already
uses for these two campaigns — but:

  - reads each campaign's persisted leadsfinder_keyword_progress offset
    ONCE (camp-05=60, camp-08=45 as of today's completed 08:00 run) and
    pages forward from there PURELY IN MEMORY across however many batches
    this script itself issues;
  - NEVER calls repository.advance_leadsfinder_keyword_offset() — the
    schedule's own persisted pointer for both campaigns is left completely
    untouched, so tomorrow's 08:00 cycle resumes exactly where it already
    was, unaffected by this run.

Every pulled lead still goes through the COMPLETE, UNMODIFIED
run_pipeline(): normalization -> suppression -> 2-pass dedup -> Phase-1
eligibility -> (no enrichment needed) -> post-enrichment dedup -> email
selection -> the real EMAIL VERIFICATION HARD GATE (Hunter -> Abstract ->
EmailAwesome -> local) -> Phase-3 routing/ICP against ALL active campaigns
(multi-campaign eligibility) -> outreach selection -> prep -> final
validation -> Google Sheets. No manual relevance pre-screen this time
(unlike the 2026-09-11 soap CSV/offset script) — the Actor's own keyword/
company-name filters plus the full ICP title-tier scoring already do that
job automatically, exactly as the scheduled cycle relies on them to.

Loops in batches of 30 per campaign (small enough to stay well inside the
per-call max_total_charge_usd cap, large enough that ICP-title attrition
still nets a real batch of exports) until that campaign's NET NEW exported
count reaches >= 10, or 5 batches (150 pulled) are exhausted, or the Actor
returns an empty batch (no more results for that keyword set at all).

Uses the real GoogleSheetsWriter, the real verification chain, its own
run_id per batch, and the SAME location-sourcing lock every other real run
in this project respects. Idempotent: re-running never double-exports
(export_key = campaign_id + lead_id).

Run: python scripts/run_manual_replenishment_camp05_camp08_20260915.py [--dry-run] [--target N]
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import scripts.run_location_sourcing_cycle as sourcing_wiring  # noqa: E402

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config  # noqa: E402
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.cost_policy import evaluate_provider  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.quota_policy import evaluate_provider_quota  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import finalize_interrupted_runs  # noqa: E402
from leadgen.pipeline import run_pipeline  # noqa: E402
from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

TARGET_CAMPAIGN_IDS = ["camp-05", "camp-08"]
BATCH_SIZE = 30
MAX_BATCHES_PER_CAMPAIGN = 5


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--target", type=int, default=10, help="net-new exported leads required per campaign (default 10)")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== ONE-TIME MANUAL REPLENISHMENT (camp-05, camp-08) starting: {now_iso()} ===")
    print(f"target: >= {args.target} net-new exported leads per campaign")
    print("Manual run. Does NOT modify Task Scheduler, does NOT trigger either scheduled task,")
    print("does NOT touch leadsfinder_keyword_progress (the schedule's own daily offsets stay untouched).")

    config_dir = REPO_ROOT / "config"
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
        cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
        data_policy = load_data_policy(config_dir / "data_policy.yaml")
    except Exception as exc:
        print(f"FATAL: could not load configuration: {exc}")
        return 2

    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"])
        print("Startup validation: valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s):")
        for e in exc.errors:
            print(f"  - {e}")
        return 2

    targets = [c for c in campaigns if c.campaign_id in TARGET_CAMPAIGN_IDS]
    if len(targets) != len(TARGET_CAMPAIGN_IDS):
        print(f"FATAL: expected campaigns {TARGET_CAMPAIGN_IDS}, found {[c.campaign_id for c in targets]}")
        return 2
    for c in targets:
        if not c.leadsfinder_keywords or not (
            c.leadsfinder_keywords.company_keyword_includes or c.leadsfinder_keywords.company_name_includes
        ):
            print(f"FATAL: {c.campaign_id} has no leadsfinder_keywords configured")
            return 2

    token = leadgen_config.apify_api_token()
    if not token:
        print("FATAL: APIFY_API_TOKEN is not configured — cannot source real leads.")
        return 2

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"\nNOTE: the location-sourcing lock is held ({exc}) - a real production run is in progress. "
              "Refusing to start (not bypassing the lock). Try again once it is clear.")
        return 0

    try:
        return _main_locked(targets, campaigns, pipeline_config, cost_policy, data_policy, token, args.target, args.dry_run)
    finally:
        lock.release()


def _main_locked(targets, all_campaigns, pipeline_config, cost_policy, data_policy, token, target_count, dry_run) -> int:
    import yaml

    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    repository.sync_campaigns(conn, all_campaigns)

    interrupted = finalize_interrupted_runs(conn)
    if interrupted:
        print(f"\nFinalized {len(interrupted)} previously-interrupted run(s): {interrupted}")

    from leadgen.sourcing.apify_client import ApifyClient
    from leadgen.sourcing.apify_client import RequestsHttpTransport as ApifyHttpTransport
    from leadgen.sourcing.apify_client import refresh_apify_budget_pool
    from leadgen.sourcing.apify_company_discovery import RealApifyRunner

    client = ApifyClient(token, ApifyHttpTransport())
    runner = RealApifyRunner(client)
    refresh_apify_budget_pool(conn, client)

    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actor_cfg = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]
    actor_id = actor_cfg["actor_id"]
    max_charge = float(actor_cfg.get("max_total_charge_usd", 1.0))
    min_pool_remaining = max(1, math.ceil(BATCH_SIZE * 0.15))

    credentials_path = leadgen_config.google_sheets_credentials_file()
    sheet_writer = GoogleSheetsWriter(credentials_path)
    verification_provider_name, verification_provider, verification_status_mapping = (
        sourcing_wiring._build_verification_provider(conn, cost_policy)
    )
    print(f"Verification provider chain: {verification_provider_name}")

    provider_name = KeywordLeadsFinderSource.NAME
    results = {}

    for campaign in targets:
        kw = campaign.leadsfinder_keywords
        persisted_offset = repository.get_leadsfinder_keyword_offset(conn, campaign.campaign_id)
        local_offset = persisted_offset
        exported_before = repository.count_current_exported_assignments_for_campaign(conn, campaign.campaign_id, since_iso=None)

        print(f"\n=== {campaign.campaign_id} ({kw.stamp_industry}) — starting offset {persisted_offset} "
              f"(schedule's own pointer, will NOT be advanced) ===")
        print(f"cumulative exported BEFORE: {exported_before}")

        batches_run = 0
        net_new = 0
        run_ids = []
        while batches_run < MAX_BATCHES_PER_CAMPAIGN and net_new < target_count:
            decision = evaluate_provider(provider_name, cost_policy)
            if not decision.allowed:
                print(f"  BLOCKED by cost policy ({decision.reason}) — stopping this campaign")
                break
            quota = evaluate_provider_quota(conn, provider_name, cost_policy, min_remaining=min_pool_remaining)
            if not quota.allowed:
                print(f"  Apify free-budget pool exhausted/unknown ({quota.reason}) — stopping this campaign")
                break

            adapter = KeywordLeadsFinderSource(
                runner, actor_id=actor_id, field_map=sourcing_wiring._KEYWORD_LEADS_FINDER_FIELD_MAP,
                company_keyword_includes=kw.company_keyword_includes,
                company_name_includes=kw.company_name_includes,
                canonical_industry=kw.stamp_industry, campaign_id=campaign.campaign_id,
                offset=local_offset, max_items=BATCH_SIZE, max_total_charge_usd=max_charge,
            )
            run = run_pipeline(
                conn, source_adapters=[adapter],
                campaigns=all_campaigns,  # FULL list - multi-campaign eligibility (CLAUDE.md §3)
                pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
                enrichment_provider_name="no_real_enrichment_provider_configured",
                enrichment_provider=sourcing_wiring._NotConfiguredEnrichmentProvider(),
                verification_provider_name=verification_provider_name,
                verification_provider=verification_provider,
                verification_status_mapping=verification_status_mapping,
                content_store=sourcing_wiring._EmptyContentStore(), sheet_writer=sheet_writer, dry_run=dry_run,
            )
            run_ids.append(run.run_id)
            counts = run.counts or {}
            exported_now = repository.count_current_exported_assignments_for_campaign(conn, campaign.campaign_id, since_iso=None)
            net_new = exported_now - exported_before

            print(f"  batch {batches_run + 1}: offset={local_offset} actor_returned={adapter.items_returned} "
                  f"discovered={counts.get('discovered', 0)} duplicates={counts.get('duplicates', 0)} "
                  f"unmatched={counts.get('unmatched', 0)} run_id={run.run_id} "
                  f"-> {campaign.campaign_id} cumulative exported now: {exported_now} (net new so far: {net_new})")

            if adapter.items_returned == 0:
                print("  Actor returned 0 items at this offset — no more results for this keyword set, stopping.")
                batches_run += 1
                break

            local_offset += adapter.items_returned
            batches_run += 1

        results[campaign.campaign_id] = {
            "exported_before": exported_before,
            "exported_after": repository.count_current_exported_assignments_for_campaign(conn, campaign.campaign_id, since_iso=None),
            "batches_run": batches_run,
            "run_ids": run_ids,
        }

    print("\n=== SUMMARY ===")
    all_met = True
    for campaign_id, r in results.items():
        net = r["exported_after"] - r["exported_before"]
        met = net >= target_count
        all_met = all_met and met
        print(f"  {campaign_id}: exported {r['exported_before']} -> {r['exported_after']} "
              f"(net new: {net}, target: {target_count}, {'MET' if met else 'NOT MET'}) "
              f"across {r['batches_run']} batch(es)")

    print("\n=== Schedule's own leadsfinder_keyword_progress offsets — confirming untouched ===")
    for campaign_id in TARGET_CAMPAIGN_IDS:
        offset = repository.get_leadsfinder_keyword_offset(conn, campaign_id)
        print(f"  {campaign_id}: {offset}")

    conn.close()
    return 0 if all_met else 1


if __name__ == "__main__":
    raise SystemExit(main())
