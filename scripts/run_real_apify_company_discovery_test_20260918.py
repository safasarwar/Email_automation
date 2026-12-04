"""ONE-TIME CONTROLLED REAL confirmation test — Apify company-discovery
integration (authorized 2026-09-18, "final production-completion pass"
task, §27: "Exactly ONE real Actor test... one suitable industry,
California, Los Angeles, very small result cap, a free-budget-safe Actor").

IMPORTANT, stated honestly up front: no genuinely suitable, non-redundant,
ToS-compliant company-discovery Actor was confirmed this task (see
config/apify_actors.yaml's header comment and Docs/sourcing/
hunter_industry_mapping_audit.md's 2026-09-18 addendum for the full real
research — Google Maps Actors violate Google's own Maps ToS; OpenStreetMap-
wrapping Actors are ToS-compliant but reproduce data this project already
gets for free directly, with OSM's own B2B suitability already confirmed
unsuitable for this ICP). This script therefore validates ONLY that the
real Apify INTEGRATION works end to end (authentication, triggering a real
Actor run, retrieving its dataset, and the hard budget cap actually being
honored) — it is a connectivity/mechanism confirmation, NOT a claim that
Apify adds new company-discovery value.

Scope: category "toy_shop" (a plausible OSM/Overpass shop=toys equivalent —
relates to this project's real "Toys & Games" ICP industry), city "Los
Angeles", maxResults=5, max_total_charge_usd=0.50 (a generous but still
tiny real cap; the Actor's own documented pricing is ~$1.50/1000 results,
so 5 results costs at most ~$0.01).

Uses the ACTUAL shipped ApifyCompanyDiscoveryProvider + ApifyClient
(leadgen/sourcing/apify_company_discovery.py, apify_client.py) end to end.
No Hunter/Overture/LA-open-data/Minelead/Sheets call anywhere in this
script. Does NOT export to any campaign Sheet. Does NOT write to the real
leads database.

Run: python scripts/run_real_apify_company_discovery_test_20260918.py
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
from leadgen.campaigns.loader import load_cost_policy
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport
from leadgen.sourcing.apify_company_discovery import ApifyCompanyDiscoveryProvider, RealApifyRunner

ACTOR_ID = "logiover~openstreetmap-business-poi-scraper"
FIELD_MAP = {"name": "name", "website": "website", "source_record_id": "osmId"}


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real Apify company-discovery CONNECTIVITY confirmation test ===")
    print("Actor: logiover/openstreetmap-business-poi-scraper (ToS-compliant, OSM/ODbL-backed)")
    print("Scope: category=toy_shop, city=Los Angeles, maxResults=5")
    print("NOTE: this validates the Apify INTEGRATION only - not a claim of new company-discovery value")
    print("      (see this script's own module docstring for the full honest reasoning).")
    print()

    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("apify_company_discovery")
    print("=== Current provider configuration ===")
    print(f"  apify_company_discovery: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls ApifyCompanyDiscoveryProvider DIRECTLY, bypassing the cost_policy")
    print("gate on purpose (same precedent as every other real confirmation test in this project) -")
    print("config/cost_policy.yaml stays cost_tier: paid, paid_usage_authorized: false.")
    print()

    api_token = leadgen_config.apify_api_token()
    if not api_token:
        print("FATAL: APIFY_API_TOKEN not found in .env - refusing to invent one.")
        return 2
    print(f"Token fingerprint (first 6 chars only, never the full token): {api_token[:6]}...")
    print()

    client = ApifyClient(api_token, RequestsHttpTransport())

    print(f"=== Making the ONE real Actor run: POST /v2/acts/{ACTOR_ID}/run-sync-get-dataset-items ===")
    print(f"  maxItems=5 maxTotalChargeUsd=0.50 (Apify's own server-side hard budget cap)")
    print()

    # ONE real call - the raw response is reused for both the diagnostic
    # printout and the parsed CompanyDiscoveryResult below (never a second
    # real request).
    raw_response = client.run_actor_sync_get_dataset_items(
        ACTOR_ID, {"searchMode": "city", "city": "Los Angeles", "categories": ["toy_shop"], "maxResults": 5},
        max_items=5, max_total_charge_usd=0.50,
    )
    print("=== Raw HTTP response (diagnostic) ===")
    print(f"  status_code: {raw_response.status_code}")
    print(f"  body: {raw_response.json_body}")
    print()

    class _ReplayRunner:
        def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
            from leadgen.sourcing.apify_company_discovery import ApifyRunResult
            items = raw_response.json_body if isinstance(raw_response.json_body, list) else None
            return ApifyRunResult(status_code=raw_response.status_code, items=items)

    provider = ApifyCompanyDiscoveryProvider(
        _ReplayRunner(), actor_id=ACTOR_ID,
        actor_input={"searchMode": "city", "city": "Los Angeles", "categories": ["toy_shop"], "maxResults": 5},
        field_map=FIELD_MAP, known_industry="Toys & Games", country="United States",
        max_items=5, max_total_charge_usd=0.50,
    )
    result = provider.discover()

    print("=== Parsed CompanyDiscoveryResult ===")
    print(f"  status: {result.status}")
    print(f"  usable company count: {len(result.companies)}")
    for company in result.companies:
        print(f"  - name={company.name!r} domain={company.domain!r} "
              f"source_record_id={company.source_record_id!r} industry={company.industry!r}")

    print()
    print("=== Cost/budget observations ===")
    print("  Apify's run-sync-get-dataset-items enforces maxTotalChargeUsd server-side - this run")
    print("  could not have exceeded $0.50 regardless of actual per-result pricing. Exact actual")
    print("  cost is visible in the Apify Console's run history for this account, not returned")
    print("  inline by this endpoint.")

    print()
    print("=== IMPORTANT: no database write, no Sheets export, no other provider call ===")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
