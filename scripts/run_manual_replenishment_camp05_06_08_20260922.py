"""ONE-TIME MANUAL replenishment for camp-05 (vape), camp-06 (tobacco), and
camp-08 (soap) — 2026-09-22, user request: "need replenishment for camp 8, 5
and 6 atleast 15 leads for each if hunter and abstract quota are exhausted
use the fallback chain use apify actor which ever suits best for this case".

Uses the SAME real Apify actor + per-campaign keyword config already in
config/campaigns.yaml (leadgen/sourcing/leadsfinder_keyword_source.py) as
the daily scheduled pass — the pipelinelabs/leads-finder Actor, the only
Apify actor configured for this kind of keyword+title search. Verification
goes through the SAME real chain the schedule uses (Hunter -> Abstract ->
EmailAwesome -> local); today Hunter and Abstract are both quota-exhausted
(confirmed via config/cost_policy.yaml's tracked pools), so EmailAwesome is
expected to do the real verifying — nothing special is done to force this,
the existing ChainedVerificationProvider already falls through automatically.

NOT a scheduled entrypoint. Does NOT touch leadsfinder_keyword_slices (the
schedule's own per-state exhaustion/signature bookkeeping) — this run drives
its own in-memory state-by-state walk instead, so tomorrow's scheduled cycle
is completely unaffected by what this run does today.

Real production finding (2026-09-17/21): the Actor's `customOffset` does not
drive pagination — it tracks its OWN per-account "saved search" cursor per
exact filter fingerprint (keywords + company names + buyer titles + state),
which:
  - auto-advances to NEW leads on every real (non-diagnostic) call with no
    extra flag needed, and
  - returns a self-describing diagnostic row ("end_of_saved_search") once
    that state's cursor has nothing further queued for today; a single
    resetProgress=true call restarts that SAME state's saved search from the
    top of its real match pool (countOnly-confirmed: hundreds to thousands
    of matches per campaign, not remotely exhausted).
This script, per campaign: walks US states in config/location_coverage.yaml
order; for each state, issues ONE resetProgress=true call, then keeps
issuing plain follow-up calls in that same state while it keeps returning
real leads; the moment a state reports exhausted, moves to the next state.
Stops once that campaign's net-new EXPORTED count reaches the target, or a
state/call cap is hit (both bounded, so a genuinely thin campaign fails
loudly with a clear per-state breakdown rather than looping forever).

Every pulled candidate goes through the COMPLETE, UNMODIFIED run_pipeline():
normalization -> suppression -> 2-pass dedup -> Phase-1 eligibility -> (no
enrichment needed, every field already present) -> post-enrichment dedup ->
email selection -> the real EMAIL VERIFICATION HARD GATE -> Phase-3
routing/ICP against ALL active campaigns (multi-campaign eligibility) ->
outreach selection -> prep -> final validation -> Google Sheets. Uses the
real GoogleSheetsWriter, its own run_id per call, and the same location-
sourcing lock every other real run in this project respects. Idempotent:
re-running never double-exports (export_key = campaign_id + lead_id).

Run: python scripts/run_manual_replenishment_camp05_06_08_20260922.py [--dry-run] [--target N]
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
from leadgen.campaigns.loader import (  # noqa: E402
    load_campaigns, load_cost_policy, load_data_policy, load_location_coverage_config, load_pipeline_config,
)
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.cost_policy import evaluate_provider  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.quota_policy import evaluate_provider_quota  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import finalize_interrupted_runs  # noqa: E402
from leadgen.pipeline import run_pipeline  # noqa: E402
from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource  # noqa: E402
from leadgen.sourcing.us_states import state_full_name  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

TARGET_CAMPAIGN_IDS = ["camp-05", "camp-06", "camp-08"]
BATCH_SIZE = 30
MAX_CALLS_PER_STATE = 4  # 1 reset + up to 3 follow-ups before moving on regardless
MAX_STATES_PER_CAMPAIGN = 8


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--target", type=int, default=15, help="net-new exported leads required per campaign (default 15)")
    parser.add_argument("--campaigns", type=str, default=None, help="comma-separated subset of camp-05,camp-06,camp-08 (default: all three)")
    parser.add_argument("--skip-states", type=int, default=0, help="skip this many states from the front of the walk order (resume past already-tried states)")
    parser.add_argument("--max-states", type=int, default=MAX_STATES_PER_CAMPAIGN, help="override MAX_STATES_PER_CAMPAIGN")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== ONE-TIME MANUAL REPLENISHMENT (camp-05, camp-06, camp-08) starting: {now_iso()} ===")
    print(f"target: >= {args.target} net-new exported leads per campaign")
    print("Manual run. Does NOT modify Task Scheduler, does NOT trigger either scheduled task,")
    print("does NOT touch leadsfinder_keyword_slices (the schedule's own per-state bookkeeping stays untouched).")

    config_dir = REPO_ROOT / "config"
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
        cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
        data_policy = load_data_policy(config_dir / "data_policy.yaml")
        location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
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

    target_ids = args.campaigns.split(",") if args.campaigns else TARGET_CAMPAIGN_IDS
    targets = [c for c in campaigns if c.campaign_id in target_ids]
    if len(targets) != len(target_ids):
        print(f"FATAL: expected campaigns {target_ids}, found {[c.campaign_id for c in targets]}")
        return 2
    for c in targets:
        if not c.leadsfinder_keywords or not (
            c.leadsfinder_keywords.company_keyword_includes or c.leadsfinder_keywords.company_name_includes
        ):
            print(f"FATAL: {c.campaign_id} has no leadsfinder_keywords configured")
            return 2

    if not leadgen_config.apify_api_token():
        print("FATAL: APIFY_API_TOKEN is not configured — cannot source real leads.")
        return 2

    states = [state_full_name(s.state) for s in location_config.states][args.skip_states:]
    print(f"state walk order, skipping first {args.skip_states} ({len(states)} states): {states}")

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"\nNOTE: the location-sourcing lock is held ({exc}) - a real production run is in progress. "
              "Refusing to start (not bypassing the lock). Try again once it is clear.")
        return 0

    try:
        return _main_locked(targets, campaigns, pipeline_config, cost_policy, data_policy, states, args.target, args.dry_run, args.max_states)
    finally:
        lock.release()


def _main_locked(targets, all_campaigns, pipeline_config, cost_policy, data_policy, states, target_count, dry_run, max_states) -> int:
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

    client = ApifyClient(leadgen_config.apify_api_token(), ApifyHttpTransport())
    runner = RealApifyRunner(client)
    refresh_apify_budget_pool(conn, client)
    pool = conn.execute(
        "SELECT used, limit_value FROM provider_quota_pools WHERE provider_key='apify' AND pool='monthly_usage_usd_x100'"
    ).fetchone()
    print(f"Apify budget pool: used={pool[0]} limit={pool[1]} (US-cents)" if pool else "Apify budget pool: unknown")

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
    for real_name in ("hunter_email_verifier", "abstract_api_email_verification"):
        decision = evaluate_provider(real_name, cost_policy)
        quota = evaluate_provider_quota(conn, real_name, cost_policy, min_remaining=1) if decision.allowed else None
        print(f"  {real_name}: cost_policy_allowed={decision.allowed} "
              f"quota_allowed={quota.allowed if quota else 'n/a'} ({quota.reason if quota else decision.reason})")

    provider_name = KeywordLeadsFinderSource.NAME
    results = {}

    for campaign in targets:
        kw = campaign.leadsfinder_keywords
        titles = sourcing_wiring._campaign_buyer_titles(campaign)
        exported_before = repository.count_current_exported_assignments_for_campaign(conn, campaign.campaign_id, since_iso=None)

        print(f"\n=== {campaign.campaign_id} ({kw.stamp_industry}) — cumulative exported BEFORE: {exported_before} ===")
        print(f"    keywords={kw.company_keyword_includes}")
        print(f"    names={kw.company_name_includes}")
        print(f"    buyer_titles={titles}")

        net_new = 0
        states_tried = 0
        for state in states:
            if net_new >= target_count or states_tried >= max_states:
                break
            states_tried += 1
            state_exhausted = False
            for call_idx in range(MAX_CALLS_PER_STATE):
                if net_new >= target_count or state_exhausted:
                    break
                decision = evaluate_provider(provider_name, cost_policy)
                if not decision.allowed:
                    print(f"  BLOCKED by cost policy ({decision.reason}) — stopping this campaign entirely")
                    state_exhausted = True
                    break
                quota = evaluate_provider_quota(conn, provider_name, cost_policy, min_remaining=min_pool_remaining)
                if not quota.allowed:
                    print(f"  Apify free-budget pool exhausted/unknown ({quota.reason}) — stopping this campaign entirely")
                    state_exhausted = True
                    break

                adapter = KeywordLeadsFinderSource(
                    runner, actor_id=actor_id, field_map=sourcing_wiring._KEYWORD_LEADS_FINDER_FIELD_MAP,
                    company_keyword_includes=kw.company_keyword_includes,
                    company_name_includes=kw.company_name_includes,
                    canonical_industry=kw.stamp_industry, campaign_id=campaign.campaign_id,
                    state=state, title_includes=titles, reset_progress=(call_idx == 0),
                    max_items=BATCH_SIZE, max_total_charge_usd=max_charge,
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
                counts = run.counts or {}
                exported_now = repository.count_current_exported_assignments_for_campaign(conn, campaign.campaign_id, since_iso=None)
                net_new = exported_now - exported_before

                print(f"  {state} call#{call_idx + 1} (reset={call_idx == 0}): actor_returned={adapter.items_returned} "
                      f"discovered={counts.get('discovered', 0)} duplicates={counts.get('duplicates', 0)} "
                      f"unmatched={counts.get('unmatched', 0)} run_id={run.run_id} "
                      f"-> cumulative exported: {exported_now} (net new so far: {net_new})"
                      f"{'  [state exhausted]' if adapter.slice_exhausted else ''}")

                if adapter.slice_exhausted:
                    state_exhausted = True

        results[campaign.campaign_id] = {
            "exported_before": exported_before,
            "exported_after": repository.count_current_exported_assignments_for_campaign(conn, campaign.campaign_id, since_iso=None),
            "states_tried": states_tried,
        }

    print("\n=== SUMMARY ===")
    all_met = True
    for campaign_id, r in results.items():
        net = r["exported_after"] - r["exported_before"]
        met = net >= target_count
        all_met = all_met and met
        print(f"  {campaign_id}: exported {r['exported_before']} -> {r['exported_after']} "
              f"(net new: {net}, target: {target_count}, {'MET' if met else 'NOT MET'}) "
              f"across {r['states_tried']} state(s)")

    print("\n=== Schedule's own leadsfinder_keyword_slices — confirming untouched by this run ===")
    for campaign_id in TARGET_CAMPAIGN_IDS:
        for row in repository.list_keyword_slices(conn, campaign_id):
            print(f"  {campaign_id} {row['state']}: status={row['status']} items_pulled={row['items_pulled']}")

    conn.close()
    return 0 if all_met else 1


if __name__ == "__main__":
    raise SystemExit(main())
