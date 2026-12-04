"""READ-ONLY validation (2026-09-25) of the SHORTLISTED new keywords for
camp-05 and camp-08 (from run_diagnostic_keyword_research_camp05_camp08_20260925.py):
a larger real sample of the ADDED terms alone (dontSaveProgress - no saved-
search cursor touched), every row printed for manual relevance review, plus
free countOnly totals for the added terms alone and combined with the current
set. No pipeline run, no verification, no DB write, no export.

Run: python scripts/run_diagnostic_keyword_shortlist_validation_20260925.py
"""

from __future__ import annotations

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

SHORTLIST = {
    "camp-08": {
        "kw": ["organic soap", "bubble bath", "soap maker", "shower gel", "bath fizzies"],
        "names": ["soap co", "soapery"],
    },
}

sys.stdout.reconfigure(encoding="utf-8")
_, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
    actor_id = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]["actor_id"]
client = ApifyClient(leadgen_config.apify_api_token(), RequestsHttpTransport())
db = sqlite3.connect(str(REPO_ROOT / "data" / "leadgen.db"))
known = {r[0].lower() for r in db.execute("SELECT email FROM leads WHERE email IS NOT NULL")}

for camp_id, add in SHORTLIST.items():
    camp = next(c for c in campaigns if c.campaign_id == camp_id)
    kw = camp.leadsfinder_keywords
    titles = wiring._campaign_buyer_titles(camp)

    def run(extra, n, count=False):
        inp = {"companyMatchMode": "any", "emailStatusIncludes": ["verified"],
               "personLocationCountryIncludes": ["United States"], "personTitleIncludes": titles,
               "totalResults": n, **extra}
        inp.update(countOnly=True, notCharged=True) if count else inp.update(dontSaveProgress=True)
        return client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=n, max_total_charge_usd=1.0).json_body

    added_only = {"companyKeywordIncludes": add["kw"], "companyNameIncludes": add["names"]}
    combined = {"companyKeywordIncludes": kw.company_keyword_includes + add["kw"],
                "companyNameIncludes": kw.company_name_includes + add["names"]}
    current = {"companyKeywordIncludes": kw.company_keyword_includes, "companyNameIncludes": kw.company_name_includes}
    print(f"=== {camp_id}: current={run(current,1,True)[0]['count']}  added-only={run(added_only,1,True)[0]['count']}  "
          f"combined={run(combined,1,True)[0]['count']} ===")
    items = [i for i in run(added_only, 40) if i.get("recordType") != "diagnostic"]
    new = [i for i in items if (i.get("email") or "").lower() not in known]
    print(f"sample {len(items)}: {len(new)} NEW to DB (listing NEW only; dup rows omitted)")
    for i in new:
        print(f"   {str(i.get('companyName'))[:38]!r:40} | {str(i.get('title'))[:32]!r:34} | {i.get('email')}")
    print()
