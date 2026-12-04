# CLAUDE.md §12A — HARD EXPORT GATE, non-negotiable. Verifies the final
# selected email address (from email_selection.py), provider-agnostic:
# adapter interface only, no vendor chosen yet.
#
# Persists: normalized email, verification status (status.py), provider,
# timestamp, result/reason, provider request ID, verification config
# version. Subject to a configurable freshness/TTL policy — stale results
# are not reused indefinitely; if enrichment changes the email after
# verification, the prior result is invalidated and re-verification is
# required.
#
# Calls the verification provider only after leadgen/common/cost_policy.py's
# gate approves it (CLAUDE.md §12B) and only if no still-fresh cached result
# exists for this exact email (CLAUDE.md §31 TTL policy) — re-verifying an
# unchanged, non-stale email wastes quota for no benefit.
#
# On provider unavailable/rate-limited/quota-exhausted/blocked_by_cost_policy
# /uncertain: the lead MUST NOT be exported. Never convert verification_failed,
# unknown, or blocked_by_cost_policy into verified. Other leads may continue
# processing; this lead stays in an explicit pending/failed state. This gate
# takes precedence over the zero-cost policy — a lead is never exported
# just because verifying it would have cost money.
#
# Runs after dedup + email_selection, before ICP/campaign assignment, per
# the required order in CLAUDE.md §12A.
#
# 2026-09-05 observability fix: this module ONLY ever writes
# email_verification_status/_provider/_reason/_request_id/_verified_at — the
# lead's FINAL, authoritative verification decision, which may legitimately
# become "verification_failed: blocked_by_cost_policy" even when a source
# adapter (e.g. Hunter) originally supplied a different inline verdict. The
# ORIGINAL source-supplied result is captured separately and immutably at
# lead normalization (leadgen/pipeline.py _build_normalized_lead()) into
# email_verification_source_status/_provider/_reason (leadgen/storage/
# models.py) — this module never reads or writes those fields, by design,
# so neither record can ever overwrite the other. See leadgen/storage/
# schema.py's migration 2 comment and Docs/verification/
# verification_architecture_review.md for the real defect this fixes.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.ids import now_iso
from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.storage import repository
from leadgen.storage.models import Lead
from leadgen.verification.local_fallback_verify import local_evidence_level_from_chain_detail
from leadgen.verification.status import VerificationStatus, map_provider_status


@dataclass(frozen=True)
class VerificationCallResult:
    """provider_status uses leadgen.common.provider_status.ProviderStatus
    (AVAILABLE means the call itself succeeded and raw_status is a real
    verdict; any other value means the call failed/was refused and
    raw_status must be ignored).

    chain_detail (2026-09-08, optional): set only by a COMPOSITE provider
    that tries more than one real fallback in sequence (leadgen/
    verification/chained_verification.py ChainedVerificationProvider) — an
    ordered list of every sub-attempt it made, each a dict with at least
    "provider"/"provider_status"/"raw_status"/"reason"/"attempted_at". A
    plain single-provider VerificationProvider never sets this (stays
    None). verify_email() below persists it, if present, onto
    Lead.email_verification_chain — purely additive observability, never
    consulted for the gate decision itself.

    mx_provider / verification_low_confidence_reason (2026-09-14, optional,
    bounce-investigation follow-up): also set only by ChainedVerificationProvider,
    only when it produces a VERIFIED result — mx_provider classifies the
    winning email's domain mail host ("google_workspace"/"microsoft_365"/
    "other"/None — leadgen/verification/mx_provider.py), and
    verification_low_confidence_reason is set (e.g.
    "single_source_verification_on_google_workspace") only when that host is
    Google Workspace/Microsoft 365 AND no second real provider corroborated
    the verdict. User's explicit 2026-09-14 decision: "Keep exporting, but
    flag it for visibility" — purely additive trace metadata, NEVER
    consulted for the gate decision, never changes provider_status/raw_status."""

    provider_status: str
    raw_status: str | None = None
    reason: str | None = None
    request_id: str | None = None
    chain_detail: list[dict] | None = None
    mx_provider: str | None = None
    verification_low_confidence_reason: str | None = None


class VerificationProvider(Protocol):
    def verify(self, email: str) -> VerificationCallResult: ...


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def needs_verification(lead: Lead, ttl_days: int, *, now: str | None = None) -> bool:
    """True if `lead.email` has no still-fresh, still-current `verified`
    result. Covers all three CLAUDE.md §12A/§31 triggers: never verified,
    stale past the TTL, or the email changed since the stored result."""
    if not lead.email:
        return False
    if lead.email_verification_status != VerificationStatus.VERIFIED.value:
        return True
    if lead.verified_email != lead.email:
        return True
    if not lead.email_verified_at:
        return True
    now_dt = _parse_iso(now) if now else datetime.now(timezone.utc)
    age = now_dt - _parse_iso(lead.email_verified_at)
    return age >= timedelta(days=ttl_days)


def verify_email(
    conn: sqlite3.Connection,
    lead: Lead,
    *,
    provider_name: str,
    provider: VerificationProvider,
    cost_policy: CostPolicyConfig,
    status_mapping: dict[str, str],
    ttl_days: int,
    config_version: int | None = None,
    run_id: str | None = None,
) -> Lead:
    """The hard gate itself. Always leaves lead.email_verification_status
    set to something explicit — never silent, never left ambiguous. Skips
    the provider call entirely (result unchanged) when a fresh, current
    `verified` result already covers this exact email (CLAUDE.md §31: don't
    re-verify unchanged, non-stale emails)."""
    if not lead.email:
        lead.email_verification_status = VerificationStatus.NOT_VERIFIED.value
        lead.updated_at = now_iso()
        repository.update_lead(conn, lead)
        return lead

    if not needs_verification(lead, ttl_days):
        return lead

    decision = evaluate_provider(provider_name, cost_policy)
    if not decision.allowed:
        errors_module.record_error(
            conn,
            stage="email_verification",
            error_type="blocked_by_cost_policy",
            lead_id=lead.lead_id,
            provider=provider_name,
            message=decision.reason,
            retryable=False,
            run_id=run_id,
        )
        lead.email_verification_status = VerificationStatus.VERIFICATION_FAILED.value
        lead.email_verification_reason = f"blocked_by_cost_policy:{decision.reason}"
        lead.updated_at = now_iso()
        repository.update_lead(conn, lead)
        return lead

    result = provider.verify(lead.email)

    if result.provider_status != "available":
        errors_module.record_error(
            conn,
            stage="email_verification",
            error_type=result.provider_status,
            lead_id=lead.lead_id,
            provider=provider_name,
            message=result.reason,
            retryable=result.provider_status in ("rate_limited", "unavailable"),
            run_id=run_id,
        )
        # Never convert an outage/rate-limit/quota-exhaustion into a verdict.
        lead.email_verification_status = VerificationStatus.VERIFICATION_FAILED.value
        lead.email_verification_reason = f"provider_status:{result.provider_status}"
        lead.email_verification_provider = provider_name
        if result.chain_detail is not None:
            lead.email_verification_chain = result.chain_detail
        lead.updated_at = now_iso()
        repository.update_lead(conn, lead)
        return lead

    status = map_provider_status(result.raw_status, status_mapping)

    lead.email_verification_status = status.value
    lead.email_verification_provider = provider_name
    lead.email_verified_at = now_iso()
    lead.email_verification_reason = result.reason
    lead.email_verification_request_id = result.request_id
    lead.email_verification_config_version = config_version
    lead.verified_email = lead.email
    if result.chain_detail is not None:
        lead.email_verification_chain = result.chain_detail
    lead.email_verification_mx_provider = result.mx_provider
    lead.email_verification_low_confidence_reason = result.verification_low_confidence_reason
    # 2026-10-09 "opt-in local-evidence export policy" support (schema
    # migration 9). Re-set on EVERY successful call, from the STRUCTURED
    # chain log only - never left stale from an earlier, now-superseded
    # result, and never inferred from free text (see
    # local_evidence_level_from_chain_detail's own docstring). This alone
    # never changes email_verification_status or grants export eligibility -
    # see leadgen/export/final_validation.py for the only place this field
    # is ever consulted.
    lead.email_local_evidence_level = local_evidence_level_from_chain_detail(result.chain_detail)
    lead.updated_at = now_iso()
    repository.update_lead(conn, lead)
    return lead
