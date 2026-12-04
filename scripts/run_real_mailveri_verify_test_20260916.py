"""ONE-TIME CONTROLLED REAL confirmation test — MailVeri email verification,
5TH RE-CHECK (authorized 2026-09-16, user asked to "check if mailveri's api
key is working" again, no other changes mentioned).

Makes EXACTLY ONE real MailVeri API call, same target email as every prior
confirmation test in this project (lauren.ireland@summerfridays.com), same
documented endpoint (deliberately not changed — no endpoint guessing). No
Hunter, Abstract, sourcing, MCP, or Google Sheets call is made anywhere in
this script.

This is NOT a reusable entrypoint. Calls
leadgen.verification.mailveri_verify.MailVeriVerificationProvider directly,
bypassing leadgen/common/cost_policy.py's gate entirely — same precedent as
every other real confirmation script in this project.
config/cost_policy.yaml's mailveri_email_verification entry stays
enabled: false. Does NOT call repository.update_lead() anywhere.

Run: python scripts/run_real_mailveri_verify_test_20260916.py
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

from leadgen.campaigns.loader import load_cost_policy
from leadgen.common.provider_status import ProviderStatus
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.mailveri_verify import (
    BASE_URL,
    MAILVERI_VERIFICATION_STATUS_MAPPING,
    MailVeriVerificationProvider,
    RequestsHttpTransport,
)
from leadgen.verification.status import map_provider_status

TARGET_EMAIL = "lauren.ireland@summerfridays.com"
PRIOR_MAILVERI_RESULTS = [
    "2026-09-09 (key #1): HTTP 404, empty body",
    "2026-09-10 (key #2/new): HTTP 404, empty body",
    "2026-09-11 (corrected env var name, same key #2 value): HTTP 404, empty body",
    "2026-09-11 (direct curl, literal header format): HTTP 404, body \"API 404: Not Found\"",
]


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real MailVeri email verification RE-CHECK (5th attempt) ===")
    print(f"Target: {TARGET_EMAIL} (same real lead used for every prior confirmation test)")
    print()

    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("mailveri_email_verification")
    print("=== Current MailVeri provider configuration ===")
    print(f"  mailveri_email_verification: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls MailVeriVerificationProvider's transport DIRECTLY, bypassing the")
    print("cost_policy gate on purpose (same precedent as every other real confirmation test) —")
    print("config/cost_policy.yaml stays enabled: false; nothing here changes that.")
    print()

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)
    init_db(conn)

    print("=== Confirm target lead is real, already in the project's data ===")
    lead = repository.find_lead_by_email(conn, TARGET_EMAIL)
    if lead is None:
        print(f"FATAL: {TARGET_EMAIL} not found in the real database — refusing to invent a target.")
        conn.close()
        return 2
    print(f"  lead_id={lead.lead_id} company_domain={lead.company_domain} "
          f"current email_verification_status={lead.email_verification_status!r}")
    print()

    candidate_names = ["MAILVERI_API_KEY", "Mailveri_API_KEY"]
    api_key = None
    used_name = None
    for name in candidate_names:
        if os.environ.get(name):
            api_key = os.environ[name]
            used_name = name
            break
    if not api_key:
        print(f"FATAL: no MailVeri API key found under any of {candidate_names} — refusing to invent one.")
        conn.close()
        return 2
    print(f"Implementation confirmed reading env var: {used_name}")
    print(f"Key fingerprint (first 6 chars only, never the full key): {api_key[:6]}...")
    print()

    # --- the ONE, and only, real call ------------------------------------
    print(f"=== Making the ONE real call: GET {BASE_URL}?email={TARGET_EMAIL} (Authorization: Bearer ***) ===")
    print("(same documented endpoint as every prior test — NOT changed)")

    raw_transport = RequestsHttpTransport()
    raw_response = raw_transport.request(
        "GET", BASE_URL, params={"email": TARGET_EMAIL}, headers={"Authorization": f"Bearer {api_key}"}
    )
    print()
    print("=== Raw HTTP response ===")
    print(f"  status_code: {raw_response.status_code}")
    print(f"  json_body:   {json.dumps(raw_response.json_body, indent=2) if raw_response.json_body else raw_response.json_body}")

    from leadgen.verification.mailveri_verify import _classify_status
    from leadgen.verification.email_verify import VerificationCallResult

    status = _classify_status(raw_response.status_code)
    if status != ProviderStatus.AVAILABLE:
        result = VerificationCallResult(provider_status=status.value, reason=f"http_{raw_response.status_code}")
    else:
        body = raw_response.json_body or {}
        raw_status = body.get("status")
        if not raw_status:
            result = VerificationCallResult(provider_status=ProviderStatus.AVAILABLE.value, raw_status=None, reason="no_status_field_returned")
        else:
            result = VerificationCallResult(provider_status=ProviderStatus.AVAILABLE.value, raw_status=raw_status, reason=f"mailveri_status={raw_status}")

    print()
    print("=== Provider-interpreted VerificationCallResult ===")
    print(f"  provider_status: {result.provider_status}")
    print(f"  raw_status:      {result.raw_status}")
    print(f"  reason:          {result.reason}")

    print()
    print("=== Authentication assessment ===")
    if raw_response.status_code == 401:
        print("  Key was REJECTED as unauthorized (401).")
    elif raw_response.status_code == 404:
        print("  404 means the ROUTE was not found, not that the key was rejected - cannot confirm")
        print("  authentication success or failure from this response alone.")
    elif raw_response.status_code == 200:
        print("  Key was ACCEPTED - request succeeded.")
    else:
        print(f"  Inconclusive for this status code ({raw_response.status_code}).")

    mapped = None
    if result.raw_status:
        mapped = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
        print()
        print(f"  maps to internal status (existing mapping, unchanged): {mapped.value}")
    elif result.provider_status != ProviderStatus.AVAILABLE.value:
        print()
        print(f"  call did not succeed - provider_status={result.provider_status!r} - cannot map to any internal status")

    print()
    print("=== Comparison against every prior real MailVeri confirmation test on this same email ===")
    for prior in PRIOR_MAILVERI_RESULTS:
        print(f"  {prior}")
    print(f"  2026-09-16 (this run): HTTP {raw_response.status_code}, raw_status={result.raw_status}")

    print()
    print("=== Safe-to-enable determination ===")
    if mapped is not None and mapped.value == "verified":
        print("  This raw_status DOES map to VERIFIED under the existing mapping.")
    elif result.raw_status is not None:
        print("  This raw_status does NOT map to VERIFIED under the existing mapping - correctly non-exportable.")
    else:
        print("  No usable raw_status was returned - provider/endpoint still not confirmed working.")
    print("  config/cost_policy.yaml's mailveri_email_verification entry was NOT modified by this script.")

    print()
    print("=== IMPORTANT: this script did NOT modify the real lead's stored verification state ===")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
