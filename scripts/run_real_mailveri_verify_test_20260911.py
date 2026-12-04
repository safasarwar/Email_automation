"""ONE-TIME CONTROLLED REAL confirmation test — MailVeri email verification,
RETEST WITH THE CORRECTED `.env` VARIABLE NAME (authorized 2026-09-11).

The user corrected the `.env` variable holding the MailVeri credential from
`Mailveri_API_KEY` (mixed case) to exactly `MAILVERI_API_KEY`, believing the
prior name might have caused the 2026-09-09/2026-09-10 HTTP 404 results.

IMPORTANT PRE-CALL FINDING (see the printed diagnostic below): this
project's `os.environ.get(name)` lookups already ran on Windows, where the
OS's environment mapping is itself case-insensitive — `os.environ.get(
"MAILVERI_API_KEY")` already matched the old `Mailveri_API_KEY` entry on
both prior runs (confirmed by their own printed `used_name`). The corrected
`.env` line's VALUE is BYTE-IDENTICAL to what was already used in the
2026-09-10 test (only the variable's spelling/case changed, not its
content). This call is therefore expected, on pure mechanics, to reproduce
the same result as before — this script still performs it for real, as
explicitly instructed, rather than skipping it on that prediction, and
reports plainly whether that expectation held.

Makes EXACTLY ONE real MailVeri API call, same target email as every prior
confirmation test in this project (lauren.ireland@summerfridays.com), same
documented endpoint (deliberately not changed — no endpoint guessing). No
Hunter, Abstract, sourcing, or Google Sheets call is made anywhere in this
script.

This is NOT a reusable entrypoint. Calls
leadgen.verification.mailveri_verify.MailVeriVerificationProvider directly,
bypassing leadgen/common/cost_policy.py's gate entirely — same precedent as
every other real confirmation script in this project.
config/cost_policy.yaml's mailveri_email_verification entry stays
enabled: false. Does NOT call repository.update_lead() anywhere.

Run: python scripts/run_real_mailveri_verify_test_20260911.py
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
HUNTER_STANDALONE_RESULT = "accept_all"  # recorded 2026-09-06
ABSTRACT_RESULT = "deliverable"  # recorded 2026-09-07
PRIOR_MAILVERI_RESULTS = [
    "2026-09-09 (Mailveri_API_KEY, key #1): HTTP 404, empty body",
    "2026-09-10 (Mailveri_API_KEY, key #2/new): HTTP 404, empty body",
]


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real MailVeri email verification RETEST (corrected env var name) ===")
    print(f"Target: {TARGET_EMAIL} (same real lead used for every prior confirmation test)")
    print()

    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("mailveri_email_verification")
    print("=== Current MailVeri provider configuration ===")
    print(f"  mailveri_email_verification: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls MailVeriVerificationProvider DIRECTLY, bypassing the cost_policy")
    print("gate on purpose (same precedent as every other real confirmation test) —")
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

    # This task's exact required name, checked FIRST. Mailveri_API_KEY is
    # kept as a defensive fallback only (harmless - the .env line has been
    # corrected and no longer uses that casing).
    candidate_names = ["MAILVERI_API_KEY", "Mailveri_API_KEY"]
    api_key = None
    used_name = None
    raw_env_names_present = [n for n in ("MAILVERI_API_KEY", "Mailveri_API_KEY") if n in os.environ]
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
    print(f"os.environ keys literally present (case as loaded) matching either candidate: {raw_env_names_present}")
    print(f"Key fingerprint (first 6 chars only, never the full key): {api_key[:6]}...")
    print()
    print("NOTE: Windows' os.environ is case-insensitive, so the prior scripts' lookup of")
    print("\"MAILVERI_API_KEY\" already matched the old \"Mailveri_API_KEY\" .env line by value -")
    print("this key's VALUE has NOT changed since the 2026-09-10 test, only its .env spelling has.")
    print("This call is expected to reproduce the same result on pure mechanics; proceeding for real anyway.")
    print()

    # --- the ONE, and only, real call ------------------------------------
    print(f"=== Making the ONE real call: GET {BASE_URL}?email={TARGET_EMAIL} (Authorization: Bearer ***) ===")
    print("(same documented endpoint as the 2026-09-09/2026-09-10 tests - NOT changed)")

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

    print()
    print("=== Other useful fields in the raw response (quality/risk, quota hints) ===")
    body = raw_response.json_body or {}
    if isinstance(body, dict) and body:
        for key, value in body.items():
            print(f"  {key}: {value}")
    else:
        print("  (empty body - no quality/risk/quota fields available)")

    mapped = None
    if result.raw_status:
        mapped = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
        print()
        print(f"  maps to internal status (existing mapping, unchanged): {mapped.value}")
    elif result.provider_status != ProviderStatus.AVAILABLE.value:
        print()
        print(f"  call did not succeed - provider_status={result.provider_status!r} - cannot map to any internal status")

    print()
    print("=== Comparison against every prior real confirmation test on this same email ===")
    print(f"  Hunter standalone verifier (2026-09-06): {HUNTER_STANDALONE_RESULT}")
    print(f"  Abstract API (2026-09-07):               {ABSTRACT_RESULT}")
    for prior in PRIOR_MAILVERI_RESULTS:
        print(f"  MailVeri {prior}")
    print(f"  MailVeri (this run, corrected env var name): HTTP {raw_response.status_code}, raw_status={result.raw_status}")

    print()
    print("=== Did correcting the env var name change anything? ===")
    if raw_response.status_code == 404:
        print("  NO - still HTTP 404, exactly as predicted (the key value was already identical;")
        print("  only its .env spelling changed, and this project's lookup was already")
        print("  case-insensitive on Windows). This confirms the failure was never caused by the")
        print("  variable name/casing - it is the endpoint route itself.")
    else:
        print(f"  YES - a genuinely different outcome (HTTP {raw_response.status_code}) than the prior two tests.")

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
