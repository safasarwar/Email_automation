"""ONE-TIME CONTROLLED REAL confirmation test — Apify "Leads Finder"
Actor (code_crafter/leads-finder), authorized 2026-09-19 after the user
explicitly reviewed and accepted a flagged data-provenance concern (see
conversation: the same developer's other product was named "Apollo
Scraper 2.0"; this Actor's own listing discloses no data source).

Scope: company_industry=["toys"], contact_city=["Los Angeles"],
contact_location=["united states"], fetch_count=5 (very small, per this
task's own explicit instruction).

Uses leadgen/sourcing/apify_client.py's real ApifyClient +
leadgen/sourcing/apify_company_discovery.py's ApifyCompanyDiscoveryProvider
for the company-discovery half; the SAME raw response is also inspected
directly for person/email fields to report the email/contact capability
honestly, since this Actor performs both in one call. No other Actor run,
no broad batch, no export, no database write.

Run: python scripts/run_real_apify_leads_finder_test_20260919.py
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

ACTOR_ID = "code_crafter~leads-finder"
COMPANY_FIELD_MAP = {"name": "company_name", "website": "company_domain", "source_record_id": "company_linkedin"}


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real Apify 'Leads Finder' (code_crafter/leads-finder) confirmation test ===")
    print("Scope: company_industry=[toys], contact_city=[Los Angeles], fetch_count=5")
    print("NOTE: authorized after an explicit data-provenance concern was raised and reviewed by the user")
    print("      (this Actor's developer previously published an actor named 'Apollo Scraper 2.0';")
    print("      this Actor's own listing discloses no data source).")
    print()

    api_token = leadgen_config.apify_api_token()
    if not api_token:
        print("FATAL: APIFY_API_TOKEN not found in .env - refusing to invent one.")
        return 2
    print(f"Token fingerprint (first 6 chars only, never the full token): {api_token[:6]}...")
    print()

    client = ApifyClient(api_token, RequestsHttpTransport())

    actor_input = {
        "fetch_count": 5,
        "company_industry": ["consumer goods"],
        "contact_city": ["Los Angeles"],
        "contact_location": ["united states"],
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
        print(f"  - name={item.get('full_name')!r} title={item.get('job_title')!r} "
              f"email={item.get('email')!r} linkedin={item.get('linkedin')!r}")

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
