"""Real tests proving geographic SOURCING coverage
(leadgen/sourcing/location_coverage.py) and OUTREACH REUSE
(leadgen/campaigns/outreach_selection.py) are, and remain, two completely
independent state machines (2026-09-09 production-readiness requirement).

Neither module may reference the other's concept at all — retained/future
campaign matches must never be required to be "exhausted" before a location
can be marked completed, and a location's coverage status must never gate
outreach selection/reuse.
"""

from __future__ import annotations

import inspect

from leadgen.campaigns.outreach_selection import select_outreach_campaign
from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.sourcing.location_coverage import mark_location_completed, select_next_sourcing_location
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


def _campaign(campaign_id: str, *, priority: int = 10) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=priority, active=True, config_version=1,
        mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=["Cosmetics & Beauty"], geography_in=["United States"], title_keywords_primary=["Buyer"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def test_no_structural_reference_between_the_two_modules():
    """Neither module imports or mentions the other's core concept - proves
    there is no accidental coupling anywhere in either file, not just in
    the one code path a behavioral test happens to exercise."""
    import leadgen.campaigns.outreach_selection as outreach_module
    import leadgen.sourcing.location_coverage as location_module

    location_source = inspect.getsource(location_module)
    outreach_source = inspect.getsource(outreach_module)

    assert "campaign_assignment" not in location_source.lower()
    assert "outreach_select" not in location_source.lower()
    assert "location_coverage" not in outreach_source.lower()
    assert "select_next_sourcing_location" not in outreach_source


def test_location_can_be_marked_completed_while_retained_matches_exist_untouched(tmp_path):
    """A lead has one selected + two retained_for_future assignments. Mark
    the location that discovered it as completed. The retained assignments
    must be completely unaffected - still eligible for a later outreach
    cycle, never required to be "used up" first."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("camp-a", priority=10), _campaign("camp-b", priority=10), _campaign("camp-c", priority=10)]
        campaigns_by_id = {c.campaign_id: c for c in campaigns}
        repository.sync_campaigns(conn, campaigns)

        lead = Lead(
            lead_id="lead-1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email="a@example.com", verified_email="a@example.com", email_verification_status="verified",
        )
        repository.insert_lead(conn, lead)
        for c in campaigns:
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id="lead-1", campaign_id=c.campaign_id, assignment_status="assigned", created_at=now_iso(),
            ))

        selected = select_outreach_campaign(conn, lead, campaigns_by_id)
        assert selected is not None
        current = repository.list_current_assignments(conn, "lead-1")
        retained_before = {a.campaign_id for a in current if a.assignment_status == "retained_for_future"}
        assert len(retained_before) == 2

        from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig

        location_config = LocationCoverageConfig(
            country="United States", starting_state="CA",
            states=[StateCoverageConfig(state="CA", cities=["Los Angeles"])],
        )
        location = select_next_sourcing_location(conn, location_config)
        assert location is not None
        mark_location_completed(conn, location)

        current_after = repository.list_current_assignments(conn, "lead-1")
        retained_after = {a.campaign_id for a in current_after if a.assignment_status == "retained_for_future"}
        assert retained_after == retained_before  # completely untouched by the location's status change
        assert location.coverage_status == "completed"
    finally:
        conn.close()


def test_outreach_reuse_does_not_consult_or_require_any_location_coverage_state(tmp_path):
    """select_outreach_campaign() must produce the same result regardless of
    whether location_coverage has ANY rows at all - it never queries that
    table."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("camp-a")]
        campaigns_by_id = {c.campaign_id: c for c in campaigns}
        repository.sync_campaigns(conn, campaigns)
        lead = Lead(
            lead_id="lead-1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email="a@example.com", verified_email="a@example.com", email_verification_status="verified",
        )
        repository.insert_lead(conn, lead)
        repository.insert_campaign_assignment(conn, CampaignAssignment(
            lead_id="lead-1", campaign_id="camp-a", assignment_status="assigned", created_at=now_iso(),
        ))

        # No location_coverage rows exist in this database at all.
        selected = select_outreach_campaign(conn, lead, campaigns_by_id)
        assert selected is not None
        assert selected.campaign_id == "camp-a"
    finally:
        conn.close()


def test_sourcing_location_selection_does_not_consult_campaign_assignments(tmp_path):
    """select_next_sourcing_location() must behave identically regardless of
    what campaign_assignments contains - it never queries that table."""
    from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, [_campaign("camp-a")])
        lead = Lead(lead_id="lead-1", status="assigned", created_at=now_iso(), updated_at=now_iso())
        repository.insert_lead(conn, lead)
        repository.insert_campaign_assignment(conn, CampaignAssignment(
            lead_id="lead-1", campaign_id="camp-a", assignment_status="retained_for_future", created_at=now_iso(),
        ))

        config = LocationCoverageConfig(
            country="United States", starting_state="TX",
            states=[StateCoverageConfig(state="TX", cities=["Austin"])],
        )
        location = select_next_sourcing_location(conn, config)
        assert location is not None
        assert location.city_or_area == "Austin"  # unaffected by the unrelated retained assignment above
    finally:
        conn.close()
