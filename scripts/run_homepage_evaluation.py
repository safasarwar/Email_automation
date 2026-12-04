"""OFFLINE evaluation of the homepage-evidence classifier (2026-10-27).

Reads EXISTING records only and changes none of them: no lead,
assignment, export record or Google Sheet is modified, nothing is
qualified, rejected or exported. The only writes are the per-domain
homepage-evidence cache (provider_cache, 90-day TTL) and the report files.

Sample (by stable lead_id):
  * the 36 exports from the disabled state-level industry pass
    (lead_sources.source = 'apify_industry_leads_finder'), each with the
    2026-10-26 audit's NAME-BASED label: "service" (likely poor fit) or
    "product_uncertain" (product business, fit unclear);
  * a good-fit sample: specialist-campaign exports whose OWN company name
    contains that campaign's specific product word (candle / soap / vape /
    cigar ...), 10 distinct domains per specialist, earliest first. These
    labels are name-based too - see the report's limitations.

Network: one robots.txt + one homepage GET per domain (robots.txt
respected; 10 s timeout, 200 KB cap), only with --fetch AND only while
config/cost_policy.yaml homepage_evidence_offline_evaluation is enabled.
Without --fetch it classifies from the cache alone.
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.loader import load_campaigns, load_cost_policy  # noqa: E402
from leadgen.common.cost_policy import evaluate_provider  # noqa: E402
from leadgen.common.text_matching import any_keyword_matches  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.verification.homepage_evidence import HomepageFetcher, classify, load_classifier_config  # noqa: E402

GATE = "homepage_evidence_offline_evaluation"

# 2026-10-26 audit, by lead_id - NAME-BASED judgements (hypotheses).
SERVICE_LABELLED = {
    "4acd4b30a96c490abd64bb822c9a2c31", "f178c8f769a44b128aaee85e92443248", "40d3d02b6a344b4dbb20b4a09e166dee",
    "3aaa6531997d42be943d428f9c871ba6", "734b1cff60964d2d9c613c6c049ea759", "23b65b06fe9c413ab39c9dd3551ad9b6",
    "7a4334ae6c754e5a90d82e63beef760a", "19d3ae9e9dc24832961baa1f383e85e8", "fb0e310ecb0c49cdbcd78675312aa4e0",
    "ee0d4ddf456c434baf2963532d20f713", "a1c65adc7d7240a499193a818510c471", "a67d4b943d314432b9f4f621de0e02d5",
    "f83c970f0c574dd1b199df21a5f2b148", "ec23d36481ed4c3e892ae79ac4f07976", "50c00dd168b14b94b9cdc79299cce281",
    "982860a4a40a447eb5dfaf3b609dd5f6", "389b88e4780c456bb744fa91934f7364", "526181f32ec841b095efcb799d6317b5",
    "4b3319241332417abba7fcb7132855f1", "ca6832f8ded848f4a0d8a914ad0d862c", "650d30f04fd14fd99e52eb2bafed5718",
    "6e22ee1aa8484e6b9d133b38a4d824a3", "eef9b746ac764c7ab85195b2d0a121fb",
}
GOOD_FIT_NAME_TERMS = {
    "camp-05": ["vape", "vapes", "e-liquid", "eliquid", "e-juice", "ejuice"],
    "camp-06": ["cigar", "cigars", "tobacco", "smoke shop", "cigarette", "cigarettes"],
    "camp-07": ["candle", "candles"],
    "camp-08": ["soap", "soaps", "bath bomb", "bath bombs", "bath and body", "bath & body"],
}
PER_CAMPAIGN_GOOD_FIT = 10


def questionable_sample(conn):
    rows = conn.execute(
        """SELECT er.lead_id, er.campaign_id, l.company_name, l.company_domain, l.industry FROM export_records er
           JOIN leads l ON l.lead_id = er.lead_id WHERE er.status = 'exported' AND EXISTS (
             SELECT 1 FROM lead_sources s WHERE s.lead_id = er.lead_id AND s.source = 'apify_industry_leads_finder')
           ORDER BY er.campaign_id, l.company_name""").fetchall()
    return [dict(r, label="service" if r["lead_id"] in SERVICE_LABELLED else "product_uncertain", group="questionable")
            for r in rows]


def good_fit_sample(conn):
    out = []
    for cid, terms in GOOD_FIT_NAME_TERMS.items():
        seen = set()
        for r in conn.execute(
            """SELECT er.lead_id, er.campaign_id, l.company_name, l.company_domain, l.industry FROM export_records er
               JOIN leads l ON l.lead_id = er.lead_id WHERE er.campaign_id = ? AND er.status = 'exported'
               AND l.company_domain IS NOT NULL ORDER BY er.exported_at""", (cid,)):
            if r["company_domain"] in seen or not any_keyword_matches(terms, r["company_name"] or ""):
                continue
            seen.add(r["company_domain"])
            out.append(dict(r, label="good_fit_by_name", group="good_fit"))
            if len(seen) >= PER_CAMPAIGN_GOOD_FIT:
                break
    return out


def vocabulary_for(campaign):
    kw = campaign.leadsfinder_keywords
    return (list(kw.company_keyword_includes or []) + list(kw.company_name_includes or [])) if kw else None


def evaluate(results):
    service = [r for r in results if r["label"] == "service"]
    good = [r for r in results if r["label"] == "good_fit_by_name"]
    service_not_relevant = sum(r["outcome"] != "relevant" for r in service)
    service_irrelevant = sum(r["outcome"] == "irrelevant" for r in service)
    good_relevant = sum(r["outcome"] == "relevant" for r in good)
    return {
        "service_n": len(service), "service_not_relevant": service_not_relevant, "service_irrelevant": service_irrelevant,
        "good_n": len(good), "good_relevant": good_relevant,
        "target_service_met": bool(service) and service_not_relevant / len(service) >= 0.90,
        "target_good_met": bool(good) and good_relevant / len(good) >= 0.80,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fetch", action="store_true", help="fetch homepages not yet cached (gated by cost policy)")
    parser.add_argument("--out-dir", default=str(REPO_ROOT / "Docs" / "reviews"))
    parser.add_argument("--pause-seconds", type=float, default=1.0, help="pause between domains (politeness)")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config = load_classifier_config(REPO_ROOT / "config" / "homepage_classifier.yaml")
    cost_policy = load_cost_policy(REPO_ROOT / "config" / "cost_policy.yaml")
    decision = evaluate_provider(GATE, cost_policy)
    if args.fetch and not decision.allowed:
        print(f"BLOCKED by cost policy ({GATE}: {decision.reason}) - nothing fetched.")
        return 2
    _, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}

    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    conn.row_factory = sqlite3.Row
    fetcher = HomepageFetcher(conn, config)
    sample = questionable_sample(conn) + good_fit_sample(conn)
    results = []
    for rec in sample:
        cached = fetcher._cached((rec["company_domain"] or "").lower().removeprefix("www."))
        if cached is None and not args.fetch:
            ev = None
        else:
            before = fetcher.network_requests
            ev = fetcher.fetch(rec["company_domain"])
            if fetcher.network_requests > before:
                time.sleep(args.pause_seconds)
        if ev is None:
            outcome, reason, evidence = "uncertain", "not fetched (cache-only run)", ""
            hits = ""
        else:
            cls = classify(ev, industry=rec["industry"], campaign_vocabulary=vocabulary_for(by_id[rec["campaign_id"]]),
                           config=config)
            outcome, reason = cls.outcome, cls.reason
            evidence = (ev.text() + (f" | schema: {', '.join(ev.schema_types)}" if ev.schema_types else ""))[:220]
            hits = "; ".join(x for x in (
                f"service: {', '.join(cls.service_hits)}" if cls.service_hits else "",
                f"industry: {', '.join(cls.industry_hits)}" if cls.industry_hits else "",
                f"product: {', '.join(cls.product_hits)}" if cls.product_hits else "") if x)
        results.append({**{k: rec[k] for k in ("lead_id", "campaign_id", "company_name", "company_domain", "industry",
                                                 "label", "group")},
                        "outcome": outcome, "reason": reason, "matched_terms": hits, "evidence": evidence})
    conn.close()

    metrics = evaluate(results)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    csv_path = out_dir / f"{stamp}_homepage_classifier_evaluation.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(results[0].keys()) if results else ["lead_id"])
        writer.writeheader()
        writer.writerows(results)
    print(f"sample: {len(results)} lead(s); network requests this run: {fetcher.network_requests}")
    print(f"metrics: {metrics}")
    print(f"wrote {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
