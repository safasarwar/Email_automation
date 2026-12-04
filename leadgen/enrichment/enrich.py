# Runs after pre-enrichment dedup AND leadgen/campaigns/eligibility.py
# (CLAUDE.md §3 Phase 1/§12): only non-duplicate leads with a non-empty
# candidate_campaign_ids set reach here — a lead with zero candidates was
# already marked unmatched and skipped this stage entirely. This stage's
# output is what post-enrichment dedup then matches on.
#
# Before any call: leadgen/enrichment/field_requirements.py computes which
# CLAUDE.md §11A-approved fields are still missing and required for this
# lead's *candidate* campaigns — never an "eligible/assigned" campaign,
# which doesn't exist until leadgen/campaigns/router.py runs, after this
# stage. A field with no listed purpose, or already present, is never
# requested. Then leadgen/common/cost_policy.py's gate must approve the
# specific provider before it is called; a denial records
# error_type=blocked_by_cost_policy and leaves the lead's existing fields
# untouched. Uses leadgen/common/retry.py / provider_status.py like every
# other external adapter. If a provider response bundles extra fields
# beyond what was requested, only the required fields are persisted.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Protocol

from leadgen.campaigns.schema import Campaign, CostPolicyConfig, DataPolicyConfig, RetryConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import RETRYABLE_STATUSES, ProviderStatus
from leadgen.common.retry import RetryExhausted, call_with_retry, is_transient_network_error
from leadgen.enrichment.field_requirements import compute_required_fields
from leadgen.storage import repository
from leadgen.storage.models import Lead


@dataclass(frozen=True)
class EnrichmentResult:
    status: ProviderStatus
    fields: dict = field(default_factory=dict)
    request_id: str | None = None


class EnrichmentProvider(Protocol):
    def fetch(self, lead: Lead, fields: list[str]) -> EnrichmentResult: ...


def enrich_lead(
    conn: sqlite3.Connection,
    lead: Lead,
    candidate_campaigns: list[Campaign],
    data_policy: DataPolicyConfig,
    *,
    provider_name: str,
    provider: EnrichmentProvider,
    cost_policy: CostPolicyConfig,
    retry_config: RetryConfig,
    run_id: str | None = None,
) -> Lead:
    """Scopes the request to leadgen/enrichment/field_requirements.py's
    result, gates the call through leadgen/common/cost_policy.py, and
    persists only the specific fields that were both requested and
    returned — never anything a bundled response adds beyond that."""
    required_fields = compute_required_fields(lead, candidate_campaigns, data_policy)
    if not required_fields:
        return lead

    decision = evaluate_provider(provider_name, cost_policy)
    if not decision.allowed:
        errors_module.record_error(
            conn,
            stage="enrichment",
            error_type="blocked_by_cost_policy",
            lead_id=lead.lead_id,
            provider=provider_name,
            message=decision.reason,
            retryable=False,
            run_id=run_id,
        )
        return lead

    try:
        result = call_with_retry(
            lambda: provider.fetch(lead, required_fields),
            retry_config=retry_config,
            is_retryable=is_transient_network_error,
        )
    except (RetryExhausted, OSError) as exc:
        errors_module.record_error(
            conn,
            stage="enrichment",
            error_type="provider_call_failed",
            lead_id=lead.lead_id,
            provider=provider_name,
            message=str(exc),
            retryable=True,
            run_id=run_id,
        )
        return lead

    if result.status != ProviderStatus.AVAILABLE:
        errors_module.record_error(
            conn,
            stage="enrichment",
            error_type=result.status.value,
            lead_id=lead.lead_id,
            provider=provider_name,
            retryable=result.status in RETRYABLE_STATUSES,
            run_id=run_id,
        )
        return lead

    changed = False
    for field_name in required_fields:
        value = result.fields.get(field_name)
        if value not in (None, ""):
            setattr(lead, field_name, value)
            changed = True

    if changed:
        lead.updated_at = now_iso()
        repository.update_lead(conn, lead)

    return lead
