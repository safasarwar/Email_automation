"""READ-ONLY diagnostic (2026-09-22): camp-06 (tobacco/smoking) converts far
worse than camp-05/camp-08 despite genuinely on-target companies (Swisher,
Philip Morris, Oliva Cigar, Nat Sherman, Thompson Cigar) showing up. Isolates
WHICH keyword/name term each off-target hit (American Lung Association, Dade
County Federal Credit Union, Rolling Greens Nursery, Winsight, Solve Media,
Targetspot, ...) actually came through, using FREE countOnly probes per term
(no leads returned, no charge) plus tiny real samples for the suspect terms
only. No pipeline run, no verification, no DB write, no export.

Run: python scripts/run_diagnostic_camp06_quality_probe_20260922.py
"""

from __future__ import annotations

import os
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

token = leadgen_config.apify_api_token()
_, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
camp = next(c for c in campaigns if c.campaign_id == "camp-06")
kw = camp.leadsfinder_keywords
titles = wiring._campaign_buyer_titles(camp)
with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
    actor_id = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]["actor_id"]
client = ApifyClient(token, RequestsHttpTransport())


def base(extra):
    return {
        "companyMatchMode": "any", "emailStatusIncludes": ["verified"],
        "personLocationCountryIncludes": ["United States"], "personTitleIncludes": titles, **extra,
    }


def count(extra):
    inp = base(dict(extra, totalResults=1, countOnly=True, notCharged=True))
    r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=1, max_total_charge_usd=1.0)
    body = r.json_body if isinstance(r.json_body, list) and r.json_body else [{}]
    return body[0].get("count")


def sample(extra, n=8):
    inp = base(dict(extra, totalResults=n, dontSaveProgress=True))
    r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=n, max_total_charge_usd=1.0)
    return [i for i in (r.json_body if isinstance(r.json_body, list) else []) if i.get("recordType") != "diagnostic"]


print(f"=== camp-06 current keywords: {kw.company_keyword_includes} ===")
print(f"=== camp-06 current names:    {kw.company_name_includes} ===\n")

print("--- per-term match counts (with buyer titles + USA + verified) ---")
for t in kw.company_keyword_includes:
    print(f"  keyword {t!r:24} -> {count({'companyKeywordIncludes': [t]})}")
for t in kw.company_name_includes:
    print(f"  name    {t!r:24} -> {count({'companyNameIncludes': [t]})}")

print("\n--- WITHOUT buyer titles (raw company match), to see if titles are the real noise source ---")
full_with_titles = count({"companyKeywordIncludes": kw.company_keyword_includes, "companyNameIncludes": kw.company_name_includes})
inp_no_titles = {
    "companyMatchMode": "any", "emailStatusIncludes": ["verified"], "personLocationCountryIncludes": ["United States"],
    "companyKeywordIncludes": kw.company_keyword_includes, "companyNameIncludes": kw.company_name_includes,
    "totalResults": 1, "countOnly": True, "notCharged": True,
}
r = client.run_actor_sync_get_dataset_items(actor_id, inp_no_titles, max_items=1, max_total_charge_usd=1.0)
full_no_titles = (r.json_body[0].get("count") if isinstance(r.json_body, list) and r.json_body else None)
print(f"  full set WITH buyer-title filter:    {full_with_titles}")
print(f"  full set WITHOUT buyer-title filter: {full_no_titles}")

print("\n--- samples of the suspect narrow terms ---")
for label, extra in [
    ('name "rolling"', {"companyNameIncludes": ["rolling"]}),
    ('keyword "rolling papers"', {"companyKeywordIncludes": ["rolling papers"]}),
    ('keyword "smoking accessories"', {"companyKeywordIncludes": ["smoking accessories"]}),
    ('name "smoke shop"', {"companyNameIncludes": ["smoke shop"]}),
]:
    items = sample(extra, 8)
    print(f"\n  [{label}] {len(items)} sampled:")
    for it in items:
        print(f"    {str(it.get('companyName'))[:34]!r:36} | {str(it.get('title'))[:34]!r:36} | {it.get('email')}")

print("\n--- WITHOUT 'rolling' as a company-name term (companyKeywordIncludes unchanged) ---")
narrowed_names = [n for n in kw.company_name_includes if n != "rolling"]
narrowed = count({"companyKeywordIncludes": kw.company_keyword_includes, "companyNameIncludes": narrowed_names})
print(f"  full set count with 'rolling' removed from names: {narrowed}  (vs {full_with_titles} with it)")
