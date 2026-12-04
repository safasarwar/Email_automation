"""Real tests for leadgen/campaign_prep/{templates,personalize,sequence}.py.
A fake ContentStore stands in for Docs/campaigns' real template content,
which doesn't exist yet. Prep now operates per (lead, campaign) assignment
— confirmed multi-campaign architecture — not per lead.
"""

from __future__ import annotations

import pytest

from leadgen.campaign_prep.personalize import build_personalization, render_template
from leadgen.campaign_prep.sequence import prepare_campaign_content
from leadgen.campaign_prep.templates import resolve_templates
from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


class _FakeContentStore:
    def __init__(self, templates: dict[str, str], sequences: dict[str, list[dict]]):
        self.templates = templates
        self.sequences = sequences

    def get_template(self, template_id):
        return self.templates.get(template_id)

    def get_sequence(self, sequence_id):
        return self.sequences.get(sequence_id)


def _campaign(**overrides) -> Campaign:
    defaults = dict(
        campaign_id="camp-01",
        campaign_name="Test",
        domain="example.com",
        google_sheet_id="sheet",
        sheet_tab="Leads",
        priority=10,
        active=True,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )
    defaults.update(overrides)
    return Campaign(**defaults)


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="assigned", created_at="t", updated_at="t")
    defaults.update(overrides)
    return Lead(**defaults)


def _assigned(conn, lead_id, campaign_id, **overrides) -> CampaignAssignment:
    defaults = dict(
        lead_id=lead_id,
        campaign_id=campaign_id,
        assignment_status="assigned",
        score_breakdown={"score": 100},
        created_at=now_iso(),
    )
    defaults.update(overrides)
    assignment = CampaignAssignment(**defaults)
    assignment_id = repository.insert_campaign_assignment(conn, assignment)
    assignment.id = assignment_id
    return assignment


# --- personalize.py ----------------------------------------------------


def test_render_template_fills_known_tokens():
    lead = _lead(first_name="Ada", company_name="Acme")
    assert render_template("Hi {first_name} from {company_name}!", lead) == "Hi Ada from Acme!"


def test_render_template_missing_field_renders_empty_not_crash():
    lead = _lead(first_name=None)
    assert render_template("Hi {first_name}!", lead) == "Hi !"


def test_build_personalization_only_includes_configured_templates():
    lead = _lead(first_name="Ada")
    result = build_personalization("Hi {first_name}", None, lead)
    assert result == {"subject": "Hi Ada"}
    assert "body" not in result


def test_build_personalization_empty_when_nothing_configured():
    lead = _lead()
    assert build_personalization(None, None, lead) == {}


# --- templates.py --------------------------------------------------------


def test_resolve_templates_unconfigured_ids_resolve_to_none():
    campaign = _campaign()  # empty template_ids
    store = _FakeContentStore(templates={}, sequences={})
    resolved = resolve_templates(campaign, store)
    assert resolved.subject_template is None
    assert resolved.body_template is None
    assert resolved.sequence_steps == []


def test_resolve_templates_pulls_configured_content_from_store():
    campaign = _campaign(
        template_ids=TemplateIds(subject_template_id="subj-1", body_template_id="body-1", sequence_id="seq-1")
    )
    store = _FakeContentStore(
        templates={"subj-1": "Hi {first_name}", "body-1": "Body for {company_name}"},
        sequences={"seq-1": [{"step": 1, "delay_days": 0}]},
    )
    resolved = resolve_templates(campaign, store)
    assert resolved.subject_template == "Hi {first_name}"
    assert resolved.body_template == "Body for {company_name}"
    assert resolved.sequence_steps == [{"step": 1, "delay_days": 0}]


def test_resolve_templates_configured_id_missing_from_store_is_none():
    campaign = _campaign(template_ids=TemplateIds(subject_template_id="does-not-exist"))
    store = _FakeContentStore(templates={}, sequences={})
    resolved = resolve_templates(campaign, store)
    assert resolved.subject_template is None


# --- sequence.py: prepare_campaign_content ----------------------------------


def test_prepare_campaign_content_persists_personalization(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign(
            template_ids=TemplateIds(subject_template_id="subj-1", sequence_id="seq-1")
        )
        repository.sync_campaigns(conn, [campaign])
        store = _FakeContentStore(
            templates={"subj-1": "Hi {first_name}"}, sequences={"seq-1": [{"step": 1}]}
        )
        lead = _lead(first_name="Ada")
        repository.insert_lead(conn, lead)
        assignment = _assigned(conn, "l1", "camp-01")

        result = prepare_campaign_content(conn, lead, campaign, assignment, store)

        assert result.assignment_status == "campaign_prepared"
        assert result.personalization == {"subject": "Hi Ada"}
        assert result.template_id == "seq-1"
        assert result.prepared_at is not None
        assert result.id != assignment.id  # a new history row, not an in-place update

        current = repository.get_current_assignment(conn, "l1", "camp-01")
        assert current.id == result.id
        assert current.personalization == {"subject": "Hi Ada"}
    finally:
        conn.close()


def test_prepare_campaign_content_rejects_lead_campaign_mismatch(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign()
        repository.sync_campaigns(conn, [campaign])
        lead = _lead(lead_id="l1")
        other_lead = _lead(lead_id="l2")
        repository.insert_lead(conn, lead)
        repository.insert_lead(conn, other_lead)
        assignment = _assigned(conn, "l2", "camp-01")  # belongs to a different lead

        with pytest.raises(ValueError):
            prepare_campaign_content(conn, lead, campaign, assignment, _FakeContentStore({}, {}))
    finally:
        conn.close()


def test_prepare_campaign_content_rejects_unapproved_assignment(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign()
        repository.sync_campaigns(conn, [campaign])
        lead = _lead()
        repository.insert_lead(conn, lead)
        rejected = _assigned(conn, "l1", "camp-01", assignment_status="rejected")

        with pytest.raises(ValueError):
            prepare_campaign_content(conn, lead, campaign, rejected, _FakeContentStore({}, {}))
    finally:
        conn.close()


def test_prepare_campaign_content_with_no_templates_configured_yet(tmp_path):
    """The realistic current state: Docs/campaigns hasn't arrived, so
    template_ids are empty placeholders. Prep must not fabricate content —
    it should complete with empty personalization, not fail."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign()  # empty TemplateIds()
        repository.sync_campaigns(conn, [campaign])
        lead = _lead()
        repository.insert_lead(conn, lead)
        assignment = _assigned(conn, "l1", "camp-01")

        result = prepare_campaign_content(conn, lead, campaign, assignment, _FakeContentStore({}, {}))

        assert result.personalization is None
        assert result.assignment_status == "campaign_prepared"
    finally:
        conn.close()


def test_prepare_campaign_content_for_multiple_campaigns_stays_independent(tmp_path):
    """A lead approved for two campaigns gets independently prepared
    content for each — one campaign's prep must not affect the other's."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        camp_a = _campaign(campaign_id="camp-a", template_ids=TemplateIds(subject_template_id="a-subj"))
        camp_b = _campaign(campaign_id="camp-b", template_ids=TemplateIds(subject_template_id="b-subj"))
        repository.sync_campaigns(conn, [camp_a, camp_b])
        store = _FakeContentStore(templates={"a-subj": "Subject A", "b-subj": "Subject B"}, sequences={})
        lead = _lead()
        repository.insert_lead(conn, lead)
        assignment_a = _assigned(conn, "l1", "camp-a")
        assignment_b = _assigned(conn, "l1", "camp-b")

        result_a = prepare_campaign_content(conn, lead, camp_a, assignment_a, store)
        result_b = prepare_campaign_content(conn, lead, camp_b, assignment_b, store)

        assert result_a.personalization == {"subject": "Subject A"}
        assert result_b.personalization == {"subject": "Subject B"}
    finally:
        conn.close()
