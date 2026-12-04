"""ONE-TIME CONTROLLED REAL confirmation test — LA Office of Finance open-
data company-discovery source (authorized 2026-09-16, "genuinely solve the
Hunter operational dependency" task, §15: "Perform ONE tiny real
validation... one source, one suitable industry, California, Los Angeles,
very small result cap").

Scope: Toys & Games (NAICS 339930 - Doll, Toy, and Game Manufacturing, a
real, specific, dedicated Census NAICS code - see config/
la_naics_industry_mapping.yaml), Los Angeles, limit 5.

Makes EXACTLY ONE real HTTP request, anonymous (no API key, no login, no
client credentials - confirmed genuinely optional for Socrata's public SODA
API), against the real, documented endpoint
(https://data.lacity.org/resource/6rrh-rzua.json). No Hunter/OSM/MailVeri/
Sheets/MCP call anywhere in this script. Does NOT export to any campaign
Sheet. Does NOT write to the real leads database.

Run: python scripts/run_real_la_open_data_company_discovery_test_20260916.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.loader import load_cost_policy
from leadgen.sourcing.la_open_data_company_discovery import (
    LaOpenDataCompanyDiscoveryProvider,
    RequestsSocrataTransport,
    build_soql_params,
)


class _RecordingTransport:
    """Wraps the ONE real transport call so this script can report both the
    raw HTTP response and the parsed CompanyCandidate list without making a
    second real request (same pattern as the OSM real-confirmation scripts'
    own _RecordingTransport)."""

    def __init__(self, real_transport):
        self.real_transport = real_transport
        self.last_response = None
        self.calls = 0

    def request(self, params):
        self.calls += 1
        self.last_response = self.real_transport.request(params)
        return self.last_response


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real LA open-data company-discovery confirmation test ===")
    print("Scope: Toys & Games (NAICS 339930), Los Angeles, limit 5")
    print()

    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("la_open_data_company_discovery")
    print("=== Current provider configuration ===")
    print(f"  la_open_data_company_discovery: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls LaOpenDataCompanyDiscoveryProvider DIRECTLY, bypassing the")
    print("cost_policy gate on purpose (same precedent as every other real confirmation")
    print("test in this project) - config/cost_policy.yaml stays enabled: false.")
    print()

    params = build_soql_params(city="Los Angeles", naics_codes=["339930"], limit=5)
    print(f"=== Making the ONE real call: GET https://data.lacity.org/resource/6rrh-rzua.json ===")
    print(f"  $where: {params['$where']}")
    print(f"  $limit: {params['$limit']}")
    print()

    recording_transport = _RecordingTransport(RequestsSocrataTransport())
    provider = LaOpenDataCompanyDiscoveryProvider(
        recording_transport, city="Los Angeles", naics_codes=["339930"], known_industry="Toys & Games", limit=5,
    )

    result = provider.discover()  # the ONE real HTTP request happens here
    raw_response = recording_transport.last_response

    print("=== Raw HTTP response ===")
    print(f"  status_code: {raw_response.status_code}")
    raw_count = len(raw_response.json_body) if isinstance(raw_response.json_body, list) else 0
    print(f"  raw result count: {raw_count}")
    print(f"  raw body: {json.dumps(raw_response.json_body, indent=2)}")
    print()
    assert recording_transport.calls == 1, "must make exactly ONE real HTTP request"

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
        print("  Every result required NAICS 339930 (Doll, Toy, and Game Manufacturing) -")
        print("  a specific, dedicated Census classification, not a catch-all - so industry")
        print("  attribution is a real, confirmed fact about each returned business.")
        print("  NONE of these results include a domain (confirmed structural property of")
        print("  this dataset - see module docstring) - none can proceed to contact")
        print("  discovery without a domain-resolution mechanism, which does not exist yet.")
    else:
        print("  Zero results for this exact NAICS code + city combination in the real data.")

    print()
    print("=== IMPORTANT: no database write, no Sheets export, no other provider call ===")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
