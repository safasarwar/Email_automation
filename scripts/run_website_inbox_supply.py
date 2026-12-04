"""2026-11-07 client-approved option 3: business inboxes for camp-05..08.

For companies ALREADY vetted (free Overture discovery + a relevant homepage,
data/overture_contact_test_20261106.db), read each company's own public pages
for one business inbox at its own domain (leadgen/sourcing/website_inbox_source.py),
then send it through the normal production pipeline: dedup, suppression,
business evidence, the unchanged §12A verification gate (free chain only -
EmailAwesome -> Hunter -> Abstract -> local; never BounceVerify), routing and
export. Free: no Apify, no paid verification.

  --lookup    free page reads only; records the inbox found per domain
  --process   pipeline + export (live) for looked-up inboxes
  --daily     the daily step: vet NEW shops (free Overture read + homepage
              check, bounded per campaign), look up their inboxes (bounded),
              then process - run by scripts/run_daily_lead_supply.py
  --report    counts per campaign

Refuses to run while a production run lock exists or inside the scheduled
job's weekday window; holds both production locks while running. With
--from-daily-job (only scripts/run_daily_lead_supply.py passes it) those
checks are replaced by: the daily job's own lock must be present - the
parent job holds the locks and owns the schedule.

Vetted companies live in data/website_inbox_supply.db (overture_domains),
seeded once from the 2026-11-06 test database.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from leadgen.common.cost_policy import evaluate_provider  # noqa: E402
from leadgen.common.run_lock import RunLock  # noqa: E402
from leadgen.sourcing import website_inbox_source as W  # noqa: E402
import scripts.run_replenishment_batch_20261028 as batch  # noqa: E402
import scripts.run_overture_contact_test_20261106 as ov  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
VETTED_DB = REPO_ROOT / "data" / "overture_contact_test_20261106.db"  # one-time seed source
TRACK_DB = REPO_ROOT / "data" / "website_inbox_supply.db"
REPORT_PATH = REPO_ROOT / "Docs" / "sourcing" / "website_inbox_supply.md"
# The client's approval covers these campaigns only.
ALLOWED_CAMPAIGNS = ("camp-05", "camp-06", "camp-07", "camp-08")
EXTRA_METROS_PATH = REPO_ROOT / "config" / "website_inbox_metros.yaml"
# Daily bounds (free, but bounded): new homepage checks per campaign per day.
# camp-08 is low: Overture has no soap category and the closest cosmetics
# categories gave 1 relevant site in 250 checks (2026-11-06).
DAILY_CHECKS_PER_CAMPAIGN = {"camp-07": 150, "camp-05": 150, "camp-06": 150, "camp-08": 30}
DAILY_MAX_METRO_READS = 10  # Overture reads per day (each one bbox, all categories at once)
DAILY_MAX_LOOKUPS = 200  # inbox lookups per day

_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_lookups (
    domain TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    company_name TEXT,
    outcome TEXT NOT NULL,
    email TEXT,
    page_url TEXT,
    pages_fetched INTEGER,
    looked_up_at TEXT NOT NULL,
    processed_at TEXT,
    pipeline_run_id TEXT,
    lead_id TEXT
);
"""
# A lookup that got no HTTP response at all (transport_failed) is retried on a
# later day, at most this many attempts in total; every other outcome is final.
MAX_TRANSPORT_ATTEMPTS = 3
TRANSPORT_RETRY_AFTER_HOURS = 20


def _is_network_failure(exc: BaseException) -> bool:
    """OSError, or a library exception wrapping one (overturemaps raises a
    plain Exception 'Could not fetch STAC catalog' from a urlopen DNS error)."""
    while exc is not None:
        if isinstance(exc, OSError):
            return True
        exc = exc.__cause__
    return False


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def open_track(path: Path = TRACK_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(_SCHEMA)
    if "attempts" not in {r[1] for r in conn.execute("PRAGMA table_info(inbox_lookups)")}:
        conn.execute("ALTER TABLE inbox_lookups ADD COLUMN attempts INTEGER")  # NULL = 1 attempt (older rows)
        conn.commit()
    conn.executescript(ov._SCHEMA)  # overture_domains / overture_metros
    return conn


def checks_override(n: int | None) -> dict:
    """--checks-per-campaign N: camp-05/06/07 get N, camp-08 a fifth (its map
    categories are poor); None = the daily defaults."""
    if n is None:
        return dict(DAILY_CHECKS_PER_CAMPAIGN)
    return {"camp-05": n, "camp-06": n, "camp-07": n, "camp-08": max(1, n // 5)}


def seed_vetted(track_conn, source_path: Path) -> int:
    """One-time copy of the 2026-11-06 test's vetted domains and finished
    metros, so nothing already checked is ever checked again. A no-op once
    the tracking database holds any vetted domain."""
    if track_conn.execute("SELECT 1 FROM overture_domains LIMIT 1").fetchone() or not source_path.exists():
        return 0
    src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    rows = src.execute("SELECT campaign_id, domain, metro, name, category, gers_id, outcome, status, reason, "
                       "checked_at, called FROM overture_domains").fetchall()
    track_conn.executemany("INSERT OR IGNORE INTO overture_domains (campaign_id, domain, metro, name, category, "
                           "gers_id, outcome, status, reason, checked_at, called) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    track_conn.executemany("INSERT OR IGNORE INTO overture_metros (campaign_id, metro, rows, done_at) VALUES (?,?,?,?)",
                           src.execute("SELECT campaign_id, metro, rows, done_at FROM overture_metros").fetchall())
    track_conn.commit()
    return len(rows)


def load_metros(config_dir: Path) -> dict:
    """The location walk's metros first, then the extra ones (both files: real
    Nominatim boundaries only)."""
    metros = dict(yaml.safe_load((config_dir / "overture_geography_bbox.yaml").read_text(encoding="utf-8"))["bbox"])
    extra = yaml.safe_load(EXTRA_METROS_PATH.read_text(encoding="utf-8"))["bbox"] if EXTRA_METROS_PATH.exists() else {}
    for name, bbox in (extra or {}).items():
        metros.setdefault(name, bbox)
    return metros


def vet_new_shops(prod_conn, track_conn, campaigns_by_id, *, transport, fetcher, classify, metros: dict,
                  mapping: dict, require_name_evidence: set, checks_per_campaign: dict,
                  max_metro_reads: int, pause: float = 1.0, sleep=time.sleep, log=print) -> dict:
    """FREE daily vetting: reads metros not yet finished for a campaign (one
    Overture read per metro covers every campaign's categories) and checks the
    homepage of each new company website - at most checks_per_campaign[cid]
    checks today. A metro is marked finished for a campaign only once all its
    companies were checked, so a metro cut short by today's cap resumes
    tomorrow (already-checked domains skipped)."""
    cids = [cid for cid in ALLOWED_CAMPAIGNS if cid in campaigns_by_id]
    cats = {cid: ov.campaign_categories(campaigns_by_id[cid], mapping) for cid in cids}
    all_cats = sorted({c for v in cats.values() for c in v})
    done_today = {cid: 0 for cid in cids}
    relevant_today = {cid: 0 for cid in cids}
    seen = {r[0] for r in track_conn.execute("SELECT domain FROM overture_domains")}
    known = {r[0] for r in prod_conn.execute("SELECT DISTINCT lower(company_domain) FROM leads "
                                             "WHERE company_domain IS NOT NULL")}

    def room(cid):
        return done_today[cid] < checks_per_campaign.get(cid, 0)

    reads = 0
    for metro, bbox in metros.items():
        if reads >= max_metro_reads or not any(room(cid) and cats[cid] for cid in cids):
            break
        open_cids = [cid for cid in cids if cats[cid] and room(cid) and not track_conn.execute(
            "SELECT 1 FROM overture_metros WHERE campaign_id = ? AND metro = ?", (cid, metro)).fetchone()]
        if not open_cids:
            continue
        reads += 1
        try:
            rows = transport.fetch_rows(bbox=tuple(bbox), categories=all_cats, limit=ov.OVERTURE_ROWS_PER_METRO)
        except Exception as exc:
            if not _is_network_failure(exc):
                raise
            # Network down: nothing was checked or marked, so this metro (and
            # every later one) is simply read another day. Stop reading now.
            log(f"  {metro}: Overture read failed (network: {type(exc).__name__}: {str(exc)[:120]}) - "
                f"no further metro reads today; retried another day")
            break
        for cid in open_cids:
            campaign = campaigns_by_id[cid]
            industry = campaign.icp_rules.industry_in[0]
            terms = (list(campaign.leadsfinder_keywords.company_keyword_includes)
                     if industry in require_name_evidence else None)
            found = ov.candidate_rows(rows, campaign, cats[cid], require_name_terms=terms)
            finished = True
            for name, domain, category, gers_id in found:
                if domain in seen or domain in known or ov.is_platform_domain(domain):
                    continue
                if not room(cid):
                    finished = False
                    break
                seen.add(domain)
                ev = fetcher.fetch(domain)
                verdict = classify(ev, industry=industry)
                track_conn.execute(
                    "INSERT OR IGNORE INTO overture_domains (campaign_id, domain, metro, name, category, gers_id, "
                    "outcome, status, reason, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (cid, domain, metro, name, category, gers_id, verdict.outcome, ev.status, verdict.reason,
                     now_iso()))
                track_conn.commit()
                done_today[cid] += 1
                relevant_today[cid] += verdict.outcome == "relevant"
                sleep(pause)
            if finished:
                track_conn.execute("INSERT OR REPLACE INTO overture_metros (campaign_id, metro, rows, done_at) "
                                   "VALUES (?,?,?,?)", (cid, metro, len(found), now_iso()))
                track_conn.commit()
            note = "" if finished else " (cap reached - resumes tomorrow)"
            log(f"  {metro} {cid}: {len(found)} with a website; checked today {done_today[cid]}, "
                f"relevant today {relevant_today[cid]}{note}")
    return {"metro_reads": reads, "checked": done_today, "relevant": relevant_today}


def vetted_companies(vetted_conn) -> list[tuple[str, str, str | None]]:
    """(campaign_id, domain, company name) for every relevant vetted domain of
    an approved campaign, one row per domain (first campaign wins)."""
    placeholders = ",".join("?" for _ in ALLOWED_CAMPAIGNS)
    rows = vetted_conn.execute(
        f"SELECT campaign_id, domain, name FROM overture_domains WHERE outcome = 'relevant' "
        f"AND campaign_id IN ({placeholders}) ORDER BY checked_at", ALLOWED_CAMPAIGNS).fetchall()
    seen, out = set(), []
    for cid, domain, name in rows:
        if domain and domain not in seen:
            seen.add(domain)
            out.append((cid, domain, name))
    return out


def domain_known_in_production(prod_conn, domain: str) -> bool:
    """A company that already has ANY lead is skipped - never a second address
    for a company the pipeline already holds."""
    return prod_conn.execute("SELECT 1 FROM leads WHERE lower(company_domain) = ? LIMIT 1",
                             (domain.lower(),)).fetchone() is not None


def lookup(prod_conn, vetted_conn, track_conn, fetcher, *, sleep=None, log=print, max_lookups=None) -> dict:
    counts: dict[str, dict[str, int]] = {}
    done = 0
    retry_before = (datetime.now(timezone.utc) - timedelta(hours=TRANSPORT_RETRY_AFTER_HOURS)).isoformat()
    for cid, domain, name in vetted_companies(vetted_conn):
        prev = track_conn.execute("SELECT outcome, attempts, looked_up_at FROM inbox_lookups WHERE domain = ?",
                                  (domain,)).fetchone()
        if prev and not (prev[0] == "transport_failed" and (prev[1] or 1) < MAX_TRANSPORT_ATTEMPTS
                         and prev[2] < retry_before):
            continue  # resumable: a final outcome is never looked up again
        if max_lookups is not None and done >= max_lookups:
            break
        done += 1
        c = counts.setdefault(cid, {})
        if domain_known_in_production(prod_conn, domain):
            outcome, result = "already_in_production", None
        else:
            kwargs = {"sleep": sleep} if sleep is not None else {}
            result = W.find_inbox(domain, fetcher, **kwargs)
            outcome = result.outcome
        c[outcome] = c.get(outcome, 0) + 1
        track_conn.execute(
            "INSERT INTO inbox_lookups (domain, campaign_id, company_name, outcome, email, page_url, pages_fetched, "
            "looked_up_at, attempts) VALUES (?,?,?,?,?,?,?,?,1) ON CONFLICT(domain) DO UPDATE SET "
            "outcome = excluded.outcome, email = excluded.email, page_url = excluded.page_url, "
            "pages_fetched = excluded.pages_fetched, looked_up_at = excluded.looked_up_at, "
            "attempts = coalesce(inbox_lookups.attempts, 1) + 1",
            (domain, cid, name, outcome, result.email if result else None, result.page_url if result else None,
             result.pages_fetched if result else 0, now_iso()))
        track_conn.commit()
        log(f"  {cid} {domain}: {outcome} {result.email if result and result.email else ''}")
    return counts


def pending_leads(track_conn, campaigns_by_id) -> list[tuple[str, W.RawLead]]:
    out = []
    for domain, cid, name, email in track_conn.execute(
            "SELECT domain, campaign_id, company_name, email FROM inbox_lookups "
            "WHERE outcome = 'found' AND processed_at IS NULL ORDER BY looked_up_at"):
        industry = campaigns_by_id[cid].leadsfinder_keywords.stamp_industry
        out.append((domain, W.to_raw_lead(W.VettedCompany(domain, name, industry), email)))
    return out


def process(prod_conn, track_conn, *, campaigns, pipeline_config, cost_policy, data_policy, verification,
            sheet_writer, dry_run: bool, log=print) -> str | None:
    from leadgen.pipeline import run_pipeline
    from leadgen.storage import repository
    from scripts.run_location_sourcing_cycle import _EmptyContentStore, _NotConfiguredEnrichmentProvider

    by_id = {c.campaign_id: c for c in campaigns}
    items = pending_leads(track_conn, by_id)
    if not items:
        log("nothing to process")
        return None
    ver_name, ver_provider, ver_mapping = verification
    run = run_pipeline(
        prod_conn, source_adapters=[W.StaticLeadsAdapter([raw for _, raw in items])], campaigns=campaigns,
        pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
        enrichment_provider_name="no_real_enrichment_provider_configured",
        enrichment_provider=_NotConfiguredEnrichmentProvider(), verification_provider_name=ver_name,
        verification_provider=ver_provider, verification_status_mapping=ver_mapping,
        content_store=_EmptyContentStore(), sheet_writer=sheet_writer, dry_run=dry_run)
    if not dry_run:
        for domain, raw in items:
            lead = repository.find_lead_by_source_record(prod_conn, raw.source, raw.source_record_id)
            track_conn.execute("UPDATE inbox_lookups SET processed_at = ?, pipeline_run_id = ?, lead_id = ? "
                               "WHERE domain = ?", (now_iso(), run.run_id, lead.lead_id if lead else None, domain))
        track_conn.commit()
    log(f"pipeline run {run.run_id} ({'dry run' if dry_run else 'live'}): {len(items)} inbox(es)")
    return run.run_id


def build_report(track_conn, prod_conn) -> dict:
    report: dict = {}
    for cid in ALLOWED_CAMPAIGNS:
        rows = track_conn.execute("SELECT outcome, lead_id FROM inbox_lookups WHERE campaign_id = ?",
                                  (cid,)).fetchall()
        outcomes: dict[str, int] = {}
        for outcome, _ in rows:
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        lead_ids = [lid for _, lid in rows if lid]
        verified = assigned = exported = 0
        exported_to: dict[str, int] = {}
        for lid in lead_ids:
            status = prod_conn.execute("SELECT email_verification_status FROM leads WHERE lead_id = ?",
                                       (lid,)).fetchone()
            verified += bool(status and status[0] == "verified")
            assigned += bool(prod_conn.execute(
                "SELECT 1 FROM campaign_assignments WHERE lead_id = ? AND assignment_status NOT IN "
                "('rejected', 'unmatched') LIMIT 1", (lid,)).fetchone())
            for (camp,) in prod_conn.execute("SELECT campaign_id FROM export_records WHERE lead_id = ? "
                                             "AND status = 'exported'", (lid,)):
                exported_to[camp] = exported_to.get(camp, 0) + 1
                exported += 1
        report[cid] = {"vetted_domains": len(rows), "lookup_outcomes": outcomes, "processed_leads": len(lead_ids),
                       "verified": verified, "assigned": assigned, "exported": exported,
                       "exported_to": exported_to}
    return report


def main(argv=None) -> int:
    from dotenv import load_dotenv

    from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config
    from leadgen.storage.db import connect

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lookup", action="store_true")
    parser.add_argument("--process", action="store_true")
    parser.add_argument("--daily", action="store_true")
    parser.add_argument("--from-daily-job", action="store_true")
    parser.add_argument("--checks-per-campaign", type=int, default=None,
                        help="override today's homepage checks for camp-05/06/07 (camp-08 gets a fifth)")
    parser.add_argument("--max-metro-reads", type=int, default=DAILY_MAX_METRO_READS)
    parser.add_argument("--max-lookups", type=int, default=DAILY_MAX_LOOKUPS)
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)

    load_dotenv(REPO_ROOT / ".env")
    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")

    if args.report:
        report = build_report(open_track(), sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True))
        REPORT_PATH.write_text("# Website business-inbox supply (camp-05..08)\n\n```json\n"
                               + json.dumps(report, indent=1) + "\n```\n", encoding="utf-8")
        print(json.dumps(report, indent=1))
        return 0

    decision = evaluate_provider(W.PROVIDER_NAME, cost_policy)
    if not decision.allowed:
        print(f"STOP: {W.PROVIDER_NAME} not permitted by cost policy: {decision.reason}")
        return 0 if args.from_daily_job else 2  # switched off by config: nothing to do, not a failure
    if args.from_daily_job:
        if not batch.LOCK_PATHS[0].exists():
            print("STOP: --from-daily-job given but the daily job's lock is not present")
            return 2
    else:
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
    track_conn = open_track()
    seeded = seed_vetted(track_conn, VETTED_DB)
    if seeded:
        print(f"seeded {seeded} vetted domain(s) from {VETTED_DB.name}")
    locks = [] if args.from_daily_job else [RunLock(p) for p in batch.LOCK_PATHS]
    for lock in locks:
        lock.acquire()
    try:
        if args.daily:
            from leadgen.sourcing.overture_places_company_discovery import PyArrowOverturePlacesTransport
            from leadgen.verification.business_evidence import CONFIG_PATH
            from leadgen.verification.homepage_evidence import HomepageFetcher, classify, load_classifier_config

            cfg = load_classifier_config(CONFIG_PATH)
            mapping_cfg = yaml.safe_load((config_dir / "overture_industry_mapping.yaml").read_text(encoding="utf-8"))
            vetted = vet_new_shops(
                prod_conn, track_conn, by_id, transport=PyArrowOverturePlacesTransport(),
                fetcher=HomepageFetcher(prod_conn, cfg),
                classify=lambda ev, industry: classify(ev, industry=industry, campaign_vocabulary=None, config=cfg),
                metros=load_metros(config_dir), mapping=mapping_cfg["mapping"],
                require_name_evidence=set(mapping_cfg.get("require_name_evidence") or []),
                checks_per_campaign=checks_override(args.checks_per_campaign), max_metro_reads=args.max_metro_reads)
            print("vetting: " + json.dumps(vetted))
        if args.lookup or args.daily:
            out = lookup(prod_conn, track_conn, track_conn, W.RequestsPageFetcher(),
                         max_lookups=args.max_lookups if args.daily else None)
            print("lookup: " + json.dumps(out))
        if args.process or args.daily:
            from leadgen import config as leadgen_config
            from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
            from scripts.run_phrase_mode_comparison_20261027 import _free_verification_chain

            writer = GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
            process(prod_conn, track_conn, campaigns=campaigns, pipeline_config=pipeline_config,
                    cost_policy=cost_policy, data_policy=data_policy,
                    verification=_free_verification_chain(prod_conn, cost_policy), sheet_writer=writer,
                    dry_run=False)
            print("report: " + json.dumps(build_report(track_conn, prod_conn)))
        return 0
    finally:
        for lock in reversed(locks):
            lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
