"""CLAUDE.md §11A / §11B / §23 — minimum necessary data.

leadgen/enrichment/field_requirements.py and enrich.py are now real; the
tests below replace the earlier skip stubs for them.
"""

from __future__ import annotations

from leadgen.campaigns.schema import Campaign, CostPolicyConfig, CostPolicyProvider, DataPolicyConfig, ICPRules, RetryConfig, TemplateIds
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult, enrich_lead
from leadgen.enrichment.field_requirements import compute_required_fields
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="normalized", created_at="t", updated_at="t")
    defaults.update(overrides)
    return Lead(**defaults)


def _campaign(campaign_id="camp-01", **icp_overrides) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=campaign_id,
        domain="example.com",
        google_sheet_id="sheet",
        sheet_tab="Leads",
        priority=10,
        active=True,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(**icp_overrides),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


DATA_POLICY = DataPolicyConfig(
    fields={
        "company_name": ["personalization", "export"],
        "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
        "industry": ["icp_scoring", "export"],
        "company_size": ["icp_scoring", "export"],
        "country": ["icp_scoring", "suppression", "export"],
        "first_name": ["personalization", "export"],
        "last_name": ["personalization", "export"],
        "job_title": ["icp_scoring", "personalization", "export"],
        "email": ["email_selection", "email_verification", "suppression", "export"],
    },
    optional_fields={"city": ["personalization"], "company_website": ["personalization"]},
)


def test_field_not_in_data_policy_is_never_requested():
    # phone/linkedin_url aren't in DATA_POLICY.fields at all -> can never
    # appear in the required set regardless of what any campaign wants.
    required = compute_required_fields(_lead(), [_campaign(industry_in=["SaaS"])], DATA_POLICY)
    assert "phone" not in required
    assert "linkedin_url" not in required


def test_enrichment_limited_to_candidate_campaign_required_fields():
    campaign = _campaign(industry_in=["SaaS"], geography_in=["US"])
    required = compute_required_fields(_lead(), [campaign], DATA_POLICY)
    # only email/company_domain (universal) + industry/country (this
    # campaign's configured dimensions) — never company_size or job_title,
    # which this campaign doesn't reference.
    assert set(required) == {"email", "company_domain", "industry", "country"}


def test_no_candidate_campaigns_still_requires_only_universal_fields():
    required = compute_required_fields(_lead(), [], DATA_POLICY)
    assert set(required) == {"email", "company_domain"}


def test_already_present_fields_are_excluded():
    lead = _lead(email="a@example.com", company_domain="example.com", industry="SaaS")
    required = compute_required_fields(lead, [_campaign(industry_in=["SaaS"])], DATA_POLICY)
    assert "email" not in required
    assert "company_domain" not in required
    assert "industry" not in required


# test_zero_candidate_campaigns_skips_enrichment_entirely is now real: see
# tests/test_pipeline_e2e.py::test_zero_candidate_campaigns_skips_enrichment_and_verification_entirely


# --- enrich_lead --------------------------------------------------------


class _CountingProvider:
    def __init__(self, result: EnrichmentResult):
        self.result = result
        self.calls = 0

    def fetch(self, lead, fields):
        self.calls += 1
        return self.result


def _cost_policy(cost_tier="free", enabled=True, approved=True) -> CostPolicyConfig:
    return CostPolicyConfig(
        providers={
            "test_provider": CostPolicyProvider(
                enabled=enabled, approved=approved, cost_tier=cost_tier, paid_usage_authorized=False
            )
        }
    )


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0)


def test_no_enrichment_call_when_all_required_fields_already_present(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead(email="a@example.com", company_domain="example.com")
        provider = _CountingProvider(EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={}))

        enrich_lead(
            conn, lead, [], DATA_POLICY,
            provider_name="test_provider", provider=provider,
            cost_policy=_cost_policy(), retry_config=_retry_config(),
        )

        assert provider.calls == 0
    finally:
        conn.close()


def test_bundled_extra_fields_are_not_persisted(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead()
        provider = _CountingProvider(
            EnrichmentResult(
                status=ProviderStatus.AVAILABLE,
                fields={
                    "email": "found@example.com",
                    "company_domain": "example.com",
                    "phone": "+15551234567",  # bundled, never requested
                },
            )
        )

        result = enrich_lead(
            conn, lead, [], DATA_POLICY,
            provider_name="test_provider", provider=provider,
            cost_policy=_cost_policy(), retry_config=_retry_config(),
        )

        assert result.email == "found@example.com"
        assert result.company_domain == "example.com"
        assert not hasattr(result, "phone") or getattr(result, "phone", None) is None
    finally:
        conn.close()


def test_enrichment_blocked_by_cost_policy_leaves_lead_untouched(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead()
        provider = _CountingProvider(EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={"email": "x@example.com"}))

        result = enrich_lead(
            conn, lead, [], DATA_POLICY,
            provider_name="test_provider", provider=provider,
            cost_policy=_cost_policy(enabled=False), retry_config=_retry_config(),
        )

        assert provider.calls == 0
        assert result.email is None
    finally:
        conn.close()
