"""Audit of historical exports and waiting leads under the 2026-11-19
campaign-specific qualification rules (client-authorized).

READ-ONLY for production: works on a fresh copy of data/leadgen.db (the
website evidence it fetches is cached in the copy only). Never exports, never
changes an assignment, never touches ReachInbox.

For every company that was exported, and every lead with a waiting
(assigned / retained_for_future) campaign pair, it reads the company's own
website (free, robots.txt-respecting fetcher, one product page at most) and
records QUALIFIED / REJECTED / NEEDS_REVIEW for EACH campaign.

Output (gitignored, contains contact emails): data/audits/qualification_audit_20261119.csv
and a JSON summary printed to stdout.

Usage: .venv/Scripts/python.exe scripts/audit_lead_qualification_20261119.py [--workers 4] [--limit N]
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import sqlite3
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.verification.homepage_evidence import HomepageFetcher, load_classifier_config  # noqa: E402
from leadgen.verification.qualification import (  # noqa: E402
    NEEDS_REVIEW, QUALIFIED, REJECTED, apply_review, config_for_campaigns, qualify, review_override)

WAITING = ("assigned", "retained_for_future")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0, help="only the first N domains (testing)")
    ap.add_argument("--db", default=str(ROOT / "data" / "leadgen.db"))
    ap.add_argument("--copy", default="", help="reuse an existing audit copy (keeps its fetched evidence)")
    args = ap.parse_args()

    copy = Path(args.copy) if args.copy else Path(tempfile.gettempdir()) / "leadgen_qualification_audit_20261119.db"
    if not args.copy or not copy.exists():
        src = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        dst = sqlite3.connect(copy)
        src.backup(dst)
        dst.close()
        src.close()
    _, campaigns = load_campaigns(ROOT / "config" / "campaigns.yaml")
    requiring = [c for c in campaigns if c.active]
    qconf = config_for_campaigns(requiring)
    cconf = load_classifier_config(ROOT / "config" / "homepage_classifier.yaml")

    conn = sqlite3.connect(copy, timeout=60)
    from leadgen.storage.db import init_db

    init_db(conn)  # the COPY only: additive migrations (e.g. 17 qualification_reviews)
    conn.row_factory = sqlite3.Row
    exported = conn.execute("""
        SELECT e.lead_id, e.campaign_id, e.exported_at, l.email, l.company_name, lower(l.company_domain) AS domain,
               l.industry, l.suppressed
        FROM export_records e JOIN leads l USING (lead_id) WHERE e.status = 'exported'""").fetchall()
    # waiting = the CURRENT assignment row per pair is assigned / retained_for_future, never exported
    waiting = conn.execute(f"""
        SELECT a.lead_id, a.campaign_id, l.email, l.company_name, lower(l.company_domain) AS domain, l.industry,
               l.suppressed
        FROM campaign_assignments a JOIN leads l USING (lead_id)
        WHERE a.id = (SELECT max(id) FROM campaign_assignments b WHERE b.lead_id = a.lead_id
                      AND b.campaign_id = a.campaign_id)
          AND a.assignment_status IN ({",".join("?" * len(WAITING))})
          AND NOT EXISTS (SELECT 1 FROM export_records x WHERE x.lead_id = a.lead_id AND x.campaign_id = a.campaign_id
                          AND x.status = 'exported')""", WAITING).fetchall()
    domains = sorted({(r["domain"] or "").removeprefix("www.") for r in [*exported, *waiting] if r["domain"]})
    if args.limit:
        domains = domains[: args.limit]
    print(f"exported pairs {len(exported)}, waiting pairs {len(waiting)}, domains {len(domains)}", flush=True)

    evidence: dict[str, object] = {}
    lock = threading.Lock()
    local = threading.local()

    def fetch(domain: str):
        if not hasattr(local, "fetcher"):
            local.conn = sqlite3.connect(copy, timeout=120, check_same_thread=False)
            local.fetcher = HomepageFetcher(local.conn, cconf)
        ev = local.fetcher.fetch(domain)
        with lock:
            evidence[domain] = ev
            if len(evidence) % 50 == 0:
                print(f"  fetched {len(evidence)}/{len(domains)}", flush=True)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(fetch, domains))

    by_id = {c.campaign_id: c for c in requiring}
    import copy as copy_module
    decided: dict[str, dict] = {}
    out_rows = []
    summary = {"exported": collections.Counter(), "waiting": collections.Counter(),
               "exported_by_campaign": collections.defaultdict(collections.Counter),
               "waiting_by_campaign": collections.defaultdict(collections.Counter),
               "fetch_status": collections.Counter(ev.status for ev in evidence.values()),
               "wrong_campaign_exported": 0, "wrong_campaign_waiting": 0,
               "exported_reasons": collections.Counter(), "business_types_exported": collections.Counter()}
    for kind, rows in (("exported", exported), ("waiting", waiting)):
        for r in rows:
            domain = (r["domain"] or "").removeprefix("www.")
            ev = evidence.get(domain)
            if ev is None:
                continue  # --limit
            if domain not in decided:  # one classification per company and campaign
                decided[domain] = {cid: qualify(ev, cid, qconf) for cid in by_id}
            all_decisions = {cid: apply_review(copy_module.copy(x), review_override(conn, r["lead_id"], cid))
                             for cid, x in decided[domain].items()}
            d = all_decisions[r["campaign_id"]]
            qualified_elsewhere = sorted(c for c, x in all_decisions.items() if x.outcome == QUALIFIED
                                         and c != r["campaign_id"])
            wrong = d.outcome != QUALIFIED and bool(qualified_elsewhere)
            summary[kind][d.outcome] += 1
            summary[f"{kind}_by_campaign"][r["campaign_id"]][d.outcome] += 1
            if wrong:
                summary[f"wrong_campaign_{kind}"] += 1
            if kind == "exported":
                summary["exported_reasons"][d.reason.split(" (")[0][:80]] += 1
                summary["business_types_exported"][d.business_type] += 1
            out_rows.append({
                "kind": kind, "lead_id": r["lead_id"], "campaign_id": r["campaign_id"], "company": r["company_name"],
                "domain": domain, "email": r["email"], "provider_industry": r["industry"],
                "suppressed": r["suppressed"], "outcome": d.outcome, "business_type": d.business_type,
                "product_category": d.product_category, "reason": d.reason,
                "category_hits": ";".join(d.category_hits[:5]), "own_brand_hits": ";".join(d.own_brand_hits[:5]),
                "reseller_hits": ";".join(d.reseller_hits[:5]), "service_hits": ";".join(d.service_hits[:5]),
                "evidence_urls": " ".join(d.evidence_urls), "site_title": ev.title[:120],
                "fetch_status": ev.status, "qualifies_instead_for": ";".join(qualified_elsewhere),
                "recommended": ("move to manual review" if d.outcome == NEEDS_REVIEW else
                                "wrong campaign - qualifies for " + ",".join(qualified_elsewhere) if wrong else
                                "irrelevant - would now be rejected" if d.outcome == REJECTED else "keep"),
            })
    out = ROOT / "data" / "audits" / "qualification_audit_20261119.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0]) if out_rows else ["kind"])
        w.writeheader()
        w.writerows(out_rows)
    print(json.dumps({k: (dict(v) if isinstance(v, collections.Counter) else
                          {a: dict(b) for a, b in v.items()} if isinstance(v, collections.defaultdict) else v)
                      for k, v in summary.items()}, indent=1, default=str))
    print(f"report: {out}\naudit copy (keeps fetched evidence): {copy}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
