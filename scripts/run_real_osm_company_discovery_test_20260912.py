"""ONE-TIME CONTROLLED REAL confirmation test — OSM Overpass company
discovery (authorized 2026-09-12), the company-discovery FALLBACK's own
real confirmation call, exactly mirroring the precedent every other
provider in this project went through (Hunter standalone 2026-09-06,
Abstract 2026-09-07, MailVeri 2026-09-09/10/11) before being considered for
activation.

Makes EXACTLY ONE real Overpass API request, using the EXISTING, unmodified
leadgen.sourcing.osm_company_discovery.OsmOverpassCompanyDiscoveryProvider
and RequestsOverpassTransport — no new query implementation, no change to
the adapter. A thin RECORDING wrapper around RequestsOverpassTransport is
used ONLY so this script can report both the raw element count and the
usable (post-filter) company count from the SAME single real response —
it makes no additional real request of its own; it just remembers what the
one real call returned.

Smallest possible scope:
  - ONE canonical industry already confirmed-mapped to OSM: "Vape &
    E-Cigarette" -> shop=e-cigarette (config/osm_industry_mapping.yaml)
  - the current configured rollout location: Los Angeles, California
  - a small result cap (10) — Overpass's own `out center 10;` clause caps
    this WITHIN the one request; there is no pagination to perform

No Hunter, Abstract, or MailVeri call is made anywhere in this script. No
database write, no Google Sheets write, no repository.insert_lead() call —
this is read-only diagnostics only. The returned companies are NOT
exported, NOT persisted, and NOT used to modify any production lead or
verification state.

Run: python scripts/run_real_osm_company_discovery_test_20260912.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import load_osm_industry_mapping
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.osm_company_discovery import (
    BASE_URL,
    OsmOverpassCompanyDiscoveryProvider,
    RequestsOverpassTransport,
    build_overpass_query,
)

CANONICAL_INDUSTRY = "Vape & E-Cigarette"
CITY = "Los Angeles"
STATE = "CA"
COUNTRY = "United States"
RESULT_LIMIT = 10


class _RecordingTransport:
    """Wraps the ONE real RequestsOverpassTransport call so this script can
    inspect the raw response afterward — makes NO additional real request
    of its own; `real_transport.request()` is called exactly once, here."""

    def __init__(self, real_transport):
        self.real_transport = real_transport
        self.last_response = None

    def request(self, query: str):
        self.last_response = self.real_transport.request(query)
        return self.last_response


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real OSM Overpass company-discovery confirmation test ===")
    print(f"Scope: industry={CANONICAL_INDUSTRY!r}, city={CITY!r}, state={STATE!r}, "
          f"country={COUNTRY!r}, limit={RESULT_LIMIT}")
    print("Exactly ONE real request. No Hunter/Abstract/MailVeri call. No DB/Sheets write.")
    print()

    config_dir = REPO_ROOT / "config"
    osm_mapping = load_osm_industry_mapping(config_dir / "osm_industry_mapping.yaml")
    shop_tags = osm_mapping.mapping.get(CANONICAL_INDUSTRY)
    if not shop_tags:
        print(f"FATAL: {CANONICAL_INDUSTRY!r} has no confirmed OSM mapping in config/osm_industry_mapping.yaml")
        return 2
    print(f"Confirmed OSM tag(s) for this industry: {shop_tags}")
    print()

    query = build_overpass_query(city=CITY, shop_tags=shop_tags, limit=RESULT_LIMIT)
    print("=== Exact Overpass QL query (built by the EXISTING, unmodified adapter) ===")
    print(query)
    print()

    recorder = _RecordingTransport(RequestsOverpassTransport())
    provider = OsmOverpassCompanyDiscoveryProvider(
        recorder, city=CITY, country=COUNTRY, shop_tags=shop_tags,
        known_industry=CANONICAL_INDUSTRY, limit=RESULT_LIMIT,
    )

    print(f"=== Making the ONE real call: POST {BASE_URL} ===")
    result = provider.discover()

    raw = recorder.last_response
    print()
    print("=== Raw HTTP response ===")
    print(f"  status_code: {raw.status_code}")

    print()
    print("=== Result (via the EXISTING, unmodified adapter's own parsing) ===")
    print(f"  status: {result.status}")

    if result.status != ProviderStatus.AVAILABLE:
        print("Call did not succeed - no further quality inspection possible from this response.")
        return 0

    elements = (raw.json_body or {}).get("elements") or []
    print(f"  raw OSM elements returned: {len(elements)}")
    print(f"  usable companies (has both a name AND a real website -> domain): {len(result.companies)}")
    print()

    print("=== Usable companies (what the adapter actually produces) ===")
    for i, company in enumerate(result.companies, 1):
        print(f"  [{i}] name={company.name!r} domain={company.domain!r} "
              f"source={company.source!r} industry={company.industry!r} country={company.country!r}")
    if not result.companies:
        print("  (none)")
    print()

    usable_domains = {c.domain for c in result.companies}
    print("=== Every raw element's shop-relevance signal (name + shop tag + whether it had a usable website) ===")
    print("(no personal data - OSM shop nodes carry business name/category/address tags only, never individuals)")
    for i, element in enumerate(elements, 1):
        tags = element.get("tags") or {}
        name = tags.get("name") or "(no name tag)"
        shop_tag = tags.get("shop") or "(no shop tag)"
        has_website = bool(tags.get("website") or tags.get("contact:website"))
        print(f"  [{i}] name={name!r} shop={shop_tag!r} had_usable_website={has_website}")
    if not elements:
        print("  (no raw elements returned at all)")

    print()
    print("=== IMPORTANT: no data was written anywhere ===")
    print("(no repository.insert_lead(), no Google Sheets append_row(), no cost_policy/config changed)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
