"""READ-ONLY research (2026-09-25): candidate NEW keywords for camp-05
(eliquidboxes.com - e-liquid/vape packaging) and camp-08
(customsoappackaging.com - soap/bath/body-care packaging), whose current
keyword searches are fully consumed on the project's Apify account.

Per candidate term: (1) FREE countOnly probe (no leads, no charge) with the
campaign's own buyer titles, USA, verified; (2) a tiny real sample
(dontSaveProgress - never touches any saved-search cursor) printed with
company/title/email and flagged NEW/dup against our leads table, so relevance
to the campaign's actual target can be judged by eye. No pipeline run, no
verification, no DB write, no export.

Run: python scripts/run_diagnostic_keyword_research_camp05_camp08_20260925.py [--sample N]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import yaml  # noqa: E402

import scripts.run_location_sourcing_cycle as wiring  # noqa: E402
from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport  # noqa: E402

# (term, field) - field is where the term is searched.
CANDIDATES = {
    "camp-05": [
        ("vaporizer", "kw"), ("vape accessories", "kw"), ("e-cig", "kw"), ("ecig", "kw"),
        ("vape brand", "kw"), ("vape manufacturer", "kw"), ("e-juice manufacturer", "kw"),
        ("nicotine salts", "kw"), ("vape store", "kw"), ("vape distributor", "kw"),
        ("vapes", "name"), ("ecig", "name"), ("e-cig", "name"), ("vaporizer", "name"),
    ],
    "camp-08": [
        ("soap maker", "kw"), ("soap company", "kw"), ("natural soap", "kw"), ("organic soap", "kw"),
        ("glycerin soap", "kw"), ("hand soap", "kw"), ("liquid soap", "kw"), ("shower gel", "kw"),
        ("bath fizzies", "kw"), ("bubble bath", "kw"), ("bath soak", "kw"), ("bath oil", "kw"),
        ("salt scrub", "kw"), ("lip balm", "kw"), ("shaving soap", "kw"), ("natural deodorant", "kw"),
        ("conditioner bar", "kw"), ("body oil", "kw"),
        ("bath", "name"), ("botanical", "name"), ("soap co", "name"), ("soapery", "name"),
    ],
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int, default=6)
    parser.add_argument("--min-count", type=int, default=3, help="skip real samples for terms with fewer matches")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    _, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actor_id = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]["actor_id"]
    client = ApifyClient(leadgen_config.apify_api_token(), RequestsHttpTransport())
    lim = client.account_limits().json_body["data"]
    print(f"Apify usage: ${lim['current']['monthlyUsageUsd']:.2f} / ${lim['limits']['maxMonthlyUsageUsd']:.2f}\n")

    db = sqlite3.connect(str(REPO_ROOT / "data" / "leadgen.db"))
    known = {r[0].lower() for r in db.execute("SELECT email FROM leads WHERE email IS NOT NULL")}

    def base(camp, extra):
        return {"companyMatchMode": "any", "emailStatusIncludes": ["verified"],
                "personLocationCountryIncludes": ["United States"],
                "personTitleIncludes": wiring._campaign_buyer_titles(camp), **extra}

    def field_of(kind):
        return "companyKeywordIncludes" if kind == "kw" else "companyNameIncludes"

    def count(camp, extra):
        inp = base(camp, dict(extra, totalResults=1, countOnly=True, notCharged=True))
        r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=1, max_total_charge_usd=1.0)
        b = r.json_body if isinstance(r.json_body, list) and r.json_body else [{}]
        return b[0].get("count") or 0

    spent = 0.0
    for camp_id, terms in CANDIDATES.items():
        camp = next(c for c in campaigns if c.campaign_id == camp_id)
        print(f"=================== {camp_id}: {camp.campaign_name} ===================")
        for term, kind in terms:
            n = count(camp, {field_of(kind): [term]})
            print(f"\n[{kind}] {term!r}: {n} matches")
            if n < args.min_count:
                continue
            inp = base(camp, {field_of(kind): [term], "totalResults": args.sample, "dontSaveProgress": True})
            r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=args.sample, max_total_charge_usd=1.0)
            items = [i for i in (r.json_body if isinstance(r.json_body, list) else []) if i.get("recordType") != "diagnostic"]
            spent += 0.15 * len(items)
            new = sum(1 for i in items if (i.get("email") or "").lower() not in known)
            print(f"   sample {len(items)}: {new} NEW to DB")
            for i in items:
                tag = "NEW" if (i.get("email") or "").lower() not in known else "dup"
                print(f"     {tag} {str(i.get('companyName'))[:34]!r:36} | {str(i.get('title'))[:30]!r:32} | {i.get('email')}")
    print(f"\n(approx sample spend: {spent:.1f} cents)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
