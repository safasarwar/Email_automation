# Campaign lead-QUANTITY targets (2026-09-20 "automated campaign
# operation" requirement). Purely a CALCULATION over already-loaded
# configuration (Campaign.mailboxes, PipelineConfig.
# target_leads_per_mailbox_per_day/working_days_per_week) — no hard-coded
# per-campaign totals anywhere in this module, so a mailbox count change in
# config/campaigns.yaml (or a rate change in config/pipeline.yaml) changes
# every target automatically with zero code change (CLAUDE.md §4/§21).
#
# IMPORTANT: this module answers "how many qualified assignments should
# this campaign have per day/week", never "how many raw/scraped records to
# fetch". A target is only ever satisfied by a real (lead_id, campaign_id)
# assignment that reached assignment_status="exported" — see
# leadgen/campaigns/target_tracking.py for how that count is actually
# measured against real persisted data. This module has no knowledge of
# SQLite at all; it is pure arithmetic over config, trivially unit-tested.

from __future__ import annotations

from dataclasses import dataclass

from leadgen.campaigns.schema import Campaign, PipelineConfig


@dataclass(frozen=True)
class CampaignTarget:
    campaign_id: str
    mailbox_count: int
    target_per_mailbox_per_day: int
    working_days_per_week: int
    daily_target: int
    weekly_target: int


def compute_campaign_target(campaign: Campaign, pipeline_config: PipelineConfig) -> CampaignTarget:
    """Daily target = mailbox_count * target_leads_per_mailbox_per_day.
    Weekly target = daily_target * working_days_per_week. Both are plain
    integers derived from configuration — never a business figure invented
    or hard-coded here."""
    mailbox_count = len(campaign.mailboxes)
    per_mailbox = pipeline_config.target_leads_per_mailbox_per_day
    working_days = pipeline_config.working_days_per_week
    daily_target = mailbox_count * per_mailbox
    return CampaignTarget(
        campaign_id=campaign.campaign_id,
        mailbox_count=mailbox_count,
        target_per_mailbox_per_day=per_mailbox,
        working_days_per_week=working_days,
        daily_target=daily_target,
        weekly_target=daily_target * working_days,
    )


def compute_campaign_targets(
    campaigns: list[Campaign], pipeline_config: PipelineConfig, *, active_only: bool = True
) -> dict[str, CampaignTarget]:
    """One CampaignTarget per campaign, keyed by campaign_id. An inactive
    campaign has no operational target by default (active_only=True) —
    pass active_only=False only for reporting/audit purposes."""
    return {
        c.campaign_id: compute_campaign_target(c, pipeline_config)
        for c in campaigns
        if not active_only or c.active
    }
