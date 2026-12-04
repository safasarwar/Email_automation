"""ONE-TIME INVESTIGATIVE CALL - 2026-09-09. NOT a pipeline change, NOT
wired into cost_policy.yaml, NOT touching leads/campaign_assignments or
any other pipeline table. Purely inspects the real output schema of the
Apify actor "malonestar/city-business-license-leads" (City Business
License Leads - official municipal open-data/Socrata portals: Chicago, LA,
SF, NYC, Seattle - the same open-data model already approved for this
project's existing LA Open Data integration, see leadgen/sourcing/
la_open_data_company_discovery.py).

Deliberately does NOT filter by NAICS: config/la_naics_industry_mapping.yaml
already documents that candles have no dedicated NAICS code (only the
broad 339999 catch-all, covering dozens of unrelated goods) - using it here
would produce an unreliable mix, not real evidence, violating this
project's "known industry must be a fact, not an inference" rule. Filters
by business NAME containing "candle" instead - a specific, real signal.

Uses the EXACT SAME leadgen.sourcing.apify_client.ApifyClient the rest of
this project already uses, with Apify's own server-side max_total_charge_
usd hard cap (set here to $0.10 - the actor's own published price of
$3.30/1,000 results makes a 20-result call cost about $0.066) so this
cannot overspend regardless of what the actor actually charges.

Run: python scripts/run_apify_business_license_actor_test_20260909.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport  # noqa: E402

ACTOR_ID = "malonestar~city-business-license-leads"  # Apify REST API uses ~ not / between owner and actor name
MAX_ITEMS = 20
MAX_TOTAL_CHARGE_USD = 0.10  # hard cap - real safety net, not just a request


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    token = leadgen_config.apify_api_token()
    if not token:
        print("FATAL: APIFY_API_TOKEN not configured.")
        return 2

    client = ApifyClient(token, RequestsHttpTransport())

    actor_input = {
        "name": "candle",
        "since": "2015-01-01",
        "onlyNewLicenses": False,
        "onlyActiveLicenses": True,
        "maxResults": MAX_ITEMS,
    }
    print(f"=== Investigative call: {ACTOR_ID} ===")
    print(f"Input: {json.dumps(actor_input)}")
    print(f"max_items={MAX_ITEMS} max_total_charge_usd={MAX_TOTAL_CHARGE_USD} (hard server-side cap)")

    response = client.run_actor_sync_get_dataset_items(
        ACTOR_ID, actor_input, max_items=MAX_ITEMS, max_total_charge_usd=MAX_TOTAL_CHARGE_USD,
    )

    print(f"\nHTTP status: {response.status_code}")
    body = response.json_body
    if not isinstance(body, list):
        print("Raw response body (not a list - showing as-is):")
        print(json.dumps(body, indent=2)[:3000])
        return 0

    print(f"Real items returned: {len(body)}\n")
    for i, item in enumerate(body, 1):
        print(f"--- item {i} ---")
        print(json.dumps(item, indent=2))

    if not body:
        print("Zero real results for name-contains-'candle' across all five covered cities.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
