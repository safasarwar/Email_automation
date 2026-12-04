"""CLAUDE.md §12B / §23 — zero-cost policy enforcement.

leadgen/common/cost_policy.py's core evaluate_provider() logic is tested in
tests/test_common.py. This file covers the same policy wired into
leadgen/enrichment/enrich.py and leadgen/verification/email_verify.py, now
that both exist.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider, DataPolicyConfig, RetryConfig
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult, enrich_lead
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead
from leadgen.verification.email_verify import VerificationCallResult, verify_email

DATA_POLICY = DataPolicyConfig(
    fields={
        "company_domain": ["email_selection", "email_verification", "export"],
        "email": ["email_selection", "email_verification", "export"],
    },
    optional_fields={},
)


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso())
    defaults.update(overrides)
    return Lead(**defaults)


class _CountingEnrichmentProvider:
    def __init__(self, result: EnrichmentResult):
        self.result = result
        self.calls = 0

    def fetch(self, lead, fields):
        self.calls += 1
        return self.result


class _CountingVerificationProvider:
    def __init__(self, result: VerificationCallResult):
        self.result = result
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        return self.result


def test_quota_exhaustion_does_not_trigger_paid_fallback(tmp_path):
    """enrich_lead has no fallback path at all: it calls exactly the one
    provider it was given, and a quota_exhausted result leaves the lead
    untouched rather than trying anything else (there is nothing else it
    could try — no paid provider is ever selected automatically)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead()
        provider = _CountingEnrichmentProvider(EnrichmentResult(status=ProviderStatus.QUOTA_EXHAUSTED))
        cost_policy = CostPolicyConfig(
            providers={"free_provider": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)}
        )

        result = enrich_lead(
            conn, lead, [], DATA_POLICY,
            provider_name="free_provider", provider=provider,
            cost_policy=cost_policy,
            retry_config=RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
        )

        assert provider.calls == 1
        assert result.email is None
        assert result.company_domain is None
    finally:
        conn.close()


def test_enrichment_provider_call_skipped_when_required_data_already_present(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead(email="a@example.com", company_domain="example.com")
        provider = _CountingEnrichmentProvider(EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={}))
        cost_policy = CostPolicyConfig(
            providers={"free_provider": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)}
        )

        enrich_lead(
            conn, lead, [], DATA_POLICY,
            provider_name="free_provider", provider=provider,
            cost_policy=cost_policy,
            retry_config=RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
        )

        assert provider.calls == 0
    finally:
        conn.close()


def test_cached_non_stale_verification_prevents_repeat_call(tmp_path):
    from leadgen.storage import repository

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead(
            email="a@example.com",
            verified_email="a@example.com",
            email_verification_status="verified",
            email_verified_at=now_iso(),
        )
        repository.insert_lead(conn, lead)
        provider = _CountingVerificationProvider(VerificationCallResult(provider_status="available", raw_status="X"))
        cost_policy = CostPolicyConfig(
            providers={"free_verifier": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)}
        )

        verify_email(
            conn, lead, provider_name="free_verifier", provider=provider,
            cost_policy=cost_policy, status_mapping={}, ttl_days=30,
        )

        assert provider.calls == 0
    finally:
        conn.close()
