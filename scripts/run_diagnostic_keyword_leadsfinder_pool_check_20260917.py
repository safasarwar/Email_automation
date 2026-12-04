"""READ-ONLY diagnostic — 2026-09-17. The daily keyword-leads-finder pass
for camp-05/06/07/08 has gone from its usual ~12-15 items/day down to just
1 item/day for all four specialist campaigns simultaneously (started
2026-09-16, still thin 2026-09-17). Investigates WHY: is the Actor's
result pool for each campaign's fixed keyword/company-name search
genuinely near-exhausted at the current persisted offset, or is something
else going on (offset instability, a changed actor response, etc.)?

Makes ONLY real, free/cheap diagnostic calls:
  1. countOnly probe (per the real confirmed Actor input schema —
     `countOnly: true, notCharged: true`) for each campaign's keyword set,
     with NO offset — the Actor's own reported total match count for that
     query, unaffected by how far we've already paged.
  2. A real maxItems=5 pull AT the current persisted offset (tiny, cheap)
     to see exactly what comes back right now.
  3. A real maxItems=5 pull AT OFFSET 0 (same query, from the very start)
     to compare against what a fresh page looks like.

Does NOT call run_pipeline(), does NOT touch leadsfinder_keyword_progress,
does NOT verify/export anything real database write at all except the
Apify budget-pool refresh (read-only account endpoint).

Run: python scripts/run_diagnostic_keyword_leadsfinder_pool_check_20260917.py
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

import yaml  # noqa: E402

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport, refresh_apify_budget_pool  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

TARGET_CAMPAIGNS = ["camp-05", "camp-06", "camp-07", "camp-08"]


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== Keyword leads-finder pool diagnostic: {TARGET_CAMPAIGNS} ===\n")

    token = leadgen_config.apify_api_token()
    if not token:
        print("FATAL: APIFY_API_TOKEN not configured")
        return 2

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    with open(config_dir / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actor_cfg = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]
    actor_id = actor_cfg["actor_id"]
    max_charge = float(actor_cfg.get("max_total_charge_usd", 1.0))

    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)

    client = ApifyClient(token, RequestsHttpTransport())
    status = refresh_apify_budget_pool(conn, client)
    pool = conn.execute(
        "SELECT used, limit_value FROM provider_quota_pools WHERE provider_key='apify' AND pool='monthly_usage_usd_x100'"
    ).fetchone()
    print(f"Apify budget refresh: {status.value}  pool: {dict(zip(('used','limit'), pool)) if pool else 'unknown'}\n")

    for campaign_id in TARGET_CAMPAIGNS:
        campaign = next(c for c in campaigns if c.campaign_id == campaign_id)
        kw = campaign.leadsfinder_keywords
        persisted_offset = repository.get_leadsfinder_keyword_offset(conn, campaign_id)
        print(f"=== {campaign_id} ({kw.stamp_industry}) — persisted offset: {persisted_offset} ===")
        print(f"  company_keyword_includes: {kw.company_keyword_includes}")
        print(f"  company_name_includes:    {kw.company_name_includes}")

        base_input = {
            "companyMatchMode": "any",
            "emailStatusIncludes": ["verified"],
            "personLocationCountryIncludes": ["United States"],
        }
        if kw.company_keyword_includes:
            base_input["companyKeywordIncludes"] = kw.company_keyword_includes
        if kw.company_name_includes:
            base_input["companyNameIncludes"] = kw.company_name_includes

        # 1. countOnly probe, no offset - total pool size for this query.
        count_input = dict(base_input, totalResults=1, countOnly=True, notCharged=True)
        resp = client.run_actor_sync_get_dataset_items(actor_id, count_input, max_items=1, max_total_charge_usd=max_charge)
        print(f"  countOnly probe: status={resp.status_code} body={json.dumps(resp.json_body)[:500]}")

        # 2. tiny real pull AT the current persisted offset.
        at_offset_input = dict(base_input, totalResults=5)
        if persisted_offset > 0:
            at_offset_input["customOffset"] = persisted_offset
        resp2 = client.run_actor_sync_get_dataset_items(actor_id, at_offset_input, max_items=5, max_total_charge_usd=max_charge)
        items2 = resp2.json_body if isinstance(resp2.json_body, list) else []
        print(f"  pull AT offset={persisted_offset}: status={resp2.status_code} items_returned={len(items2)}")
        for it in items2[:3]:
            print(f"    {it.get('companyName')!r} | {it.get('email')!r} | emailStatus={it.get('emailStatus')!r}")

        # 3. tiny real pull AT offset 0 - compare against a fresh page.
        at_zero_input = dict(base_input, totalResults=5)
        resp3 = client.run_actor_sync_get_dataset_items(actor_id, at_zero_input, max_items=5, max_total_charge_usd=max_charge)
        items3 = resp3.json_body if isinstance(resp3.json_body, list) else []
        print(f"  pull AT offset=0: status={resp3.status_code} items_returned={len(items3)}")
        for it in items3[:3]:
            print(f"    {it.get('companyName')!r} | {it.get('email')!r} | emailStatus={it.get('emailStatus')!r}")
        print()

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
