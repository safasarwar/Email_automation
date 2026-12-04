"""READ-ONLY, FREE diagnostic (2026-09-18): countOnly + notCharged probes
(no leads returned, no charge) to size how much a per-US-state slice and a
buyer-title filter would narrow each specialist campaign's keyword search.

Run: python scripts/run_diagnostic_slice_counts_probe_20260918.py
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
from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport  # noqa: E402

token = leadgen_config.apify_api_token()
config_dir = REPO_ROOT / "config"
_, campaigns = load_campaigns(config_dir / "campaigns.yaml")
with open(config_dir / "apify_actors.yaml", "r", encoding="utf-8") as fh:
    actor_cfg = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]
actor_id = actor_cfg["actor_id"]
client = ApifyClient(token, RequestsHttpTransport())

STATES = ["California", "Texas", "Florida", "New York"]


def count(kw, extra):
    inp = {
        "companyMatchMode": "any", "emailStatusIncludes": ["verified"],
        "personLocationCountryIncludes": ["United States"],
        "companyKeywordIncludes": kw.company_keyword_includes,
        "companyNameIncludes": kw.company_name_includes,
        "totalResults": 1, "countOnly": True, "notCharged": True, **extra,
    }
    r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=1, max_total_charge_usd=1.0)
    body = r.json_body if isinstance(r.json_body, list) and r.json_body else [{}]
    return body[0].get("count", body[0])


for camp_id in ["camp-05", "camp-08"]:
    camp = next(c for c in campaigns if c.campaign_id == camp_id)
    kw = camp.leadsfinder_keywords
    titles = camp.icp_rules.title_keywords_primary + camp.icp_rules.title_keywords_secondary
    print(f"=== {camp_id} ({kw.stamp_industry}) — {len(titles)} buyer titles ===")
    print("  base                     :", count(kw, {}))
    print("  + buyer titles           :", count(kw, {"personTitleIncludes": titles}))
    for st in STATES:
        print(f"  state={st:<12}        :", count(kw, {"personLocationStateIncludes": [st]}),
              "| +titles:", count(kw, {"personLocationStateIncludes": [st], "personTitleIncludes": titles}))
