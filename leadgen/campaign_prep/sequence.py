# Follow-up sequence assembly (steps and timing) — data only, no sending.
# campaign_id is carried onto every sequence-step record for traceability
# through to export.
#
# Sequence step *content* (which templates, how many steps, delays) comes
# from leadgen/campaign_prep/templates.py's ContentStore, keyed by the
# assigned campaign's template_ids.sequence_id — nothing here invents a
# step count or timing; an unconfigured/empty sequence resolves to [].
#
# This module also ties personalize.py + templates.py together into the
# one function the pipeline calls per (lead, campaign) pair:
# prepare_campaign_content(). CLAUDE.md §15: this stage prepares data
# only — it must never send email, call ReachInbox, or mark a lead as sent.
#
# Operates per (lead, campaign) assignment, not per lead — a lead approved
# for multiple campaigns gets independently prepared content for each one
# (different templates, potentially different personalization), so this
# writes a new campaign_assignments row (assignment_status=
# "campaign_prepared"), never a lead-level field.

from __future__ import annotations

import sqlite3

from leadgen.campaign_prep.personalize import build_personalization
from leadgen.campaign_prep.templates import ContentStore, resolve_templates
from leadgen.campaigns.schema import Campaign
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment, Lead


def prepare_campaign_content(
    conn: sqlite3.Connection,
    lead: Lead,
    campaign: Campaign,
    assignment: CampaignAssignment,
    content_store: ContentStore,
    *,
    run_id: str | None = None,
) -> CampaignAssignment:
    """Requires `assignment` to be that pair's CURRENT state (see
    leadgen/storage/repository.py get_current_assignment()) and already
    approved — this stage operates on an authoritatively-assigned pair
    (CLAUDE.md §3 Phase 4), never a merely-candidate or rejected one.
    "outreach_selected" (leadgen/campaigns/outreach_selection.py) is also
    accepted: it is that pair's CURRENT outreach-cycle choice, the direct
    successor state to "assigned" once a lead has more than one valid
    match — "retained_for_future" pairs are NOT passed here until a later
    cycle selects them."""
    if assignment.lead_id != lead.lead_id or assignment.campaign_id != campaign.campaign_id:
        raise ValueError(
            f"assignment {assignment.id} does not belong to lead {lead.lead_id} / "
            f"campaign {campaign.campaign_id}"
        )
    if assignment.assignment_status not in ("assigned", "outreach_selected", "campaign_prepared"):
        raise ValueError(
            f"assignment {assignment.id} is not in an approved state "
            f"(status={assignment.assignment_status!r}); campaign prep requires an approved assignment"
        )

    resolved = resolve_templates(campaign, content_store)
    personalization = build_personalization(resolved.subject_template, resolved.body_template, lead)

    new_assignment = CampaignAssignment(
        lead_id=lead.lead_id,
        campaign_id=campaign.campaign_id,
        assignment_status="campaign_prepared",
        score_breakdown=assignment.score_breakdown,
        personalization=personalization or None,
        template_id=campaign.template_ids.sequence_id or None,
        prepared_at=now_iso(),
        run_id=run_id,
        created_at=now_iso(),
    )
    new_id = repository.insert_campaign_assignment(conn, new_assignment)
    new_assignment.id = new_id
    return new_assignment
