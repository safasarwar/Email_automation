"""ONE-TIME CONTROLLED REAL confirmation test — Apify "Leads Finder"
Actor (pipelinelabs/leads-finder-with-emails-apollo-lusha-zoominfo),
authorized 2026-09-19 by explicit user instruction, after flagging the
same category of data-provenance caveat raised for code_crafter/leads-finder
(this actor's page claims an "independent database, not a live scraper" -
an unverified vendor claim, and the same publisher (pipelinelabs) also
lists actors literally named "Lead Scraper - Apollo Zoominfo Lusha").

Scope: companyIndustryIncludes=["consumer goods"],
personLocationCityIncludes=["Los Angeles"],
personLocationCountryIncludes=["United States"], totalResults=5 (very
small, per this task's own explicit instruction).

Uses leadgen/sourcing/apify_client.py's real ApifyClient +
leadgen/sourcing/apify_company_discovery.py's ApifyCompanyDiscoveryProvider
for the company-discovery half; the SAME raw response is inspected
directly for person/email fields to report the email/contact capability.
No other Actor run, no broad batch, no export, no database write.

Run: python scripts/run_real_apify_pipelinelabs_leads_finder_test_20260919.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport
from leadgen.sourcing.apify_company_discovery import ApifyCompanyDiscoveryProvider, ApifyRunResult

ACTOR_ID = "pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo"
COMPANY_FIELD_MAP = {"name": "companyName", "website": "companyWebsite", "source_record_id": "companyLinkedinUrl"}


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real Apify 'Leads Finder' (pipelinelabs/leads-finder-with-emails-apollo-lusha-zoominfo) confirmation test ===")
    print("Scope: companyIndustryIncludes=[consumer goods], personLocationCityIncludes=[Los Angeles], totalResults=5")
    print("NOTE: authorized by explicit user instruction after flagging the same data-provenance")
    print("      caveat class raised for code_crafter/leads-finder (unverified 'independent database' claim).")
    print()

    api_token = leadgen_config.apify_api_token()
    if not api_token:
        print("FATAL: APIFY_API_TOKEN not found in .env - refusing to invent one.")
        return 2
    print(f"Token fingerprint (first 6 chars only, never the full token): {api_token[:6]}...")
    print()

    client = ApifyClient(api_token, RequestsHttpTransport())

    actor_input = {
        "totalResults": 5,
        "companyIndustryIncludes": ["Consumer Goods"],
        "personLocationCityIncludes": ["Los Angeles"],
        "personLocationCountryIncludes": ["United States"],
    }
    print(f"=== Making the ONE real Actor run: POST /v2/acts/{ACTOR_ID}/run-sync-get-dataset-items ===")
    print(f"  input: {actor_input}")
    print(f"  maxItems=5 maxTotalChargeUsd=0.50 (Apify's own server-side hard budget cap)")
    print()

    raw_response = client.run_actor_sync_get_dataset_items(
        ACTOR_ID, actor_input, max_items=5, max_total_charge_usd=0.50,
    )
    print("=== Raw HTTP response ===")
    print(f"  status_code: {raw_response.status_code}")
    print(f"  body: {raw_response.json_body}")
    print()

    class _ReplayRunner:
        def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
            items = raw_response.json_body if isinstance(raw_response.json_body, list) else None
            return ApifyRunResult(status_code=raw_response.status_code, items=items)

    company_provider = ApifyCompanyDiscoveryProvider(
        _ReplayRunner(), actor_id=ACTOR_ID, actor_input=actor_input, field_map=COMPANY_FIELD_MAP,
        known_industry="Toys & Games", country="United States", max_items=5, max_total_charge_usd=0.50,
    )
    company_result = company_provider.discover()

    print("=== Company-discovery capability (parsed via ApifyCompanyDiscoveryProvider) ===")
    print(f"  status: {company_result.status}")
    print(f"  usable company count: {len(company_result.companies)}")
    for c in company_result.companies:
        print(f"  - name={c.name!r} domain={c.domain!r} source_record_id={c.source_record_id!r}")

    print()
    print("=== Email/contact capability (raw field inspection - same response) ===")
    items = raw_response.json_body if isinstance(raw_response.json_body, list) else []
    if not items:
        print("  no items returned - nothing to inspect")
    for item in items:
        print(f"  - item keys: {list(item.keys()) if isinstance(item, dict) else item}")

    print()
    print("=== Cost/budget observations ===")
    print("  Apify's run-sync-get-dataset-items enforces maxTotalChargeUsd server-side - this run")
    print("  could not have exceeded $0.50 regardless of actual per-result pricing ($1.5/1000 leads")
    print("  per the Actor's own documented pricing -> at most ~$0.0075 for 5 leads).")

    print()
    print("=== IMPORTANT: no database write, no Sheets export, no other Actor call ===")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
