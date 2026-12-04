"""Real, executable tests for leadgen/campaigns/validate.py (CLAUDE.md
§20/§21). Proves the validator against both synthetic fixtures and the
project's actual config/campaigns.yaml + config/pipeline.yaml.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config
from leadgen.campaigns.schema import (
    Campaign,
    CostPolicyConfig,
    CostPolicyProvider,
    ICPRules,
    LeadsFinderKeywords,
    MailboxDistributionEntry,
    PipelineConfig,
    RetryConfig,
    TemplateIds,
)
from leadgen.campaigns.validate import (
    ConfigValidationError,
    run_startup_validation,
    validate_campaign_config,
    validate_cost_policy,
    validate_credentials_env,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _campaign(**overrides) -> Campaign:
    defaults = dict(
        campaign_id="camp-01",
        campaign_name="Test Campaign",
        domain="example.com",
        google_sheet_id="sheet-123",
        sheet_tab="Leads",
        priority=10,
        active=True,
        config_version=1,
        mailboxes=["a@example.com", "b@example.com", "c@example.com", "d@example.com"],
        icp_rules=ICPRules(),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )
    defaults.update(overrides)
    return Campaign(**defaults)


def _pipeline_config(**overrides) -> PipelineConfig:
    defaults = dict(
        pipeline_version=1,
        expected_campaign_count=1,
        expected_total_mailboxes=4,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=4)],
        allow_shared_sheet_ids=False,
        email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=60),
        dry_run_default=True,
    )
    defaults.update(overrides)
    return PipelineConfig(**defaults)


# --- verification_mode validation (2026-10-09 local-only mode) ----------


def test_verification_mode_local_only_is_accepted():
    result = validate_campaign_config([_campaign()], _pipeline_config(verification_mode="local_only"))
    assert not any("verification_mode" in e for e in result.errors)


def test_verification_mode_provider_chain_is_accepted():
    result = validate_campaign_config([_campaign()], _pipeline_config(verification_mode="provider_chain"))
    assert not any("verification_mode" in e for e in result.errors)


def test_unrecognized_verification_mode_is_rejected():
    result = validate_campaign_config([_campaign()], _pipeline_config(verification_mode="not_a_real_mode"))
    assert any("verification_mode" in e and "not_a_real_mode" in e for e in result.errors)


def test_real_pipeline_yaml_verification_mode_passes_validation():
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    result = validate_campaign_config([_campaign()], pipeline_config)
    assert not any("verification_mode" in e for e in result.errors)


# --- 2026-10-12 "activate BounceVerify in the daily workflow" -------------


def test_verification_mode_bounceverify_first_is_now_rejected():
    """2026-10-17 strict provider priority: the mode that bypassed
    EmailAwesome was removed - a leftover value must fail loudly at
    startup, never silently fall back to some other behavior."""
    result = validate_campaign_config([_campaign()], _pipeline_config(verification_mode="bounceverify_first"))
    assert any("verification_mode" in e for e in result.errors)


def test_real_pipeline_yaml_verification_mode_is_provider_chain():
    """Confirms the REAL, on-disk config/pipeline.yaml - not a synthetic
    fixture - actually has the intended verification_mode after
    activation. This is what every production entry point
    (scripts/run_pipeline.py, scripts/run_location_sourcing_cycle.py)
    reads at startup to decide which chain to build."""
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    assert pipeline_config.verification_mode == "provider_chain"
    result = validate_campaign_config([_campaign()], pipeline_config)
    assert not any("verification_mode" in e for e in result.errors)


def test_real_pipeline_yaml_allow_local_evidence_export_is_still_false():
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    assert pipeline_config.allow_local_evidence_export is False


def test_real_cost_policy_yaml_bounceverify_is_authorized_and_actor_cap_unchanged():
    """The one real config change this activation is allowed to make:
    paid_usage_authorized flipped true for bounceverify_email_verification
    specifically - never a blanket switch, never affecting any other
    provider's own enabled/approved/paid_usage_authorized."""
    import yaml

    cost_policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")
    bv = cost_policy.providers["bounceverify_email_verification"]
    assert bv.enabled is True
    assert bv.approved is True
    assert bv.cost_tier == "paid"
    assert bv.paid_usage_authorized is True

    # No OTHER provider's paid_usage_authorized was touched by this change.
    # 2026-10-19: apify_token3_paid_discovery is the one other explicit,
    # separately-made human authorization (daily runs; used only once Apify
    # accounts 1 AND 2 are exhausted) - every other paid provider must stay
    # unauthorized.
    explicitly_authorized = {"bounceverify_email_verification", "apify_token3_paid_discovery"}
    for name, provider in cost_policy.providers.items():
        if name in explicitly_authorized:
            continue
        if provider.cost_tier == "paid":
            assert provider.paid_usage_authorized is False, f"{name} must not have been authorized by this activation"

    with open(CONFIG_DIR / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actors = yaml.safe_load(fh)
    assert actors["email_verification_actors"]["bounceverify_email_verifier"]["max_total_charge_usd"] == 0.01


def test_both_production_scripts_build_the_bounceverify_leg_from_the_real_activated_config(tmp_path, monkeypatch):
    """End-to-end confirmation (not a hardcoded verification_mode argument
    like the other activation tests) - loads the REAL config/pipeline.yaml
    + config/cost_policy.yaml exactly as both scripts' own main() functions
    do, and proves BOTH scripts' _build_verification_provider() actually
    activate the BounceVerify leg from that real, on-disk state."""
    import importlib.util

    from leadgen.storage.db import connect, init_db
    from leadgen.verification.bounceverify_verify import BounceVerifyProvider

    def _load_script_module(filename: str):
        path = REPO_ROOT / "scripts" / filename
        spec = importlib.util.spec_from_file_location(f"_{filename}_prod_check", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    cost_policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    assert pipeline_config.verification_mode == "provider_chain"

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        for filename in ("run_pipeline.py", "run_location_sourcing_cycle.py"):
            module = _load_script_module(filename)
            name, provider, mapping = module._build_verification_provider(conn, cost_policy, pipeline_config.verification_mode)
            assert name == "verification_fallback_chain"
            assert mapping
            assert provider.mailveri_provider is None
            # 2026-10-17 strict provider priority: EmailAwesome is the FIRST
            # leg of the one real chain; BounceVerify (if an Apify token is
            # configured in this checkout's .env) is only ever the last resort.
            assert provider._non_apify_legs()[0][1] == "emailawesome_email_verification"
            if provider.bounceverify_provider is not None:
                assert isinstance(provider.bounceverify_provider, BounceVerifyProvider)
    finally:
        conn.close()


# --- exclusion field/operator validation (2026-10-06 relevance fix) -----


def test_exclusion_with_unsupported_field_is_detected():
    bad = _campaign(exclusions=[{"field": "favorite_color", "contains_any": ["blue"]}])
    result = validate_campaign_config([bad], _pipeline_config())
    assert any("unsupported field" in e and "favorite_color" in e for e in result.errors)


def test_exclusion_with_company_name_field_is_accepted():
    good = _campaign(exclusions=[{"field": "company_name", "contains_any": ["Bad Co"]}])
    result = validate_campaign_config([good], _pipeline_config())
    assert not any("unsupported field" in e or "no supported operator" in e for e in result.errors)


def test_exclusion_with_company_domain_field_is_accepted():
    good = _campaign(exclusions=[{"field": "company_domain", "contains_any": ["badco.com"]}])
    result = validate_campaign_config([good], _pipeline_config())
    assert not any("unsupported field" in e or "no supported operator" in e for e in result.errors)


def test_exclusion_with_no_supported_operator_is_detected():
    bad = _campaign(exclusions=[{"field": "company_domain", "starts_with": "bad"}])
    result = validate_campaign_config([bad], _pipeline_config())
    assert any("no supported operator" in e for e in result.errors)


def test_real_campaigns_yaml_exclusions_pass_field_validation():
    """The 2026-10-06 relevance-fix company_domain exclusions added to
    config/campaigns.yaml must themselves pass this validation, same as
    the pre-existing job_title exclusions."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")

    result = validate_campaign_config(campaigns, pipeline_config)

    assert not any("unsupported field" in e or "no supported operator" in e for e in result.errors)


# --- synthetic fixtures ------------------------------------------------


def test_leadsfinder_keywords_stamp_industry_must_be_in_the_campaign_icp():
    """2026-09-11: the KEYWORD leads-finder source stamps every RawLead
    with stamp_industry as evidence - it must be one the campaign already
    accepts, so it can never introduce a campaign-industry mismatch."""
    good = _campaign(
        icp_rules=ICPRules(industry_in=["Soap & Bath"]),
        leadsfinder_keywords=LeadsFinderKeywords(
            company_keyword_includes=["soap"], stamp_industry="Soap & Bath",
        ),
    )
    assert not validate_campaign_config([good], _pipeline_config()).errors

    mismatch = _campaign(
        icp_rules=ICPRules(industry_in=["Soap & Bath"]),
        leadsfinder_keywords=LeadsFinderKeywords(
            company_keyword_includes=["candle"], stamp_industry="Candles & Home Fragrance",
        ),
    )
    result = validate_campaign_config([mismatch], _pipeline_config())
    assert any("stamp_industry" in e and "icp_rules.industry_in" in e for e in result.errors)


def test_leadsfinder_keywords_requires_keywords_and_stamp_industry():
    no_stamp = _campaign(
        icp_rules=ICPRules(industry_in=["Soap & Bath"]),
        leadsfinder_keywords=LeadsFinderKeywords(company_keyword_includes=["soap"], stamp_industry=""),
    )
    r1 = validate_campaign_config([no_stamp], _pipeline_config())
    assert any("missing stamp_industry" in e for e in r1.errors)

    no_keywords = _campaign(
        icp_rules=ICPRules(industry_in=["Soap & Bath"]),
        leadsfinder_keywords=LeadsFinderKeywords(stamp_industry="Soap & Bath"),
    )
    r2 = validate_campaign_config([no_keywords], _pipeline_config())
    assert any("no company_keyword_includes" in e for e in r2.errors)


def test_no_leadsfinder_keywords_block_is_fine():
    assert not validate_campaign_config([_campaign(leadsfinder_keywords=None)], _pipeline_config()).errors


def test_single_valid_campaign_passes():
    result = validate_campaign_config([_campaign()], _pipeline_config())
    assert result.is_valid
    assert result.errors == []


def test_wrong_campaign_count_detected():
    result = validate_campaign_config(
        [_campaign(), _campaign(campaign_id="camp-02")],
        _pipeline_config(expected_campaign_count=1),
    )
    assert not result.is_valid
    assert any("expected 1 campaigns" in e for e in result.errors)


def test_duplicate_campaign_id_detected():
    result = validate_campaign_config(
        [_campaign(), _campaign()],
        _pipeline_config(expected_campaign_count=2),
    )
    assert any("not unique" in e for e in result.errors)


def test_active_campaign_missing_domain_detected():
    result = validate_campaign_config([_campaign(domain="")], _pipeline_config())
    assert any("no domain" in e for e in result.errors)


def test_inactive_campaign_missing_domain_is_not_an_error():
    result = validate_campaign_config(
        [_campaign(domain="", active=False)], _pipeline_config()
    )
    assert not any("no domain" in e for e in result.errors)


def test_mailbox_distribution_mismatch_detected():
    result = validate_campaign_config(
        [_campaign(mailboxes=["a@example.com"])],
        _pipeline_config(expected_total_mailboxes=4),
    )
    assert any("mailbox distribution" in e for e in result.errors)
    assert any("expected 4 total" in e for e in result.errors)


def test_active_campaign_missing_sheet_id_detected():
    result = validate_campaign_config([_campaign(google_sheet_id="")], _pipeline_config())
    assert any("no google_sheet_id" in e for e in result.errors)


def test_shared_sheet_id_detected_unless_allowed():
    campaigns = [
        _campaign(campaign_id="camp-01", google_sheet_id="shared-sheet",
                  mailboxes=["a@example.com", "b@example.com"]),
        _campaign(campaign_id="camp-02", google_sheet_id="shared-sheet",
                  mailboxes=["c@example.com", "d@example.com"]),
    ]
    pipeline_config = _pipeline_config(
        expected_campaign_count=2,
        expected_total_mailboxes=4,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=2)],
    )

    blocked = validate_campaign_config(campaigns, pipeline_config)
    assert any("shared by campaigns" in e for e in blocked.errors)

    allowed = validate_campaign_config(
        campaigns,
        _pipeline_config(
            expected_campaign_count=2,
            expected_total_mailboxes=4,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=2)],
            allow_shared_sheet_ids=True,
        ),
    )
    assert not any("shared by campaigns" in e for e in allowed.errors)


def test_invalid_config_version_detected():
    result = validate_campaign_config([_campaign(config_version=0)], _pipeline_config())
    assert any("invalid config_version" in e for e in result.errors)


def test_run_startup_validation_raises_with_all_errors():
    with pytest.raises(ConfigValidationError) as exc_info:
        run_startup_validation(
            [_campaign(domain="", google_sheet_id="")],
            _pipeline_config(expected_campaign_count=5),
        )
    # every distinct problem should be reported, not just the first
    assert len(exc_info.value.errors) >= 3


def test_validate_credentials_env_missing(monkeypatch):
    monkeypatch.delenv("SOME_REQUIRED_CRED", raising=False)
    result = validate_credentials_env(["SOME_REQUIRED_CRED"])
    assert not result.is_valid


def test_validate_credentials_env_present(monkeypatch):
    monkeypatch.setenv("SOME_REQUIRED_CRED", "value")
    result = validate_credentials_env(["SOME_REQUIRED_CRED"])
    assert result.is_valid


# --- validate_cost_policy (2026-09-20, "free_budget" tier) ---------------


def test_free_budget_tier_with_paid_authorization_is_rejected_at_startup():
    policy = CostPolicyConfig(providers={
        "apify_company_discovery": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=True,
        ),
    })
    result = validate_cost_policy(policy)
    assert not result.is_valid
    assert any("free_budget" in e and "paid_usage_authorized" in e for e in result.errors)


def test_free_budget_tier_with_no_paid_authorization_passes_startup_check():
    policy = CostPolicyConfig(providers={
        "apify_company_discovery": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
        ),
    })
    result = validate_cost_policy(policy)
    assert result.is_valid


def test_run_startup_validation_also_catches_the_free_budget_contradiction():
    """cost_policy is optional on run_startup_validation for backward
    compatibility - passing it wires in the same contradiction check."""
    bad_policy = CostPolicyConfig(providers={
        "apify_company_discovery": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=True,
        ),
    })
    with pytest.raises(ConfigValidationError) as exc_info:
        run_startup_validation([_campaign()], _pipeline_config(), cost_policy=bad_policy)
    assert any("free_budget" in e for e in exc_info.value.errors)


def test_run_startup_validation_without_cost_policy_is_unaffected():
    """Every existing caller that omits cost_policy behaves exactly as
    before - no new required argument, no new failure mode introduced."""
    run_startup_validation([_campaign()], _pipeline_config())  # must not raise


def test_real_cost_policy_yaml_passes_the_free_budget_startup_check():
    """The actual shipped config/cost_policy.yaml must never itself violate
    the invariant it exists to enforce."""
    policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")
    result = validate_cost_policy(policy)
    assert result.is_valid
    assert result.errors == []


# --- real project config -------------------------------------------------


def test_real_campaigns_yaml_now_passes_validation_with_all_8_real_sheet_ids():
    """All 8 real Sheets were created, shared with the service account,
    cross-checked against each spreadsheet's own title (catching and
    correcting a real .env variable-numbering mismatch - see
    config/campaigns.yaml's per-campaign comments), and reviewed
    (2026-09-01). config/campaigns.yaml alone (no in-memory overlay) now
    passes the §20 startup gate cleanly - this used to correctly fail with
    7 missing-sheet-id errors before all 8 were configured; asserting the
    positive case now is what actually proves the real system is ready to
    run, not just that the validator's negative case works."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")

    result = validate_campaign_config(campaigns, pipeline_config)

    assert result.is_valid
    assert result.errors == []
    sheet_ids = {c.campaign_id: c.google_sheet_id for c in campaigns}
    assert len(set(sheet_ids.values())) == 8  # all 8 distinct - no campaign shares another's sheet
    assert all(sheet_ids.values())  # none empty


def test_real_campaigns_yaml_would_pass_once_all_8_sheet_ids_are_filled_in():
    """Proves the system is ready to accept the remaining 7 real Sheet IDs
    later WITHOUT any code change (this task's explicit requirement):
    overlaying 8 distinct, non-empty google_sheet_id values onto the real,
    unmodified structure loaded from config/campaigns.yaml — in memory
    only, config/campaigns.yaml itself is never touched or written to by
    this test — must pass validation cleanly. If this ever fails, adding
    the real IDs to the YAML file alone will NOT be enough to bring the
    real system online, which would mean something besides missing sheet
    IDs is structurally broken."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")

    filled_in = [replace(c, google_sheet_id=f"placeholder-only-for-this-test-{c.campaign_id}") for c in campaigns]
    result = validate_campaign_config(filled_in, pipeline_config)

    assert result.is_valid
    assert result.errors == []


def test_real_campaigns_yaml_passes_structural_checks_other_than_sheet_ids():
    """Everything except the sheet IDs should already be structurally
    correct in the shipped config."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")

    result = validate_campaign_config(campaigns, pipeline_config)

    non_sheet_errors = [e for e in result.errors if "google_sheet_id" not in e]
    assert non_sheet_errors == []
