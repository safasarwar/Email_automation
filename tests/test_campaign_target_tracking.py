"""Real tests for leadgen/campaigns/target_tracking.py (2026-09-20
"automated campaign operation" requirement, item 4: per-campaign
production tracking, computed live from existing persisted data — never a
second, driftable counter)."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

from leadgen.campaigns.schema import Campaign, ICPRules, PipelineConfig, RetryConfig, TemplateIds
from leadgen.campaigns.target_tracking import (
    compute_all_campaign_replenishment_statuses,
    compute_all_campaign_target_statuses,
    compute_campaign_replenishment_status,
    compute_campaign_target_status,
    compute_daily_deficits,
    compute_recommended_apify_max_items,
    compute_sourcing_deficits,
)
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead, ProcessingError

NOW = datetime(2026, 9, 24, 12, 0, 0, tzinfo=timezone.utc)  # a Thursday


def _campaign(campaign_id: str, mailbox_count: int, industry_in=None) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=f"{campaign_id} name",
        domain=f"{campaign_id}.example.com",
        google_sheet_id="sheet-1",
        sheet_tab="Leads",
        priority=10,
        active=True,
        config_version=1,
        mailboxes=[f"mailbox{i}@{campaign_id}.example.com" for i in range(1, mailbox_count + 1)],
        icp_rules=ICPRules(industry_in=industry_in or []),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


def _pipeline_config() -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=25,
        expected_mailbox_distribution=[], allow_shared_sheet_ids=False,
        email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=60),
        dry_run_default=True,
    )


def _lead(conn, lead_id: str, **overrides) -> None:
    # Real usable inventory is always a verified, fresh lead (it only ever
    # reaches assigned/retained after the §12A gate) - 2026-10-23 the count
    # also re-checks that, so the fixture states it explicitly.
    now = NOW.isoformat()
    fields = dict(lead_id=lead_id, status="assigned", created_at=now, updated_at=now,
                  email=f"{lead_id}@example.com", verified_email=f"{lead_id}@example.com",
                  email_verification_status="verified",
                  email_verified_at=datetime.now(timezone.utc).isoformat())
    fields.update(overrides)
    repository.insert_lead(conn, Lead(**fields))


def _export(conn, lead_id: str, campaign_id: str, *, at: datetime) -> None:
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id=lead_id, campaign_id=campaign_id, assignment_status="exported", created_at=at.isoformat(),
    ))


def _assign(conn, lead_id: str, campaign_id: str, *, status: str, at: datetime) -> None:
    """2026-09-08 'continuous campaign-coverage/replenishment' task -
    creates a currently 'assigned'/'retained_for_future' assignment (never
    'exported') - the real shape of USABLE INVENTORY (already-qualified/
    verified assignments ready for a future outreach cycle)."""
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id=lead_id, campaign_id=campaign_id, assignment_status=status, created_at=at.isoformat(),
    ))


def _pipeline_config_with_reserve(multiplier: float) -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=25,
        expected_mailbox_distribution=[], allow_shared_sheet_ids=False,
        email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=60),
        dry_run_default=True, inventory_reserve_multiplier=multiplier,
    )


def test_daily_and_weekly_counts_scoped_independently_per_campaign(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign_a = _campaign("camp-01", 4)  # daily target 24
        campaign_b = _campaign("camp-02", 2)  # daily target 12
        pipeline_config = _pipeline_config()
        repository.sync_campaigns(conn, [campaign_a, campaign_b])

        for i in range(3):
            lead_id = f"a-lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)
        for i in range(5):
            lead_id = f"b-lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-02", at=NOW)

        status_a = compute_campaign_target_status(conn, campaign_a, pipeline_config, as_of=NOW)
        status_b = compute_campaign_target_status(conn, campaign_b, pipeline_config, as_of=NOW)

        assert status_a.daily_exported == 3
        assert status_a.daily_remaining == 21
        assert status_b.daily_exported == 5
        assert status_b.daily_remaining == 7
        # a lead exported to campaign A never counts toward campaign B
        assert status_b.daily_exported != status_a.daily_exported
    finally:
        conn.close()


def test_exports_before_today_do_not_count_toward_daily_target(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 4)
        pipeline_config = _pipeline_config()
        repository.sync_campaigns(conn, [campaign])

        yesterday = NOW - timedelta(days=1)
        _lead(conn, "old-lead")
        _export(conn, "old-lead", "camp-01", at=yesterday)
        _lead(conn, "today-lead")
        _export(conn, "today-lead", "camp-01", at=NOW)

        status = compute_campaign_target_status(conn, campaign, pipeline_config, as_of=NOW)

        assert status.daily_exported == 1  # only today's
        assert status.weekly_exported == 2  # both fall in the same Mon-Sun week
        assert status.cumulative_exported == 2
    finally:
        conn.close()


def test_exports_before_this_week_do_not_count_toward_weekly_target(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 4)
        pipeline_config = _pipeline_config()
        repository.sync_campaigns(conn, [campaign])

        last_week = NOW - timedelta(days=8)
        _lead(conn, "last-week-lead")
        _export(conn, "last-week-lead", "camp-01", at=last_week)
        _lead(conn, "this-week-lead")
        _export(conn, "this-week-lead", "camp-01", at=NOW)

        status = compute_campaign_target_status(conn, campaign, pipeline_config, as_of=NOW)

        assert status.weekly_exported == 1
        assert status.cumulative_exported == 2
    finally:
        conn.close()


def test_shortfall_is_zero_when_target_already_met(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 1)  # daily target 6
        pipeline_config = _pipeline_config()
        repository.sync_campaigns(conn, [campaign])
        for i in range(6):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        status = compute_campaign_target_status(conn, campaign, pipeline_config, as_of=NOW)

        assert status.daily_remaining == 0
        assert status.shortfall == 0
        assert status.shortfall_reasons == []  # never computed when the target is met
    finally:
        conn.close()


def test_shortfall_reason_correlates_relevant_provider_errors_in_window(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 4, industry_in=["Automotive"])
        pipeline_config = _pipeline_config()

        repository.insert_processing_error(conn, ProcessingError(
            stage="company_discovery", error_type="quota_exhausted",
            timestamp=NOW.isoformat(), provider="hunter_discover", retryable=False,
        ))

        status = compute_campaign_target_status(conn, campaign, pipeline_config, as_of=NOW)

        assert status.daily_remaining == 24  # nothing exported - full shortfall
        assert "hunter_discover: quota_exhausted" in status.shortfall_reasons
    finally:
        conn.close()


def test_recommended_apify_max_items_never_exceeds_configured_default(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        pipeline_config = _pipeline_config()
        campaigns = [_campaign("camp-01", 4)]  # daily target 24, zero exported so far
        cap = compute_recommended_apify_max_items(
            conn, campaigns, pipeline_config, configured_default=10, as_of=NOW,
        )
        assert cap == 10  # deficit (24) exceeds the configured ceiling (10) - never requests more than approved
    finally:
        conn.close()


def test_recommended_apify_max_items_shrinks_to_the_real_remaining_deficit(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        pipeline_config = _pipeline_config()
        campaign = _campaign("camp-01", 1)  # daily target 6
        repository.sync_campaigns(conn, [campaign])
        for i in range(4):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        cap = compute_recommended_apify_max_items(
            conn, [campaign], pipeline_config, configured_default=10, as_of=NOW,
        )
        assert cap == 2  # 6 - 4 already exported = 2 remaining - "do not request 100 for a 2-lead deficit"
    finally:
        conn.close()


def test_recommended_apify_max_items_never_zero_even_when_target_already_met(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        pipeline_config = _pipeline_config()
        campaign = _campaign("camp-01", 1)  # daily target 6
        repository.sync_campaigns(conn, [campaign])
        for i in range(6):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        cap = compute_recommended_apify_max_items(
            conn, [campaign], pipeline_config, configured_default=10, as_of=NOW,
        )
        assert cap == 1  # smallest possible request, never silently zero/disabled
    finally:
        conn.close()


def test_compute_all_campaign_target_statuses_never_mixes_campaigns(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        pipeline_config = _pipeline_config()
        campaigns = [_campaign("camp-01", 4), _campaign("camp-02", 2)]
        repository.sync_campaigns(conn, campaigns)
        for i in range(10):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        statuses = compute_all_campaign_target_statuses(conn, campaigns, pipeline_config, as_of=NOW)

        assert statuses["camp-01"].daily_exported == 10
        assert statuses["camp-02"].daily_exported == 0  # completely unaffected by camp-01's 10
        assert set(statuses.keys()) == {"camp-01", "camp-02"}
    finally:
        conn.close()


# =============================================================================
# 2026-09-08 "continuous campaign-coverage/replenishment" task (item 4/11):
# the reserve/buffer-aware replenishment status, and its sourcing_deficit
# figure. compute_daily_deficits() itself must stay byte-for-byte unchanged
# (outreach selection's own contract) - proven explicitly below.
# =============================================================================


def test_reserve_multiplier_zero_reproduces_plain_daily_remaining(tmp_path):
    """The default (0.0) must exactly reproduce pre-2026-09-08 behavior -
    sourcing_deficit == daily_remaining, reserve_target == 0."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 1)  # daily target 6
        pipeline_config = _pipeline_config()  # multiplier defaults to 0.0
        repository.sync_campaigns(conn, [campaign])
        for i in range(2):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        status = compute_campaign_replenishment_status(conn, campaign, pipeline_config, as_of=NOW)

        assert status.reserve_target == 0
        assert status.reserve_deficit == 0
        assert status.usable_inventory == 0
        assert status.sourcing_deficit == status.target_status.daily_remaining == 4
    finally:
        conn.close()


def test_usable_inventory_counts_only_assigned_and_retained_never_exported(tmp_path):
    """Reserve/CLAUDE.md requirement: 'Reserve must contain genuinely
    qualified/verified leads, never raw discoveries' - and never double-
    count an already-exported (already-used) assignment as spare buffer."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 1)  # daily target 6
        pipeline_config = _pipeline_config_with_reserve(1.0)  # reserve_target = 6
        repository.sync_campaigns(conn, [campaign])

        for i in range(2):
            lead_id = f"assigned-{i}"
            _lead(conn, lead_id)
            _assign(conn, lead_id, "camp-01", status="assigned", at=NOW)
        for i in range(3):
            lead_id = f"retained-{i}"
            _lead(conn, lead_id)
            _assign(conn, lead_id, "camp-01", status="retained_for_future", at=NOW)
        for i in range(4):
            lead_id = f"exported-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        status = compute_campaign_replenishment_status(conn, campaign, pipeline_config, as_of=NOW)

        # exported (4) + usable_inventory (5) = 9 total supply vs. target(6)
        # + reserve(6) = 12 required -> reserve_deficit = 12 - 9 = 3 (NOT
        # simply reserve_target - usable_inventory - the 4 already-exported
        # leads count toward "today's usable supply" too, since this
        # pipeline auto-exports the moment a lead is picked for outreach;
        # see CampaignReplenishmentStatus's own docstring).
        assert status.usable_inventory == 5  # 2 assigned + 3 retained_for_future - never the 4 exported
        assert status.reserve_target == 6
        assert status.reserve_deficit == 3
    finally:
        conn.close()


def test_sourcing_deficit_combines_todays_target_and_reserve_additively(tmp_path):
    """CLAUDE.md item 4's own formula: 'today's usable supply < target +
    reserve -> source additional leads' - additive, not a max() of two
    independent figures."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 2)  # daily target 12
        pipeline_config = _pipeline_config_with_reserve(0.5)  # reserve_target = 6
        repository.sync_campaigns(conn, [campaign])

        for i in range(2):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        status = compute_campaign_replenishment_status(conn, campaign, pipeline_config, as_of=NOW)
        assert status.target_status.daily_remaining == 10
        assert status.reserve_deficit == 6  # no surplus over target yet (exported 2 < target 12)
        assert status.sourcing_deficit == 16  # (target 12 + reserve 6) - (exported 2 + usable_inventory 0)
    finally:
        conn.close()


def test_sourcing_deficit_stays_active_when_todays_target_met_but_reserve_thin(tmp_path):
    """CLAUDE.md item 11: 'A campaign below its reserve must remain an
    active replenishment priority' - even once today's own export target
    is fully met."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 1)  # daily target 6
        pipeline_config = _pipeline_config_with_reserve(1.0)  # reserve_target = 6
        repository.sync_campaigns(conn, [campaign])
        for i in range(6):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        status = compute_campaign_replenishment_status(conn, campaign, pipeline_config, as_of=NOW)

        assert status.target_status.daily_remaining == 0  # today's exact target: fully met
        assert status.usable_inventory == 0  # nothing spare left over for tomorrow
        assert status.reserve_deficit == 6
        assert status.sourcing_deficit == 6  # still a real, active sourcing priority
    finally:
        conn.close()


def test_daily_deficits_unaffected_by_reserve_outreach_selection_contract(tmp_path):
    """compute_daily_deficits() (used by outreach selection - which
    campaign gets an ALREADY-DISCOVERED lead this cycle) must be byte-
    for-byte identical regardless of the reserve - a lead is never held
    back from outreach merely because some OTHER campaign's reserve isn't
    full."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 1)  # daily target 6
        no_reserve = _pipeline_config()
        with_reserve = _pipeline_config_with_reserve(2.0)
        repository.sync_campaigns(conn, [campaign])
        for i in range(6):
            lead_id = f"lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-01", at=NOW)

        deficits_no_reserve = compute_daily_deficits(conn, [campaign], no_reserve, as_of=NOW)
        deficits_with_reserve = compute_daily_deficits(conn, [campaign], with_reserve, as_of=NOW)

        assert deficits_no_reserve == deficits_with_reserve == {"camp-01": 0}
    finally:
        conn.close()


def test_compute_sourcing_deficits_evaluates_every_campaign_independently(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        rich = _campaign("camp-rich", 1)  # daily target 6
        empty = _campaign("camp-empty", 1)  # daily target 6
        pipeline_config = _pipeline_config_with_reserve(0.5)  # reserve_target = 3 each
        repository.sync_campaigns(conn, [rich, empty])

        for i in range(6):
            lead_id = f"rich-lead-{i}"
            _lead(conn, lead_id)
            _export(conn, lead_id, "camp-rich", at=NOW)
        for i in range(4):
            lead_id = f"rich-buffer-{i}"
            _lead(conn, lead_id)
            _assign(conn, lead_id, "camp-rich", status="retained_for_future", at=NOW)
        # camp-empty: nothing at all

        sourcing_deficits = compute_sourcing_deficits(conn, [rich, empty], pipeline_config, as_of=NOW)

        assert sourcing_deficits["camp-rich"] == 0  # supply (6 exported + 4 retained = 10) already exceeds target+reserve (9)
        assert sourcing_deficits["camp-empty"] == 9  # zero supply at all - needs the full target(6)+reserve(3)
    finally:
        conn.close()


def test_compute_all_campaign_replenishment_statuses_only_active_campaigns(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        active = _campaign("camp-active", 1)
        inactive = dataclasses.replace(_campaign("camp-inactive", 1), active=False)
        pipeline_config = _pipeline_config_with_reserve(0.5)
        repository.sync_campaigns(conn, [active, inactive])

        statuses = compute_all_campaign_replenishment_statuses(conn, [active, inactive], pipeline_config, as_of=NOW)

        assert set(statuses.keys()) == {"camp-active"}
    finally:
        conn.close()


def test_usable_inventory_counts_only_leads_that_could_be_exported_now(tmp_path):
    """2026-10-23: a retained pair on an aged-out, suppressed or no-longer-
    verified lead is NOT usable supply - counting it made a campaign look
    stocked ("target+reserve met") so it got no sourcing."""
    from datetime import timedelta

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-01", 1)
        repository.sync_campaigns(conn, [campaign])
        stale = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        _lead(conn, "fresh")
        _lead(conn, "aged", email_verified_at=stale)
        _lead(conn, "supp", suppressed=True)
        _lead(conn, "unk", email_verification_status="unknown")
        for lead_id in ("fresh", "aged", "supp", "unk"):
            _assign(conn, lead_id, "camp-01", status="retained_for_future", at=NOW)
        status = compute_campaign_replenishment_status(conn, campaign, _pipeline_config())
        assert status.usable_inventory == 1
    finally:
        conn.close()
