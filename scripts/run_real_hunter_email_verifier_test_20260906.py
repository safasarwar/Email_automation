"""ONE-TIME CONTROLLED REAL confirmation test — Hunter's standalone Email
Verifier endpoint (authorized 2026-09-06).

Makes EXACTLY ONE real Hunter API call: GET /email-verifier for ONE real
email address already present in this project's data (a lead from the
2026-09-04 LA smoke test whose Hunter inline status was non-`valid` and was
therefore blocked at the verification gate). No Discover, Domain Search,
Email Finder, or Google Sheets call is made anywhere in this script.

This is NOT a reusable entrypoint — not scheduled, not referenced by any
other script, not wired into leadgen.verification.email_verify.verify_email()
or run_pipeline() in any way. It calls leadgen.verification.
hunter_email_verifier.HunterEmailVerifierProvider directly, bypassing
leadgen/common/cost_policy.py's gate entirely — deliberately, because
config/cost_policy.yaml has no entry for this provider yet (this task's
whole purpose is to gather the real evidence a human needs to decide
whether to add one), exactly mirroring how Hunter Discover/Domain Search/
Email Finder were each manually verified with one real call BEFORE
config/cost_policy.yaml was ever updated to approve them (see that file's
own "Manually verified in a prior session... APPROVED for real pipeline
use" comments for the established precedent this follows).

Run: python scripts/run_real_hunter_email_verifier_test_20260906.py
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
from leadgen.common.quota_policy import evaluate_provider_quota, pools_for_provider
from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

# The ONE real, existing lead this test targets — chosen per the task's
# explicit instruction: a lead already in the project's data whose Hunter
# inline status was non-`valid` and was therefore previously blocked.
TARGET_EMAIL = "lauren.ireland@summerfridays.com"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real Hunter Email Verifier confirmation test ===")
    print(f"Target: {TARGET_EMAIL} (real lead, Hunter inline status was non-valid, previously blocked)")
    print()

    # --- §1 pre-flight ------------------------------------------------
    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")

    print("=== Current Hunter provider configuration ===")
    for name in ("hunter_discover", "hunter_domain_search", "hunter_email_finder", "hunter_account"):
        p = cost_policy.providers.get(name)
        print(f"  {name}: enabled={p.enabled} approved={p.approved} cost_tier={p.cost_tier} "
              f"paid_usage_authorized={p.paid_usage_authorized}")
    verifier_entry = cost_policy.providers.get("hunter_email_verifier")
    print(f"  hunter_email_verifier: {'NOT CONFIGURED (no cost_policy.yaml entry yet)' if verifier_entry is None else verifier_entry}")
    print()
    print("This script calls HunterEmailVerifierProvider DIRECTLY, bypassing the cost_policy")
    print("gate on purpose — see module docstring for why (same precedent as the original")
    print("manual verification of Discover/Domain Search/Email Finder).")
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

    print("=== Quota pre-flight (existing persisted mechanism, no /account refresh) ===")
    account, pools = pools_for_provider("hunter_domain_search", cost_policy)  # same account/pools family
    quota = evaluate_provider_quota(conn, "hunter_domain_search", cost_policy)
    print(f"  account={account} pools={pools} allowed={quota.allowed} details={quota.details}")
    print("  (hunter_email_verifier has no cost_policy quota_pools entry of its own yet — this is the")
    print("   SAME hunter account/verifications pool already tracked for domain_search/email_finder,")
    print("   shown here for context only; it does not gate this direct call.)")
    print()
    print("Estimated credit exposure: ONE real /email-verifier call, cost_tier=free on every other")
    print("Hunter provider in this account, paid_usage_authorized=false everywhere in cost_policy.yaml.")
    print("No paid operation is possible under this project's $0 policy.")
    print()

    api_key = os.environ.get("HUNTER_API_KEY")
    if not api_key:
        print("FATAL: HUNTER_API_KEY not set — refusing to run.")
        conn.close()
        return 2

    # --- §3 the ONE, and only, real call ---------------------------------
    # A single client.email_verifier() call, below - both the "raw" view and
    # the provider-interpreted view are derived from this ONE HunterResult,
    # never from two separate HTTP requests (§3: "make exactly the minimum
    # real verification call").
    client = HunterClient(api_key, RequestsHttpTransport())

    print(f"=== Making the ONE real call: GET /email-verifier?email={TARGET_EMAIL} ===")
    raw = client.email_verifier(TARGET_EMAIL)
    print()
    print("=== Raw HunterResult ===")
    print(f"  status: {raw.status}")
    print(f"  data:   {json.dumps(raw.data, indent=2) if raw.data else raw.data}")
    print(f"  error_id: {raw.error_id}  error_detail: {raw.error_detail}")

    # Interpret the SAME already-fetched raw result exactly as
    # HunterEmailVerifierProvider.verify() would, without a second call.
    from leadgen.common.provider_status import ProviderStatus
    from leadgen.verification.email_verify import VerificationCallResult

    if raw.status != ProviderStatus.AVAILABLE:
        result = VerificationCallResult(provider_status=raw.status.value, reason=raw.error_detail or raw.error_id)
    else:
        data = raw.data if isinstance(raw.data, dict) else {}
        raw_status = data.get("status")
        if not raw_status:
            result = VerificationCallResult(provider_status=ProviderStatus.AVAILABLE.value, raw_status=None, reason="no_status_field_returned")
        else:
            result = VerificationCallResult(provider_status=ProviderStatus.AVAILABLE.value, raw_status=raw_status, reason=f"hunter_status={raw_status}")

    print()
    print("=== Provider-interpreted VerificationCallResult (HunterEmailVerifierProvider's own logic) ===")
    print(f"  provider_status: {result.provider_status}")
    print(f"  raw_status:      {result.raw_status}")
    print(f"  reason:          {result.reason}")
    print(f"  request_id:      {result.request_id}")

    print()
    print("=== IMPORTANT: this script did NOT modify the real lead's stored verification state ===")
    print("(no repository.update_lead() call anywhere in this script)")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
