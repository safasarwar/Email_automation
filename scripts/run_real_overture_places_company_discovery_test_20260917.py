"""ONE-TIME CONTROLLED REAL confirmation test — Overture Places company-
discovery source (authorized 2026-09-17, "make Hunter a preferred, not
required, company-discovery source" task, §15: "Perform exactly ONE tiny
real Overture query... one industry/category with a defensible mapping,
California, Los Angeles, very small result limit").

Scope: Toys & Games (toy_store — a real, confirmed Overture
categories.primary value, see config/overture_industry_mapping.yaml), a
small central-LA bounding box (the same one used during this task's own
category-confirmation research), limit 5.

Uses the ACTUAL shipped OverturePlacesCompanyDiscoveryProvider +
PyArrowOverturePlacesTransport (leadgen/sourcing/
overture_places_company_discovery.py) end to end. Makes real, anonymous
(no API key, no AWS account) reads against Overture's public S3 bucket —
no Hunter, Abstract, MailVeri, LA-open-data, or Sheets call anywhere in
this script. Does NOT export to any campaign Sheet. Does NOT write to the
real leads database.

Run: python scripts/run_real_overture_places_company_discovery_test_20260917.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.loader import load_cost_policy, load_overture_geography_bbox, load_overture_industry_mapping
from leadgen.sourcing.overture_places_company_discovery import (
    OverturePlacesCompanyDiscoveryProvider,
    PyArrowOverturePlacesTransport,
)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real Overture Places company-discovery confirmation test ===")
    print("Scope: Toys & Games (toy_store), central Los Angeles, limit 5")
    print()

    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("overture_places_company_discovery")
    print("=== Current provider configuration ===")
    print(f"  overture_places_company_discovery: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls OverturePlacesCompanyDiscoveryProvider DIRECTLY, bypassing the")
    print("cost_policy gate on purpose (same precedent as every other real confirmation test")
    print("in this project) - config/cost_policy.yaml stays enabled: false.")
    print()

    industry_mapping = load_overture_industry_mapping(config_dir / "overture_industry_mapping.yaml")
    bbox_config = load_overture_geography_bbox(config_dir / "overture_geography_bbox.yaml")
    categories = industry_mapping.mapping["Toys & Games"]
    la_bbox = bbox_config.bbox["Los Angeles"]
    # A smaller central-LA slice within the full city bbox - the full
    # city-limits bbox hit repeated real transient S3 network errors during
    # this task's own research (see module docstring); this smaller slice
    # is still bounded by the real, config-driven city bbox, not invented.
    bbox = (-118.2650, 34.0350, -118.2350, 34.0600)

    print(f"=== Making the ONE real, formal validation query ===")
    print(f"  categories: {categories}")
    print(f"  bbox: {bbox}")
    print(f"  limit: 5")
    print()

    transport = PyArrowOverturePlacesTransport()
    provider = OverturePlacesCompanyDiscoveryProvider(
        transport, bbox=bbox, categories=categories, known_industry="Toys & Games",
        country="United States", limit=5,
    )

    result = provider.discover()

    print("=== Parsed CompanyDiscoveryResult ===")
    print(f"  status: {result.status}")
    print(f"  usable company count: {len(result.companies)}")
    for company in result.companies:
        print(f"  - name={company.name!r} domain={company.domain!r} "
              f"source_record_id={company.source_record_id!r} country={company.country!r} "
              f"industry={company.industry!r}")

    print()
    print("=== B2B quality observations (manual inspection) ===")
    if result.companies:
        with_domain = [c for c in result.companies if c.domain]
        print(f"  {len(with_domain)}/{len(result.companies)} results carried a usable, normalized website/domain.")
        print("  Every result required categories.primary == 'toy_store' AND confidence >= "
              "0.5 (this module's conservative floor) AND operating_status != a confirmed-closed value.")
    else:
        print("  Zero results cleared this query's filters in this exact bbox.")

    print()
    print("=== IMPORTANT: no database write, no Sheets export, no other provider call ===")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
