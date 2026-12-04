"""2026-11-06 client-approved COMPLIANT supply test for camp-05..08 - hard cap
$1.00 for all paid calls together.

Why: keyword searches return mostly the wrong kind of business (lounges, gun
clubs, printers ...), ~3% of results qualify. Google Maps actors stay rejected
(Maps Terms of Service - see leadgen/sourcing/apify_company_discovery.py).
Instead, filter for real product businesses BEFORE paying for contacts:

  1. --discover (FREE): Overture Places (open data, already approved and used
     by the daily location walk) - businesses in each campaign's categories
     (config/overture_industry_mapping.yaml; camp-08 has no Overture soap
     category, so the closest REAL category values seen in release
     2026-10-21.0 are used, see SOAP_TEST_CATEGORIES) across the configured
     metros, keeping only those with their own website, not already in the
     database (global domain exclusion) and not a hosting/social platform.
     Each website is read once by the existing free, robots.txt-respecting
     homepage classifier (retry/backoff policy unchanged); only "relevant"
     (industry products + a product/shop signal + no service evidence) is kept.
  2. --execute (PAID, capped): the existing leads-finder Actor searches for
     contacts ONLY at those vetted domains (companyDomainIncludes, strict),
     ~10 domains per call, no title list, irrelevant functions excluded.
     Every call goes through the existing machinery of
     scripts/run_replenishment_batch_20261028.py execute_group(): the
     BudgetGuardedApifyRunner (per-call $0.05, per-workflow, daily caps),
     the ledger, settled-cost reconciliation, a settlement re-check before
     every call, the batch cap, a stop on any result outside the requested
     domains or at an excluded domain, and the production pipeline (dedup,
     suppression, verification hard gate, business evidence, routing) with
     the real Sheets writer - only a lead passing EVERYTHING is exported.
  3. --report: per campaign - domains found / checked / relevant, paid calls,
     actual cost, contacts, verified, qualified, exported, cost per qualified.

Never runs inside the scheduled job's window or while a production lock is
held; holds both production locks while it works.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import scripts.run_replenishment_batch_20261028 as batch  # noqa: E402
from leadgen.common.apify_paid_budget import project_planned_run  # noqa: E402
from leadgen.common.run_lock import RunLock  # noqa: E402
from leadgen.sourcing.domain_exclusion import normalize_exclusion_domain  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
TEST_DB = REPO_ROOT / "data" / "overture_contact_test_20261106.db"
REPORT_PATH = REPO_ROOT / "Docs" / "sourcing" / "overture_contact_test_20261106.md"
CAMPAIGN_ORDER = ("camp-07", "camp-08", "camp-06", "camp-05")  # largest daily targets first
BATCH_KEY = "overture_20261106"
CAP_USD = 1.00
CHUNK_SIZE = 10  # vetted domains per paid call
MAX_CALLS_PER_CAMPAIGN = 5  # = the per-workflow run limit; one workflow per campaign
RELEVANT_TARGET = CHUNK_SIZE * MAX_CALLS_PER_CAMPAIGN  # enough vetted domains for every allowed call
MAX_CHECKS_PER_CAMPAIGN = 250  # homepage reads per campaign (free, but bounded)
OVERTURE_ROWS_PER_METRO = 3000
# Overture release 2026-10-21.0 has no soap category; these are the closest
# real values observed (bounded read, Portland). The homepage check still
# requires soap/bath PRODUCT evidence before any paid call.
SOAP_TEST_CATEGORIES = ["cosmetic_products_manufacturer", "beauty_product_supplier", "cosmetics_and_fragrance_store"]
# Not a company's own website - never sent as a company domain.
PLATFORM_DOMAINS = ("facebook.com", "instagram.com", "etsy.com", "linktr.ee", "yelp.com", "google.com",
                    "linkedin.com", "tiktok.com", "twitter.com", "x.com", "youtube.com", "amazon.com", "ebay.com",
                    "wixsite.com", "squarespace.com", "godaddysites.com", "business.site", "square.site",
                    "weebly.com", "wordpress.com", "blogspot.com", "carrd.co", "bit.ly", "toasttab.com",
                    "doordash.com", "ubereats.com", "grubhub.com", "leafly.com", "weedmaps.com")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS overture_domains (
    campaign_id TEXT NOT NULL, domain TEXT NOT NULL, metro TEXT, name TEXT, category TEXT, gers_id TEXT,
    outcome TEXT, status TEXT, reason TEXT, checked_at TEXT, called INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (campaign_id, domain)
);
CREATE TABLE IF NOT EXISTS overture_metros (
    campaign_id TEXT NOT NULL, metro TEXT NOT NULL, rows INTEGER, done_at TEXT, PRIMARY KEY (campaign_id, metro)
);
"""


def is_platform_domain(domain: str) -> bool:
    return any(domain == p or domain.endswith("." + p) for p in PLATFORM_DOMAINS)


def campaign_categories(campaign, mapping: dict) -> list[str]:
    industry = campaign.icp_rules.industry_in[0]
    if industry == "Soap & Bath":
        return list(SOAP_TEST_CATEGORIES)
    return list(mapping.get(industry) or [])


def candidate_rows(rows, campaign, categories, *, require_name_terms):
    """Overture rows for this campaign -> [(name, domain, category, gers_id)]
    using the existing provider's own filters (open, confidence floor, first
    usable website, name evidence where the config requires it)."""
    from leadgen.sourcing.overture_places_company_discovery import OverturePlacesCompanyDiscoveryProvider

    class _Rows:
        def fetch_rows(self, *, bbox, categories, limit):
            return [r for r in rows if r.category in categories]

    provider = OverturePlacesCompanyDiscoveryProvider(
        _Rows(), bbox=(0, 0, 0, 0), categories=categories, known_industry=campaign.icp_rules.industry_in[0],
        country="United States", limit=10**6, name_evidence_terms=require_name_terms)
    by_id = {r.gers_id: r for r in rows}
    out = []
    for c in provider.discover().companies:
        domain = normalize_exclusion_domain(c.domain) if c.domain else None
        if domain:
            out.append((c.name, domain, (by_id.get(c.source_record_id).category if by_id.get(c.source_record_id)
                                         else None), c.source_record_id))
    return out


def discover(prod_conn, test_conn, campaigns_by_id, *, transport, fetcher, classify, metros: dict, mapping: dict,
             require_name_evidence: set[str], known: set[str], pause: float = 1.0, sleep=time.sleep) -> dict:
    """FREE phase. Resumable: metros already read and domains already
    checked are skipped. Returns per-campaign counts."""
    cats = {cid: campaign_categories(campaigns_by_id[cid], mapping) for cid in CAMPAIGN_ORDER}
    all_cats = sorted({c for v in cats.values() for c in v})

    def relevant(cid):
        return test_conn.execute("SELECT COUNT(*) FROM overture_domains WHERE campaign_id = ? AND outcome = 'relevant'",
                                 (cid,)).fetchone()[0]

    def checked(cid):
        return test_conn.execute("SELECT COUNT(*) FROM overture_domains WHERE campaign_id = ? AND checked_at IS NOT NULL",
                                 (cid,)).fetchone()[0]

    def needs(cid):
        return relevant(cid) < RELEVANT_TARGET and checked(cid) < MAX_CHECKS_PER_CAMPAIGN

    seen = {r[0] for r in test_conn.execute("SELECT domain FROM overture_domains")}
    for metro, bbox in metros.items():
        open_cids = [cid for cid in CAMPAIGN_ORDER if cats[cid] and needs(cid) and not test_conn.execute(
            "SELECT 1 FROM overture_metros WHERE campaign_id = ? AND metro = ?", (cid, metro)).fetchone()]
        if not open_cids:
            continue
        try:
            rows = transport.fetch_rows(bbox=tuple(bbox), categories=all_cats, limit=OVERTURE_ROWS_PER_METRO)
        except OSError as exc:
            print(f"  {metro}: Overture read failed ({type(exc).__name__}) - skipped this metro")
            continue
        for cid in open_cids:
            campaign = campaigns_by_id[cid]
            industry = campaign.icp_rules.industry_in[0]
            terms = list(campaign.leadsfinder_keywords.company_keyword_includes) \
                if industry in require_name_evidence else None
            found = candidate_rows(rows, campaign, cats[cid], require_name_terms=terms)
            for name, domain, category, gers_id in found:
                if not needs(cid):
                    break
                if domain in known or domain in seen or is_platform_domain(domain):
                    continue
                seen.add(domain)
                ev = fetcher.fetch(domain)
                c = classify(ev, industry=industry)
                test_conn.execute(
                    "INSERT OR IGNORE INTO overture_domains (campaign_id, domain, metro, name, category, gers_id, "
                    "outcome, status, reason, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (cid, domain, metro, name, category, gers_id, c.outcome, ev.status, c.reason,
                     datetime.now(timezone.utc).isoformat()))
                test_conn.commit()
                sleep(pause)
            test_conn.execute("INSERT OR REPLACE INTO overture_metros (campaign_id, metro, rows, done_at) "
                              "VALUES (?,?,?,?)", (cid, metro, len(found), datetime.now(timezone.utc).isoformat()))
            test_conn.commit()
            print(f"  {metro} {cid}: {len(found)} with a website; relevant so far {relevant(cid)}, checked {checked(cid)}")
        if not any(needs(cid) for cid in CAMPAIGN_ORDER if cats[cid]):
            break
    return {cid: {"relevant": relevant(cid), "checked": checked(cid)} for cid in CAMPAIGN_ORDER}


def plan_groups(test_conn) -> dict[str, tuple[str, list[str], dict[str, list[str]]]]:
    """-> {group_id: (campaign_id, [terms], {term: [domains]})} for vetted
    domains not yet searched: at most MAX_CALLS_PER_CAMPAIGN chunks each."""
    plan = {}
    for cid in CAMPAIGN_ORDER:
        domains = [r[0] for r in test_conn.execute(
            "SELECT domain FROM overture_domains WHERE campaign_id = ? AND outcome = 'relevant' AND called = 0 "
            "ORDER BY checked_at", (cid,))]
        chunks = [domains[i:i + CHUNK_SIZE] for i in range(0, len(domains), CHUNK_SIZE)][:MAX_CALLS_PER_CAMPAIGN]
        if chunks:
            # named by the chunk's first domain: unique across runs, so execute_group's
            # "already completed" skip can never skip a chunk that was not searched
            terms = [f"domains:{cid}:{chunk[0]}" for chunk in chunks]
            plan[f"OV{cid[-2:]}"] = (cid, terms, dict(zip(terms, chunks)))
    return plan


def register_plan(plan, cap_usd: float) -> None:
    """Domain groups use the batch script's own GROUPS / BATCHES so the
    shared batch cap and every per-call check apply unchanged."""
    for group, (cid, terms, _) in plan.items():
        batch.GROUPS[group] = (cid, terms)
    batch.BATCHES[BATCH_KEY] = {"groups": frozenset(plan), "cap_usd": cap_usd}


def build_report(test_conn, prod_conn) -> dict:
    out = {}
    for cid in CAMPAIGN_ORDER:
        group = f"OV{cid[-2:]}"
        d = test_conn.execute(
            "SELECT COUNT(*), SUM(outcome = 'relevant'), SUM(called) FROM overture_domains WHERE campaign_id = ?",
            (cid,)).fetchone()
        calls = test_conn.execute("SELECT id, status, actual_cost_usd, items_returned FROM batch_calls WHERE group_id = ?",
                                  (group,)).fetchall()
        lead_ids = [r[0] for r in test_conn.execute(
            f"SELECT lead_id FROM batch_items WHERE call_id IN ({','.join('?' * len(calls)) or 'NULL'}) "
            "AND lead_id IS NOT NULL", [c[0] for c in calls])]
        q = ",".join("?" * len(lead_ids)) or "NULL"
        verified = prod_conn.execute(f"SELECT COUNT(*) FROM leads WHERE lead_id IN ({q}) AND "
                                     "email_verification_status = 'verified'", lead_ids).fetchone()[0]
        exported = prod_conn.execute(f"SELECT COUNT(*) FROM export_records WHERE lead_id IN ({q}) AND campaign_id = ? "
                                     "AND status = 'exported'", (*lead_ids, cid)).fetchone()[0]
        qualified = prod_conn.execute(
            f"SELECT COUNT(DISTINCT ca.lead_id) FROM campaign_assignments ca JOIN (SELECT lead_id, campaign_id, "
            f"MAX(id) m FROM campaign_assignments WHERE lead_id IN ({q}) GROUP BY 1, 2) z ON ca.id = z.m "
            "WHERE ca.campaign_id = ? AND ca.assignment_status IN ('assigned', 'outreach_selected', "
            "'retained_for_future', 'campaign_prepared', 'exported', 'export_pending')", (*lead_ids, cid)).fetchone()[0]
        cost = round(sum(c[2] or 0 for c in calls), 5)
        out[cid] = {"overture_domains_checked": d[0], "relevant_domains": d[1] or 0, "domains_searched": d[2] or 0,
                    "paid_calls": len(calls), "cost_usd": cost, "contacts_returned": sum(c[3] or 0 for c in calls),
                    "new_leads": len(lead_ids), "verified": verified, "qualified": qualified, "exported": exported,
                    "cost_per_qualified_usd": round(cost / qualified, 4) if qualified else None}
    total_cost = round(sum(v["cost_usd"] for v in out.values()), 5)
    return {"campaigns": out, "total_cost_usd": total_cost,
            "total_qualified": sum(v["qualified"] for v in out.values()),
            "total_exported": sum(v["exported"] for v in out.values())}


def _unsettled_fn(cost_policy):
    import os

    from leadgen.common.apify_cost_reconciliation import reconcile_account
    from leadgen.common.apify_paid_budget import _current_period_start
    from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport

    def unsettled():
        token = os.environ.get("APIFY_API_TOKEN_3")
        budget = cost_policy.apify_paid_budgets.get("token_3")
        if not token or budget is None:
            return None
        start = _current_period_start(budget, datetime.now(timezone.utc).date())
        since = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc).isoformat()
        ro = sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        try:
            return reconcile_account(ro, ApifyClient(token, RequestsHttpTransport(timeout_seconds=30)),
                                     account_label=budget.account_label, since_iso=since, apply=False).pending
        finally:
            ro.close()
    return unsettled


def main(argv=None) -> int:
    from dotenv import load_dotenv

    from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config
    from leadgen.storage.db import connect

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--discover", action="store_true", help="FREE: Overture + homepage evidence")
    parser.add_argument("--execute", action="store_true", help="PAID: contact searches at vetted domains (capped)")
    parser.add_argument("--cap", type=float, default=CAP_USD, help="batch cap in USD (never above $1.00)")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)
    if args.cap > CAP_USD:
        parser.error(f"--cap may not exceed the approved ${CAP_USD:.2f}")

    load_dotenv(REPO_ROOT / ".env")
    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")

    if args.report:
        test_conn = sqlite3.connect(str(TEST_DB))
        report = build_report(test_conn, sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True))
        REPORT_PATH.write_text("# Overture -> vetted-domain contact test 2026-11-06\n\n```json\n"
                               + json.dumps(report, indent=1) + "\n```\n", encoding="utf-8")
        print(json.dumps(report, indent=1))
        return 0

    for lock in batch.LOCK_PATHS:
        if lock.exists():
            print(f"STOP: production run lock present: {lock.name}")
            return 2
    start, end = batch.SCHEDULE_WINDOW_LOCAL_HOURS
    now_local = datetime.now()
    if now_local.weekday() < 5 and start <= now_local.hour < end:
        print(f"STOP: inside the scheduled job's window ({start:02d}:00-{end:02d}:00 local)")
        return 2

    prod_conn = connect(PROD_DB)
    test_conn = batch.ensure_tracking_db(prod_conn, TEST_DB)
    test_conn.executescript(_SCHEMA)
    locks = [RunLock(p) for p in batch.LOCK_PATHS]
    for lock in locks:
        lock.acquire()
    try:
        if args.discover:
            from leadgen.verification.business_evidence import CONFIG_PATH
            from leadgen.verification.homepage_evidence import HomepageFetcher, classify, load_classifier_config
            from leadgen.sourcing.overture_places_company_discovery import PyArrowOverturePlacesTransport

            cfg = load_classifier_config(CONFIG_PATH)
            mapping_cfg = yaml.safe_load((config_dir / "overture_industry_mapping.yaml").read_text(encoding="utf-8"))
            metros = yaml.safe_load((config_dir / "overture_geography_bbox.yaml").read_text(encoding="utf-8"))["bbox"]
            known = set(batch.known_domains(prod_conn, test_conn, [batch.BATCH_DB, batch.LIVE_DB]).domains)
            out = discover(prod_conn, test_conn, by_id, transport=PyArrowOverturePlacesTransport(),
                           fetcher=HomepageFetcher(prod_conn, cfg),
                           classify=lambda ev, industry: classify(ev, industry=industry, campaign_vocabulary=None,
                                                                  config=cfg),
                           metros=metros, mapping=mapping_cfg["mapping"],
                           require_name_evidence=set(mapping_cfg.get("require_name_evidence") or []), known=known)
            print("discovery: " + json.dumps(out))

        if args.execute:
            from leadgen import config as leadgen_config
            from leadgen.common.apify_cost_reconciliation import reconcile_paid_account
            from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
            from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
            from leadgen.sourcing.apify_client import RequestsHttpTransport, refresh_apify_budget_pool, select_apify_account
            from leadgen.sourcing.apify_company_discovery import RealApifyRunner
            from scripts.run_phrase_mode_comparison_20261027 import (
                _free_verification_chain, pipeline_config_actor_id, single_attempt_client,
            )

            unsettled = _unsettled_fn(cost_policy)
            pending = unsettled()
            if pending is None or pending:
                print(f"STOP: cost reconciliation unsettled/unavailable: {pending}")
                return 2
            selection = select_apify_account(prod_conn, cost_policy)
            if selection.quota_account != batch.PAID_ACCOUNT:
                print(f"STOP: account {selection.quota_account!r} selected, not {batch.PAID_ACCOUNT!r}")
                return 2
            budget = selection.cost_policy.apify_paid_budgets["token_3"]
            plan = plan_groups(test_conn)
            if not plan:
                print("nothing to search: no vetted domains left - run --discover first")
                return 0
            register_plan(plan, args.cap)
            client = single_attempt_client(selection.api_token, RequestsHttpTransport())
            refresh_apify_budget_pool(prod_conn, client, quota_account=batch.PAID_ACCOUNT)
            actor_id = pipeline_config_actor_id()
            writer = GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
            verification = _free_verification_chain(prod_conn, selection.cost_policy)

            def reconcile_costs():
                _, problem = reconcile_paid_account(prod_conn, selection.cost_policy, apply=True)
                if problem:
                    print(f"  cost reconciliation problem: {problem}")

            for group, (cid, terms, chunks) in plan.items():
                failed = [k for k, ok in project_planned_run(prod_conn, budget, planned_calls=1,
                                                             per_call_usd=batch.PER_CALL_CAP_USD)["checks"].items()
                          if not ok]
                if failed:
                    print(f"STOP before {group}: budget check failed {failed}")
                    break
                workflow_run_id = f"overture_contact_test_20261106_{group}_{uuid.uuid4().hex[:8]}"

                def runner_for(campaign_id, wf=workflow_run_id):
                    return BudgetGuardedApifyRunner(RealApifyRunner(client), prod_conn, budget, selection.cost_policy,
                                                    run_id=wf, workflow_name=batch.WORKFLOW_NAME,
                                                    campaign_id=campaign_id, task=batch.LEDGER_TASK)

                live = {"pipeline_conn": prod_conn, "sheet_writer": writer, "role_filter": batch.LIVE_ROLE_FILTER,
                        "extra_batch_paths": [batch.BATCH_DB, batch.LIVE_DB], "unsettled": unsettled,
                        "domain_chunks": chunks}
                print(f"=== {group} ({cid}): {len(terms)} call(s) over {sum(len(c) for c in chunks.values())} vetted domains")
                outcome = batch.execute_group(
                    group, prod_conn=prod_conn, batch_conn=test_conn, campaigns=campaigns,
                    pipeline_config=pipeline_config, cost_policy=selection.cost_policy, data_policy=data_policy,
                    runner_for=runner_for, reconcile_costs=reconcile_costs, verification=verification,
                    workflow_run_id=workflow_run_id, actor_id=actor_id, live=live)
                for call in outcome.calls:
                    if call.get("status") in ("completed", "cost_missing", "failed", "error"):
                        test_conn.executemany("UPDATE overture_domains SET called = 1 WHERE campaign_id = ? AND domain = ?",
                                              [(cid, d) for d in chunks[call["term"]]])
                    print(f"  {call['term']}: {call['status']} cost={call.get('actual_cost_usd')} "
                          f"returned={call.get('items_returned')} {call.get('error') or ''}")
                test_conn.commit()
                if outcome.stopped_reason:
                    print(f"  STOPPED {group}: {outcome.stopped_reason}")
                    if "batch cap" in outcome.stopped_reason or "unsettled" in outcome.stopped_reason \
                            or "not honoured" in outcome.stopped_reason or "budget" in outcome.stopped_reason:
                        break
            print("spent: $%.5f of $%.2f" % (batch.batch_spent_usd(test_conn, frozenset(plan)), args.cap))
        return 0
    finally:
        for lock in reversed(locks):
            lock.release()


if __name__ == "__main__":
    sys.exit(main())
