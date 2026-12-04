"""READ-ONLY diagnostic (2026-09-21): which ADDITIONAL keywords would revive
camp-05 (vape/e-liquid) and camp-08 (soap/bath), whose current keyword
searches have run dry?

Phase 1 (FREE - countOnly + notCharged, no leads returned, no charge): for
each candidate term, the Actor's own total match count with the campaign's
usual filters (USA, emailStatus verified, the campaign's buyer titles).
Phase 2 (tiny real pulls, `dontSaveProgress` so the production saved-search
cursor is never touched): a small sample for the most promising candidates,
printed with company names + titles, and how many of the sampled emails are
ALREADY in our database (novelty) - so relevance can be judged by eye before
anything is added to config/campaigns.yaml.

No pipeline run, no verification, no DB write, no export.

Run: python scripts/run_diagnostic_keyword_expansion_probe_20260921.py [--sample N] [--budget-cents C]
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import yaml  # noqa: E402

from leadgen import config as leadgen_config  # noqa: E402
import scripts.run_location_sourcing_cycle as wiring  # noqa: E402
from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport  # noqa: E402

CANDIDATES = {
    "camp-05": [
        "vape", "vaping", "vape shop", "vape liquid", "vape products", "e-cigarette", "electronic cigarette",
        "nicotine", "nicotine salt", "salt nic", "disposable vape", "vape pen", "vape cartridge",
        "e-liquid manufacturer", "vape distributor", "vape wholesale", "juice", "premium e-liquid",
    ],
    "camp-08": [
        "bath and body", "body care", "bath products", "bath salts", "body scrub", "sugar scrub",
        "shower steamer", "body butter", "lotion", "goat milk soap", "shampoo bar", "artisan soap",
        "cold process soap", "natural skincare", "handmade skincare", "skin care products", "bath bombs",
        "essential oils", "handcrafted", "apothecary",
    ],
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int, default=6)
    parser.add_argument("--budget-cents", type=int, default=40, help="max real-pull spend this script may use")
    parser.add_argument("--top", type=int, default=8, help="how many top candidates per campaign to sample")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    token = leadgen_config.apify_api_token()
    _, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actor_id = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]["actor_id"]
    client = ApifyClient(token, RequestsHttpTransport())
    limits = client.account_limits().json_body["data"]
    used, cap = limits["current"]["monthlyUsageUsd"], limits["limits"]["maxMonthlyUsageUsd"]
    print(f"Apify usage: ${used:.2f} / ${cap:.2f}\n")

    db = sqlite3.connect(str(REPO_ROOT / "data" / "leadgen.db"))
    known_emails = {r[0].lower() for r in db.execute("SELECT email FROM leads WHERE email IS NOT NULL")}

    def base_input(camp, extra):
        return {
            "companyMatchMode": "any", "emailStatusIncludes": ["verified"],
            "personLocationCountryIncludes": ["United States"],
            "personTitleIncludes": wiring._campaign_buyer_titles(camp), **extra,
        }

    def count(camp, extra):
        inp = base_input(camp, dict(extra, totalResults=1, countOnly=True, notCharged=True))
        r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=1, max_total_charge_usd=1.0)
        body = r.json_body if isinstance(r.json_body, list) and r.json_body else [{}]
        return body[0].get("count")

    spent_cents = 0.0
    for camp_id, terms in CANDIDATES.items():
        camp = next(c for c in campaigns if c.campaign_id == camp_id)
        kw = camp.leadsfinder_keywords
        print(f"=== {camp_id} ({kw.stamp_industry}) ===")
        base = count(camp, {"companyKeywordIncludes": kw.company_keyword_includes, "companyNameIncludes": kw.company_name_includes})
        print(f"  CURRENT keyword set (buyer titles, USA, verified): {base} matches")
        scored = []
        for t in terms:
            as_kw = count(camp, {"companyKeywordIncludes": [t]})
            as_name = count(camp, {"companyNameIncludes": [t]})
            scored.append((t, as_kw, as_name))
            print(f"  {t!r:28} as keyword: {as_kw!s:>6}   as company-name: {as_name!s:>6}")

        ranked = sorted(scored, key=lambda x: -(max(x[1] or 0, x[2] or 0)))[: args.top]
        print(f"\n  Sampling top {len(ranked)} by size ({args.sample} leads each, dontSaveProgress):")
        for t, as_kw, as_name in ranked:
            if spent_cents >= args.budget_cents:
                print("  (sample budget reached - stopping samples)")
                break
            field = "companyKeywordIncludes" if (as_kw or 0) >= (as_name or 0) else "companyNameIncludes"
            inp = base_input(camp, {field: [t], "totalResults": args.sample, "dontSaveProgress": True})
            r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=args.sample, max_total_charge_usd=1.0)
            items = [i for i in (r.json_body if isinstance(r.json_body, list) else []) if i.get("recordType") != "diagnostic"]
            spent_cents += 0.15 * len(items)
            fresh = sum(1 for i in items if (i.get("email") or "").lower() not in known_emails)
            print(f"\n   [{t}] via {field}: {len(items)} returned, {fresh} NEW to our DB")
            for i in items:
                tag = "NEW" if (i.get("email") or "").lower() not in known_emails else "dup"
                print(f"     {tag} {str(i.get('companyName'))[:34]!r:36} | {str(i.get('title'))[:32]!r:34} | {i.get('email')}")
        print()
    print(f"(approx sample spend: {spent_cents:.1f} cents)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
