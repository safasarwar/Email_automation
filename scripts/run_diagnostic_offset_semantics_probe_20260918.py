"""READ-ONLY diagnostic (2026-09-18): does `customOffset` behave as a real,
deterministic pagination cursor for the pipelinelabs leads-finder Actor
when combined with `resetProgress: true`? Small (3-lead) real calls only;
no pipeline run, no DB writes. Prints results; used to decide how the
keyword source should paginate.

Run: python scripts/run_diagnostic_offset_semantics_probe_20260918.py
"""

from __future__ import annotations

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
from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport  # noqa: E402

token = leadgen_config.apify_api_token()
config_dir = REPO_ROOT / "config"
_, campaigns = load_campaigns(config_dir / "campaigns.yaml")
with open(config_dir / "apify_actors.yaml", "r", encoding="utf-8") as fh:
    actor_cfg = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]
actor_id = actor_cfg["actor_id"]
client = ApifyClient(token, RequestsHttpTransport())
kw = next(c for c in campaigns if c.campaign_id == "camp-06").leadsfinder_keywords


def call(label, extra, n=3):
    inp = {
        "companyMatchMode": "any", "emailStatusIncludes": ["verified"],
        "personLocationCountryIncludes": ["United States"],
        "companyKeywordIncludes": kw.company_keyword_includes,
        "companyNameIncludes": kw.company_name_includes,
        "totalResults": n, **extra,
    }
    r = client.run_actor_sync_get_dataset_items(actor_id, inp, max_items=n, max_total_charge_usd=1.0)
    emails = []
    for it in (r.json_body if isinstance(r.json_body, list) else []):
        emails.append("DIAG:" + str(it.get("status")) if it.get("recordType") == "diagnostic" else it.get("email"))
    print(f"{label}: {emails}")
    return emails


a = call("E1 reset+offset30", {"resetProgress": True, "customOffset": 30})
b = call("E2 reset+offset30 (repeat)", {"resetProgress": True, "customOffset": 30})
c = call("E3 reset+offset33", {"resetProgress": True, "customOffset": 33})
d = call("E4 reset+offset0", {"resetProgress": True})
print("deterministic (E1==E2):", a == b)
print("offset honored (E1 != E4):", a != d, "| E3 disjoint from E1:", not (set(a) & set(c)))

conn = sqlite3.connect(str(REPO_ROOT / "data" / "leadgen.db"))
rows = conn.execute(
    "SELECT l.email, ls.ingested_at FROM lead_sources ls JOIN leads l ON l.lead_id=ls.lead_id "
    "WHERE ls.source='apify_keyword_leads_finder' AND ls.raw_payload_json LIKE '%camp-06%' ORDER BY ls.ingested_at"
).fetchall()
byemail: dict = {}
for e, t in rows:
    byemail.setdefault(e, []).append(t[:10])
for lbl, lst in [("E1", a), ("E3", c), ("E4", d)]:
    print(lbl, "prior ingest dates:", [(e, byemail.get(e)) for e in lst])
