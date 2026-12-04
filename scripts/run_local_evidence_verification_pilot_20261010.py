"""ONE-TIME MANUAL LOCAL-EVIDENCE VERIFICATION PILOT — 2026-10-10.

Not a scheduled entrypoint. Prep step for the (separate, not-yet-approved)
local-evidence export pilot: runs up to 20 EXISTING leads already in
data/leadgen.db through the project's local-only verification path, purely
to find out how many of them classify as `locally_plausible`
(leadgen/verification/local_fallback_verify.py) — no export decision is
made here.

--- Reuses the existing production wiring, verbatim ------------------------

`scripts.run_pipeline._build_verification_provider(conn, cost_policy,
"local_only")` is the SAME function the real scheduled/manual pipeline
entrypoint already uses for this exact mode — not reimplemented. The
hunter/abstract/emailawesome/mailveri legs are None (skip, zero cost); only
the terminal, zero-cost local conservative check (syntax, disposable-domain,
role-account, real MX presence) ever runs. `leadgen.verification.email_verify
.verify_email()` — the same hard-gate function every other verification call
in this project goes through — is called directly, per lead; this script
never touches leadgen.pipeline.run_pipeline() at all, so no dedup/scoring/
routing/export/campaign-preparation stage runs here, and no Google Sheet is
ever written to.

--- What this script does NOT do -------------------------------------------

- No sourcing/discovery adapter of any kind is constructed — no Apify/Hunter
  quota is spent, by construction (nothing here can call them).
- No write to any Google Sheet.
- Refuses outright if config/pipeline.yaml's allow_local_evidence_export is
  already true — that flag and this diagnostic pilot are separate decisions,
  and this script's job is only to generate evidence for the SECOND one.
- Never overrides leadgen.suppression.suppression_list.check_suppression() —
  a suppressed lead is skipped, never selected into the batch.
- Never sets email_verification_status to "verified" — verify_email()'s own
  hard gate (CLAUDE.md §12A) already guarantees the local-only chain can
  only ever produce "unknown" or a reject status; this script adds no logic
  of its own on top of that guarantee, it only calls the existing function.

--- Selection -----------------------------------------------------------

Candidates: leads with status != 'duplicate' (duplicates are terminal, never
reprocessed independently — CLAUDE.md §12), a non-empty email, and
email_verification_status in ('verification_failed', 'unknown') — the two
statuses this task named as "appropriate candidates [...] prioritizing
appropriate candidates with statuses such as unknown or verification_failed".
verification_failed is listed first (smaller, more specific category).
Leads never verified at all (status None) are deliberately NOT touched by
this pilot — the two named categories alone already provide far more than
20 candidates, so there is no need to reach further.

Suppressed leads (checked live against the suppression list, not from a
possibly-stale leads.suppressed flag) are excluded from the batch entirely,
never counted toward the 20-lead cap.

Run: python scripts/run_local_evidence_verification_pilot_20261010.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import scripts.run_pipeline as pipeline_wiring  # noqa: E402 - real, existing production wiring reused verbatim

from leadgen.campaigns.loader import load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect  # noqa: E402
from leadgen.suppression.suppression_list import check_suppression  # noqa: E402
from leadgen.verification.email_verify import verify_email  # noqa: E402

MAX_BATCH = 20
MIN_LOCALLY_PLAUSIBLE_TO_CONTINUE = 5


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
        """
    ).fetchall()
    return [row[0] for row in rows]


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")

    print(f"verification_mode (config/pipeline.yaml): {pipeline_config.verification_mode!r}")
    print(f"allow_local_evidence_export (config/pipeline.yaml): {pipeline_config.allow_local_evidence_export!r}")
    if pipeline_config.allow_local_evidence_export:
        print(
            "REFUSING: allow_local_evidence_export is already true. This diagnostic pilot must only "
            "run while export stays disabled - enabling export is a separate, later, human decision."
        )
        return

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)
    # Deliberately no init_db() call here - the migration this script
    # depends on (email_local_evidence_level) was already applied earlier
    # this session; this script's only job is to read/update `leads` rows,
    # nothing schema-related.

    candidate_ids = _candidate_lead_ids(conn)
    print(f"candidate pool (verification_failed/unknown, not duplicate, has email): {len(candidate_ids)}")

    selected = []
    skipped_suppressed: list[tuple[str, str]] = []
    for lead_id in candidate_ids:
        if len(selected) >= MAX_BATCH:
            break
        lead = repository.get_lead(conn, lead_id)
        if lead is None:
            continue
        suppressed, reason = check_suppression(conn, email=lead.email, company_domain=lead.company_domain)
        if suppressed:
            skipped_suppressed.append((lead_id, reason or "suppressed"))
            continue
        selected.append(lead)

    print(f"selected for this batch: {len(selected)} (skipped {len(skipped_suppressed)} suppressed, never counted toward the cap)")
    for lead_id, reason in skipped_suppressed:
        print(f"  skipped (suppressed): {lead_id} - {reason}")

    if not selected:
        print("No eligible leads available. Stopping - nothing to assess.")
        conn.close()
        return

    provider_name, provider, status_mapping = pipeline_wiring._build_verification_provider(
        conn, cost_policy, "local_only",
    )

    print()
    print(f"=== Assessing {len(selected)} lead(s) via local-only verification ===")
    classification_counts: dict[str | None, int] = {}
    status_counts: dict[str, int] = {}
    preserved_external = []
    rows_for_report = []

    for lead in selected:
        prior_status = lead.email_verification_status
        prior_provider = lead.email_verification_provider
        prior_verified_at = lead.email_verified_at

        updated = verify_email(
            conn, lead,
            provider_name=provider_name, provider=provider,
            cost_policy=cost_policy, status_mapping=status_mapping,
            ttl_days=pipeline_config.email_verification_ttl_days,
            config_version=pipeline_config.pipeline_version,
            run_id="local_evidence_pilot_prep_20261010",
        )

        if prior_status not in (None, "unknown", "verification_failed", "not_verified"):
            # A real external verification result already existed (e.g.
            # "verified", "invalid", "risky", "role_based", "disposable")
            # that needs_verification() would have left untouched (it only
            # re-verifies stale/never-verified/email-changed cases) - record
            # it explicitly as proof nothing downgraded it.
            preserved_external.append((lead.lead_id, prior_status, prior_provider, prior_verified_at))

        level = updated.email_local_evidence_level
        classification_counts[level] = classification_counts.get(level, 0) + 1
        status_counts[updated.email_verification_status] = status_counts.get(updated.email_verification_status, 0) + 1
        rows_for_report.append((lead.lead_id, updated.email_verification_status, level, updated.email_verification_reason))
        print(f"  {lead.lead_id}: email_verification_status={updated.email_verification_status!r} "
              f"email_local_evidence_level={level!r} reason={updated.email_verification_reason!r}")

    print()
    print("=== email_verification_status counts (must never include 'verified') ===")
    for status, count in sorted(status_counts.items(), key=lambda kv: -kv[1]):
        flag = "  <-- UNEXPECTED, STOP" if status == "verified" else ""
        print(f"  {status}: {count}{flag}")

    print()
    print("=== email_local_evidence_level counts ===")
    for level, count in sorted(classification_counts.items(), key=lambda kv: (-kv[1], str(kv[0]))):
        print(f"  {level!r}: {count}")

    locally_plausible_count = classification_counts.get("locally_plausible", 0)
    print()
    if locally_plausible_count < MIN_LOCALLY_PLAUSIBLE_TO_CONTINUE:
        print(
            f"Only {locally_plausible_count} lead(s) classified as 'locally_plausible' "
            f"(< {MIN_LOCALLY_PLAUSIBLE_TO_CONTINUE}). Per instruction: stopping after this batch, "
            "reporting the result, NOT broadening the batch automatically."
        )
    else:
        print(f"{locally_plausible_count} lead(s) classified as 'locally_plausible' (>= {MIN_LOCALLY_PLAUSIBLE_TO_CONTINUE}).")

    print()
    print(f"=== Pre-existing external verification results preserved (not touched by this pilot): {len(preserved_external)} ===")
    for lead_id, status, provider_val, verified_at in preserved_external:
        print(f"  {lead_id}: {status} (provider={provider_val}, verified_at={verified_at})")

    conn.close()


if __name__ == "__main__":
    main()
