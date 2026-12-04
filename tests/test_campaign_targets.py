"""Real tests for leadgen/campaigns/targets.py (2026-09-20 "automated
campaign operation" requirement, item 2/5: campaign lead-quantity targets
computed from mailbox configuration, never hard-coded)."""

from __future__ import annotations

from pathlib import Path

from leadgen.campaigns.loader import load_campaigns, load_pipeline_config
from leadgen.campaigns.schema import (
    Campaign,
    ICPRules,
    PipelineConfig,
    RetryConfig,
    TemplateIds,
)
from leadgen.campaigns.targets import compute_campaign_target, compute_campaign_targets

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _campaign(campaign_id: str, mailbox_count: int, *, active: bool = True) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=f"{campaign_id} name",
        domain=f"{campaign_id}.example.com",
        google_sheet_id="sheet-1",
        sheet_tab="Leads",
        priority=10,
        active=active,
        config_version=1,
        mailboxes=[f"mailbox{i}@{campaign_id}.example.com" for i in range(1, mailbox_count + 1)],
        icp_rules=ICPRules(),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


def _pipeline_config(**overrides) -> PipelineConfig:
    defaults = dict(
        pipeline_version=1,
        expected_campaign_count=1,
        expected_total_mailboxes=25,
        expected_mailbox_distribution=[],
        allow_shared_sheet_ids=False,
        email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=60),
        dry_run_default=True,
    )
    defaults.update(overrides)
    return PipelineConfig(**defaults)


def test_default_rate_matches_the_clients_own_worked_example():
    """The client's table: 4 mailboxes -> 24/day, 120/week; 2 -> 12/60;
    1 -> 6/30 - all reduce to exactly 6/mailbox/working-day with 5 working
    days/week, the schema's own defaults."""
    pipeline_config = _pipeline_config()  # defaults: 6/mailbox/day, 5 days/week

    four = compute_campaign_target(_campaign("c4", 4), pipeline_config)
    assert (four.daily_target, four.weekly_target) == (24, 120)

    two = compute_campaign_target(_campaign("c2", 2), pipeline_config)
    assert (two.daily_target, two.weekly_target) == (12, 60)

    one = compute_campaign_target(_campaign("c1", 1), pipeline_config)
    assert (one.daily_target, one.weekly_target) == (6, 30)


def test_target_is_derived_from_mailbox_count_not_hardcoded():
    """No campaign_id-specific number anywhere - the SAME campaign_id with a
    different mailbox count produces a different target."""
    pipeline_config = _pipeline_config()
    small = compute_campaign_target(_campaign("camp-01", 1), pipeline_config)
    large = compute_campaign_target(_campaign("camp-01", 4), pipeline_config)
    assert small.daily_target == 6
    assert large.daily_target == 24


def test_rate_change_in_config_changes_every_target_with_no_code_change():
    pipeline_config = _pipeline_config(target_leads_per_mailbox_per_day=10, working_days_per_week=6)
    target = compute_campaign_target(_campaign("camp-01", 4), pipeline_config)
    assert target.daily_target == 40
    assert target.weekly_target == 240


def test_compute_campaign_targets_covers_every_active_campaign_independently():
    pipeline_config = _pipeline_config()
    campaigns = [_campaign("camp-01", 4), _campaign("camp-02", 2), _campaign("camp-03", 1)]
    targets = compute_campaign_targets(campaigns, pipeline_config)

    assert set(targets.keys()) == {"camp-01", "camp-02", "camp-03"}
    assert targets["camp-01"].daily_target == 24
    assert targets["camp-02"].daily_target == 12
    assert targets["camp-03"].daily_target == 6
    # never mixed into one aggregate number - each campaign's target is its own object
    assert targets["camp-01"] is not targets["camp-02"]


def test_inactive_campaign_excluded_by_default():
    pipeline_config = _pipeline_config()
    campaigns = [_campaign("camp-01", 4), _campaign("camp-02", 2, active=False)]
    targets = compute_campaign_targets(campaigns, pipeline_config)
    assert set(targets.keys()) == {"camp-01"}


def test_inactive_campaign_included_when_requested_for_audit():
    pipeline_config = _pipeline_config()
    campaigns = [_campaign("camp-01", 4), _campaign("camp-02", 2, active=False)]
    targets = compute_campaign_targets(campaigns, pipeline_config, active_only=False)
    assert set(targets.keys()) == {"camp-01", "camp-02"}


def test_real_25_mailbox_allocation_totals_150_per_day_750_per_week():
    """The REAL configured allocation (config/campaigns.yaml, confirmed
    2026-09-20): 5 domains x 4 mailboxes + 2 domains x 2 mailboxes + 1
    domain x 1 mailbox = 25 total. Whatever domain owns which count, the
    TOTAL across all 8 campaigns must equal the client's own 150/day,
    750/week figures - proving the calculation, not any specific
    assignment of counts to campaign names."""
    pipeline_config = _pipeline_config()
    mailbox_counts = [4, 4, 4, 4, 4, 2, 2, 1]  # matches config/campaigns.yaml's real total distribution
    campaigns = [_campaign(f"camp-{i:02d}", n) for i, n in enumerate(mailbox_counts, start=1)]
    targets = compute_campaign_targets(campaigns, pipeline_config)

    assert sum(t.mailbox_count for t in targets.values()) == 25
    assert sum(t.daily_target for t in targets.values()) == 150
    assert sum(t.weekly_target for t in targets.values()) == 750


def test_real_config_per_campaign_daily_targets_match_approved_allocation():
    """2026-09-21 correction: proves the REAL config/campaigns.yaml (fixed
    this task to match CLAUDE.md Section 2) produces exactly the approved
    per-domain daily/weekly targets, not just a matching multiset."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")

    targets_by_domain = {
        next(c.domain for c in campaigns if c.campaign_id == campaign_id): target
        for campaign_id, target in compute_campaign_targets(campaigns, pipeline_config).items()
    }

    expected_daily = {
        "customdisplayboxes.com": 24,
        "customboxesplace.com": 24,
        "wholesalecustomboxes.com": 6,
        "leocustompackagingboxes.com": 24,
        "eliquidboxes.com": 12,
        "customcigarettepackaging.com": 12,
        "customcandlepackaging.com": 24,
        "customsoappackaging.com": 24,
    }
    for domain, expected in expected_daily.items():
        assert targets_by_domain[domain].daily_target == expected, domain
        assert targets_by_domain[domain].weekly_target == expected * 5, domain

    assert sum(t.daily_target for t in targets_by_domain.values()) == 150
    assert sum(t.weekly_target for t in targets_by_domain.values()) == 750
