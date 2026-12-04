"""ONE-TIME MANUAL TEST — 2026-10-12 "Controlled BounceVerify Verification
Pilot". Not a scheduled entrypoint.

Verifies AT MOST 20 existing candidate leads through the real BounceVerify
Apify Actor (verification_mode="bounceverify_first" wiring, reused verbatim
from scripts.run_pipeline._build_bounceverify_provider()), via the SAME
leadgen.verification.email_verify.verify_email() hard-gate function every
other verification call in this project goes through.

Does NOT call leadgen.pipeline.run_pipeline() at all, so no sourcing,
dedup, scoring, routing, campaign preparation, or export stage runs here,
and no Google Sheet is ever written to. Does NOT touch
allow_local_evidence_export (read-only check that it is still false,
aborts otherwise). Does NOT run discovery of any kind.

Candidates: the same deterministic query the earlier local-only pilot
used (status != 'duplicate', non-empty email, email_verification_status in
('verification_failed', 'unknown')), first 20 by that same order - some of
these 20 already carry email_local_evidence_level='locally_plausible'
from that earlier pilot; re-verifying them is normal verify_email()
behavior (the latest result overwrites the stale one; the append-only
email_verification_chain log still records the prior attempt).

Run: python scripts/run_bounceverify_verification_pilot_20261012.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

import scripts.run_pipeline as pipeline_wiring  # noqa: E402 - real, existing production wiring reused verbatim

from leadgen.campaigns.loader import load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.sourcing.apify_client import select_apify_account  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport as ApifyHttpTransport  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect  # noqa: E402
from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING, ChainedVerificationProvider  # noqa: E402
from leadgen.verification.email_verify import verify_email  # noqa: E402
from leadgen.verification.local_fallback_verify import CachingMxResolver, DnsPythonMxResolver  # noqa: E402
from leadgen.verification.mx_provider import DnsPythonMxHostLookup  # noqa: E402

MAX_BATCH = 20


def _candidate_lead_ids(conn) -> list[str]:
    rows = conn.execute(
        """
        SELECT lead_id FROM leads
        WHERE status != 'duplicate'
          AND email IS NOT NULL AND email != ''
          AND email_verification_status IN ('verification_failed', 'unknown')
        ORDER BY
          CASE email_verification_status WHEN 'verification_failed' THEN 0 ELSE 1 END,
          lead_id
        LIMIT ?
        """,
        (MAX_BATCH,),
    ).fetchall()
    return [row[0] for row in rows]


def _real_account_usage_usd(api_token: str) -> float | None:
    """ONE free, read-only Apify account check (GET /v2/users/me/limits -
    same endpoint refresh_apify_budget_pool() already uses) - lets this
    script report real, verifiable before/after usage, not just an
    estimate. Returns None on any failure rather than guessing."""
    try:
        client = ApifyClient(api_token, ApifyHttpTransport())
        response = client.account_limits()
        if response.status_code != 200:
            return None
        body = response.json_body if isinstance(response.json_body, dict) else {}
        current = (body.get("data") or {}).get("current") or {}
        usage = current.get("monthlyUsageUsd")
        return float(usage) if usage is not None else None
    except OSError:
        return None


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    # 2026-10-17 "strict email verification provider priority": this
    # completed one-off pilot built a BounceVerify-ONLY chain (no
    # EmailAwesome, no priority gate, and an unguarded Apify runner that
    # would bypass the paid third account's budget circuit breaker). It is
    # retired so no path can call the paid Apify verification actor ahead
    # of EmailAwesome. Kept on disk for its audit history only.
    print("RETIRED: this 2026-10-12 BounceVerify pilot is disabled. Apify verification now runs only as the "
          "last-resort step of config/pipeline.yaml verification_mode: provider_chain. Nothing was processed.")
    raise SystemExit(2)

    config_dir = REPO_ROOT / "config"
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")

    print(f"allow_local_evidence_export (real config/pipeline.yaml): {pipeline_config.allow_local_evidence_export!r}")
    if pipeline_config.allow_local_evidence_export:
        print("REFUSING: allow_local_evidence_export is already true - this pilot must only run while it is false.")
        return

    bv_provider_cfg = cost_policy.providers.get("bounceverify_email_verification")
    print(f"bounceverify_email_verification: enabled={bv_provider_cfg.enabled!r} approved={bv_provider_cfg.approved!r} "
          f"cost_tier={bv_provider_cfg.cost_tier!r} paid_usage_authorized={bv_provider_cfg.paid_usage_authorized!r}")
    if not (bv_provider_cfg.enabled and bv_provider_cfg.approved and bv_provider_cfg.paid_usage_authorized):
        print("STOPPING: paid usage is not authorized in config/cost_policy.yaml - no real call will be attempted.")
        return

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)

    candidate_ids = _candidate_lead_ids(conn)
    print(f"Candidates selected: {len(candidate_ids)} (hard cap {MAX_BATCH})")
    if len(candidate_ids) > MAX_BATCH:
        print("STOPPING: candidate selection exceeded the hard cap - refusing to proceed.")
        conn.close()
        return

    selection = select_apify_account(conn, cost_policy)
    if not selection.api_token:
        print("STOPPING: no APIFY_API_TOKEN_1/_2 configured - nothing to run.")
        conn.close()
        return
    print(f"Apify account in use for this pilot: quota_account={selection.quota_account!r} "
          f"(token identity withheld - CLAUDE.md §22)")

    usage_before = _real_account_usage_usd(selection.api_token)
    print(f"Real Apify account usage BEFORE pilot (USD): {usage_before!r}")

    with open(config_dir / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        import yaml
        actor_cfg = yaml.safe_load(fh)["email_verification_actors"]["bounceverify_email_verifier"]

    from leadgen.sourcing.apify_company_discovery import RealApifyRunner
    from leadgen.verification.bounceverify_verify import BounceVerifyConfig, BounceVerifyProvider

    client = ApifyClient(selection.api_token, ApifyHttpTransport())
    runner = RealApifyRunner(client)
    bounceverify_provider = BounceVerifyProvider(
        runner, BounceVerifyConfig(actor_id=actor_cfg["actor_id"], max_total_charge_usd=actor_cfg["max_total_charge_usd"]),
    )

    mx_resolver = CachingMxResolver(DnsPythonMxResolver())
    chain = ChainedVerificationProvider(
        conn, selection.cost_policy, bounceverify_provider=bounceverify_provider,
        hunter_provider=None, abstract_provider=None, emailawesome_provider=None, mailveri_provider=None,
        mx_host_lookup=DnsPythonMxHostLookup(), mx_resolver=mx_resolver,
    )

    counts = {
        "submitted": 0,
        "definitive_valid": 0,
        "definitive_invalid_or_risky": 0,
        "failed_missing_or_inconclusive": 0,
        "used_local_fallback": 0,
        "actor_errors_timeouts_or_quota": 0,
    }

    print()
    print(f"=== Verifying {len(candidate_ids)} candidate(s) via BounceVerify-first chain ===")
    for lead_id in candidate_ids:
        lead = repository.get_lead(conn, lead_id)
        if lead is None:
            continue
        counts["submitted"] += 1
        prior_status = lead.email_verification_status
        prior_evidence = lead.email_local_evidence_level

        updated = verify_email(
            conn, lead,
            provider_name="verification_fallback_chain", provider=chain,
            cost_policy=selection.cost_policy, status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING,
            ttl_days=pipeline_config.email_verification_ttl_days,
            config_version=pipeline_config.pipeline_version,
            run_id="bounceverify_verification_pilot_20261012",
        )

        chain_detail = updated.email_verification_chain or []
        bv_entries = [e for e in chain_detail if e.get("provider") == "bounceverify_email_verification"]
        local_entries = [e for e in chain_detail if e.get("provider") == "local_conservative_check"]
        bv_entry = bv_entries[0] if bv_entries else None
        bv_provider_status = bv_entry.get("provider_status") if bv_entry else None
        bv_raw_status = bv_entry.get("raw_status") if bv_entry else None

        # Whenever BounceVerify did not produce an "available" real
        # attempt, the chain's terminal local_conservative_check step is
        # what actually decided the final result (it always runs
        # regardless) - this IS "used local fallback" for this email.
        used_local_fallback = bv_provider_status != "available" and bool(local_entries)
        if used_local_fallback:
            counts["used_local_fallback"] += 1

        if bv_provider_status == "available" and bv_raw_status == "bounceverify_confirmed_valid":
            counts["definitive_valid"] += 1
        elif bv_provider_status == "available" and bv_raw_status in (
            "bounceverify_syntax_invalid", "bounceverify_domain_not_found", "bounceverify_no_mx_record",
            "bounceverify_smtp_invalid", "bounceverify_disposable", "bounceverify_role_based", "bounceverify_catch_all",
        ):
            counts["definitive_invalid_or_risky"] += 1
        elif bv_provider_status in ("quota_exhausted", "unauthorized", "unavailable"):
            counts["actor_errors_timeouts_or_quota"] += 1
        else:
            counts["failed_missing_or_inconclusive"] += 1

        print(f"  {lead_id}: prior_status={prior_status!r} -> new_status={updated.email_verification_status!r} "
              f"bv_provider_status={bv_provider_status!r} bv_raw_status={bv_raw_status!r} "
              f"evidence_level: {prior_evidence!r} -> {updated.email_local_evidence_level!r} "
              f"reason={updated.email_verification_reason!r}")

    usage_after = _real_account_usage_usd(selection.api_token)
    print()
    print(f"Real Apify account usage AFTER pilot (USD): {usage_after!r}")
    if usage_before is not None and usage_after is not None:
        print(f"Real measured delta (USD): {usage_after - usage_before:.6f}")

    print()
    print("=== Pilot result counts ===")
    for key, value in counts.items():
        print(f"  {key}: {value}")

    conn.close()


if __name__ == "__main__":
    main()
