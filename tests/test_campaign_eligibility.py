"""Real tests for leadgen/campaigns/eligibility.py (CLAUDE.md §3 Phase 1).
Synthetic campaigns only — never Docs/campaigns business rules."""

from __future__ import annotations

from leadgen.campaigns.eligibility import compute_and_store_candidates, compute_candidate_campaigns
from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead


def _campaign(campaign_id, *, active=True, **icp_overrides) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=campaign_id,
        domain="example.com",
        google_sheet_id="sheet",
        sheet_tab="Leads",
        priority=10,
        active=active,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(**icp_overrides),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="normalized", created_at="t", updated_at="t")
    defaults.update(overrides)
    return Lead(**defaults)


def test_no_known_fields_leaves_all_active_campaigns_as_candidates():
    campaigns = [_campaign("a", geography_in=["US"]), _campaign("b", industry_in=["SaaS"])]
    candidates = compute_candidate_campaigns(_lead(), campaigns)
    assert set(candidates) == {"a", "b"}


def test_known_excluded_country_rules_out_campaign():
    campaigns = [_campaign("a", geography_in=["US"]), _campaign("b")]
    candidates = compute_candidate_campaigns(_lead(country="Germany"), campaigns)
    assert candidates == ["b"]


def test_known_matching_country_keeps_campaign_as_candidate_not_a_match():
    campaigns = [_campaign("a", geography_in=["US", "Germany"])]
    candidates = compute_candidate_campaigns(_lead(country="Germany"), campaigns)
    assert candidates == ["a"]  # still just a candidate, not asserted as a match


def test_inactive_campaign_is_never_a_candidate():
    inactive = _campaign("a", active=False, geography_in=["US"])
    candidates = compute_candidate_campaigns(_lead(country="US"), [inactive])
    assert candidates == []


def test_company_size_known_out_of_range_rules_out():
    campaigns = [_campaign("a", company_size_min=100, company_size_max=500)]
    candidates = compute_candidate_campaigns(_lead(company_size=5), campaigns)
    assert candidates == []


def test_title_keywords_known_non_matching_rules_out():
    campaigns = [_campaign("a", title_keywords_primary=["VP Sales", "Head of Sales"])]
    candidates = compute_candidate_campaigns(_lead(job_title="Intern"), campaigns)
    assert candidates == []


def test_title_keywords_unknown_title_does_not_rule_out():
    campaigns = [_campaign("a", title_keywords_primary=["VP Sales"])]
    candidates = compute_candidate_campaigns(_lead(job_title=None), campaigns)
    assert candidates == ["a"]


def test_title_keywords_across_all_three_tiers_considered():
    campaigns = [_campaign("a", title_keywords_secondary=["Supply Chain Manager"])]
    candidates = compute_candidate_campaigns(_lead(job_title="Supply Chain Manager"), campaigns)
    assert candidates == ["a"]


def test_title_keywords_spelled_out_synonym_does_not_wrongly_rule_out():
    """Real production case (Hail & Cotton): a genuinely relevant contact
    titled 'Chief Executive Officer' must not be ruled out at Phase 1
    merely because the config only lists the abbreviation 'CEO' — Phase 1
    must recognize the same confirmed synonyms router.py's authoritative
    scoring does, not a weaker/inconsistent check of its own."""
    campaigns = [_campaign("a", title_keywords_primary=["CEO"])]
    candidates = compute_candidate_campaigns(_lead(job_title="Chief Executive Officer"), campaigns)
    assert candidates == ["a"]


def test_title_keywords_word_boundary_still_applies_at_phase_1():
    """Phase 1 must not regress to naive substring matching either — 'IT'
    must not false-match inside 'Digital' here any more than it does in
    router.py's authoritative scoring."""
    campaigns = [_campaign("a", title_keywords_primary=["IT"])]
    candidates = compute_candidate_campaigns(_lead(job_title="Digital Marketing Director"), campaigns)
    assert candidates == []


def test_compute_and_store_persists_candidates(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("camp-01", geography_in=["US"])]
        repository.sync_campaigns(conn, campaigns)
        lead = _lead(country="US")
        repository.insert_lead(conn, lead)

        updated = compute_and_store_candidates(conn, lead, campaigns)

        assert updated.candidate_campaign_ids == ["camp-01"]
        assert updated.candidate_computed_at is not None
        refetched = repository.get_lead(conn, "l1")
        assert refetched.candidate_campaign_ids == ["camp-01"]
    finally:
        conn.close()


def test_zero_candidates_marks_lead_unmatched_and_logs_assignment(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("camp-01", geography_in=["US"])]
        repository.sync_campaigns(conn, campaigns)
        lead = _lead(country="Germany")
        repository.insert_lead(conn, lead)

        updated = compute_and_store_candidates(conn, lead, campaigns, run_id="run-1")

        assert updated.candidate_campaign_ids == []
        assert updated.status == "unmatched"

        history = repository.list_campaign_assignments(conn, "l1")
        assert len(history) == 1
        assert history[0].campaign_id is None
        assert history[0].assignment_status == "unmatched"
        assert history[0].run_id == "run-1"
    finally:
        conn.close()
