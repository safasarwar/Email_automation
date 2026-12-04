"""Continuation of run_manual_replenishment_camp05_camp08_20260915.py —
that run got camp-08 to its >=10 net-new target (11) but camp-05 stopped
at 8/10 after its 5-batch cap, having consumed offsets 60->210 in memory
(never persisted). This script picks up exactly where it left off:
starts at LOCAL offset 210 (NOT the still-untouched persisted schedule
pointer, which stays at 60), for camp-05 ONLY, closing the remaining gap.
Same rules: does not call advance_leadsfinder_keyword_offset(), same real
pipeline/verification chain, same run lock.

Run: python scripts/run_manual_replenishment_camp05_continuation_20260915.py
"""

from __future__ import annotations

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

CAMP_ID = "camp-05"
START_OFFSET = 210
BATCH_SIZE = 30
MAX_BATCHES = 3
TARGET_NET_NEW_REMAINING = 2


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== camp-05 replenishment CONTINUATION starting: {now_iso()} ===")
    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")
    campaign = next(c for c in campaigns if c.campaign_id == CAMP_ID)
    kw = campaign.leadsfinder_keywords

    token = leadgen_config.apify_api_token()
    if not token:
        print("FATAL: APIFY_API_TOKEN not configured")
        return 2

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: lock held ({exc}) - refusing to start.")
        return 0

    try:
        conn = connect(REPO_ROOT / "data" / "leadgen.db")
        init_db(conn)
        repository.sync_campaigns(conn, campaigns)
        interrupted = finalize_interrupted_runs(conn)
        if interrupted:
            print(f"Finalized {len(interrupted)} previously-interrupted run(s): {interrupted}")

        from leadgen.sourcing.apify_client import ApifyClient
        from leadgen.sourcing.apify_client import RequestsHttpTransport as ApifyHttpTransport
        from leadgen.sourcing.apify_client import refresh_apify_budget_pool
        from leadgen.sourcing.apify_company_discovery import RealApifyRunner
        import yaml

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

        provider_name = KeywordLeadsFinderSource.NAME
        exported_before = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
        print(f"camp-05 cumulative exported BEFORE this continuation: {exported_before}")

        local_offset = START_OFFSET
        net_new = 0
        batches_run = 0
        while batches_run < MAX_BATCHES and net_new < TARGET_NET_NEW_REMAINING:
            decision = evaluate_provider(provider_name, cost_policy)
            if not decision.allowed:
                print(f"BLOCKED by cost policy ({decision.reason}) - stopping")
                break
            quota = evaluate_provider_quota(conn, provider_name, cost_policy, min_remaining=min_pool_remaining)
            if not quota.allowed:
                print(f"Apify budget pool exhausted/unknown ({quota.reason}) - stopping")
                break

            adapter = KeywordLeadsFinderSource(
                runner, actor_id=actor_id, field_map=sourcing_wiring._KEYWORD_LEADS_FINDER_FIELD_MAP,
                company_keyword_includes=kw.company_keyword_includes,
                company_name_includes=kw.company_name_includes,
                canonical_industry=kw.stamp_industry, campaign_id=CAMP_ID,
                offset=local_offset, max_items=BATCH_SIZE, max_total_charge_usd=max_charge,
            )
            run = run_pipeline(
                conn, source_adapters=[adapter], campaigns=campaigns,
                pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
                enrichment_provider_name="no_real_enrichment_provider_configured",
                enrichment_provider=sourcing_wiring._NotConfiguredEnrichmentProvider(),
                verification_provider_name=verification_provider_name,
                verification_provider=verification_provider,
                verification_status_mapping=verification_status_mapping,
                content_store=sourcing_wiring._EmptyContentStore(), sheet_writer=sheet_writer, dry_run=False,
            )
            counts = run.counts or {}
            exported_now = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
            net_new = exported_now - exported_before
            print(f"  batch {batches_run + 1}: offset={local_offset} actor_returned={adapter.items_returned} "
                  f"discovered={counts.get('discovered', 0)} duplicates={counts.get('duplicates', 0)} "
                  f"unmatched={counts.get('unmatched', 0)} run_id={run.run_id} "
                  f"-> cumulative exported now: {exported_now} (net new so far: {net_new})")

            if adapter.items_returned == 0:
                print("  Actor returned 0 items - no more results, stopping.")
                batches_run += 1
                break
            local_offset += adapter.items_returned
            batches_run += 1

        exported_after = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
        print(f"\ncamp-05 cumulative exported: {exported_before} -> {exported_after} (net new this continuation: {exported_after - exported_before})")
        offset = repository.get_leadsfinder_keyword_offset(conn, CAMP_ID)
        print(f"camp-05 leadsfinder_keyword_progress offset (schedule's own pointer): {offset} - untouched")
        conn.close()
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
