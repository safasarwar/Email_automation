"""Real tests for leadgen/campaigns/router.py (CLAUDE.md §3 Phases 3-4).

CONFIRMED ARCHITECTURE: a lead may validly match zero, one, or several
campaigns simultaneously; router.py retains every valid match rather than
forcing a single winner. Synthetic campaigns/ICP rules only — never
Docs/campaigns business rules.
"""

from __future__ import annotations

import pytest

from leadgen.campaigns.router import (
    LOCAL_EVIDENCE_ASSIGNMENT_STATUS,
    create_local_evidence_review_assignment,
    preview_local_evidence_routing,
    route_lead,
)
from leadgen.campaigns.schema import Campaign, ICPRules, LeadsFinderKeywords, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead, LeadSource


def _campaign(
    campaign_id, *, priority=10, minimum_score=60, exclusions=None, active=True,
    leadsfinder_keywords=None, **icp_overrides,
) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=campaign_id,
        domain="example.com",
        google_sheet_id="sheet",
        sheet_tab="Leads",
        priority=priority,
        active=active,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(**icp_overrides),
        minimum_score=minimum_score,
        exclusions=exclusions or [],
        template_ids=TemplateIds(),
        leadsfinder_keywords=leadsfinder_keywords,
    )


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="scored", created_at=now_iso(), updated_at=now_iso(), candidate_campaign_ids=[])
    defaults.update(overrides)
    return Lead(**defaults)


def _db(tmp_path, campaigns):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)
    return conn


def test_lead_matches_only_one_candidate_is_assigned(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"]), _campaign("camp-b", industry_in=["Retail"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", candidate_campaign_ids=["camp-a", "camp-b"])
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "assigned"
        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert [a.campaign_id for a in current] == ["camp-a"]
        assert current[0].score_breakdown["score"] == 100
    finally:
        conn.close()


def test_lead_matches_no_candidate_is_unmatched(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"], minimum_score=100)]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="Retail", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "unmatched"
        assert repository.list_current_assignments(conn, "l1", status="assigned") == []
    finally:
        conn.close()


def test_lead_matches_multiple_candidates_retains_both_no_ambiguity(tmp_path):
    """The core confirmed behavior: a candle company relevant to both a
    specialist campaign and a broad campaign keeps BOTH assignments — no
    forced single winner, no automatic quarantine."""
    campaigns = [
        _campaign("camp-specialist", industry_in=["Candles"]),
        _campaign("camp-broad", geography_in=["United States"]),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Candles", country="United States",
            candidate_campaign_ids=["camp-specialist", "camp-broad"],
        )
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "assigned"
        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert {a.campaign_id for a in current} == {"camp-specialist", "camp-broad"}

        # not quarantined — multi-match is the normal case now
        assert repository.list_quarantine_entries(conn) == []
    finally:
        conn.close()


def test_priority_is_not_used_to_discard_a_valid_secondary_match(tmp_path):
    """Confirmed: priority is NOT a mandatory tie-breaker. A lower-priority
    campaign that validly matches must not be silently dropped just
    because a higher-priority campaign also matched."""
    campaigns = [
        _campaign("camp-high-priority", priority=1, geography_in=["United States"]),
        _campaign("camp-low-priority", priority=99, geography_in=["United States"]),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(country="United States", candidate_campaign_ids=["camp-high-priority", "camp-low-priority"])
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert {a.campaign_id for a in current} == {"camp-high-priority", "camp-low-priority"}
    finally:
        conn.close()


def test_rejected_candidate_gets_audit_row_but_not_current_assigned(tmp_path):
    campaigns = [
        _campaign("camp-a", industry_in=["SaaS"]),
        _campaign("camp-b", industry_in=["Retail"]),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", candidate_campaign_ids=["camp-a", "camp-b"])
        repository.insert_lead(conn, lead)

        route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        rejected = repository.get_current_assignment(conn, "l1", "camp-b")
        assert rejected.assignment_status == "rejected"
        current_assigned = repository.list_current_assignments(conn, "l1", status="assigned")
        assert [a.campaign_id for a in current_assigned] == ["camp-a"]
    finally:
        conn.close()


def test_exclusion_disqualifies_even_with_high_score(tmp_path):
    campaigns = [
        _campaign("camp-a", industry_in=["SaaS"], exclusions=[{"field": "country", "equals": "Cuba"}]),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", country="Cuba", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "unmatched"
    finally:
        conn.close()


def test_suppressed_lead_is_never_routed(tmp_path):
    campaigns = [_campaign("camp-a")]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(suppressed=True, status="suppressed", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "suppressed"  # untouched
        assert repository.list_campaign_assignments(conn, "l1") == []
    finally:
        conn.close()


def test_inactive_candidate_campaign_is_ignored(tmp_path):
    active = _campaign("camp-a", industry_in=["SaaS"])
    inactive = _campaign("camp-b", active=False, industry_in=["SaaS"])
    conn = _db(tmp_path, [active, inactive])
    try:
        lead = _lead(industry="SaaS", candidate_campaign_ids=["camp-a", "camp-b"])
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {"camp-a": active, "camp-b": inactive})

        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert [a.campaign_id for a in current] == ["camp-a"]
    finally:
        conn.close()


def test_assignment_history_is_appended_not_overwritten(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)

        route_lead(conn, lead, {c.campaign_id: c for c in campaigns}, run_id="run-1")
        route_lead(conn, lead, {c.campaign_id: c for c in campaigns}, run_id="run-2")

        history = repository.list_campaign_assignments(conn, "l1")
        assert len(history) == 2
        assert [h.run_id for h in history] == ["run-1", "run-2"]
    finally:
        conn.close()


def _insert_source(conn, lead_id, source, **raw):
    repository.insert_lead_source(
        conn,
        LeadSource(lead_id=lead_id, source=source, ingested_at=now_iso(), raw_payload=raw or None),
    )


# --- 2026-10-06 "email lead relevance fix" ------------------------------
# Phase 1: company_name/company_domain exclusions (generalizing the
# existing job_title-only mechanism). Phase 2: the industry-provenance/
# evidence gate for weak (keyword-sourced) industry stamps.


def test_company_domain_exclusion_overrides_high_score_and_executive_title(tmp_path):
    """Hard exclusion must win even when industry/geography/title all
    match and the title is a top-tier executive one - CLAUDE.md §3: 'A high
    numeric score must NEVER override wrong business type'."""
    campaigns = [
        _campaign(
            "camp-a", industry_in=["Industrial Products"], geography_in=["United States"],
            title_keywords_primary=["CEO"],
            exclusions=[{"field": "company_domain", "contains_any": ["badco.com"]}],
        ),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Industrial Products", country="United States", job_title="CEO",
            company_domain="badco.com", candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "unmatched"
        rejected = repository.get_current_assignment(conn, "l1", "camp-a")
        assert rejected.assignment_status == "rejected"
        assert "exclusion_reason" in rejected.score_breakdown
    finally:
        conn.close()


def test_company_name_exclusion_also_works(tmp_path):
    campaigns = [
        _campaign(
            "camp-a", geography_in=["United States"],
            exclusions=[{"field": "company_name", "contains_any": ["European Wax Center"]}],
        ),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            country="United States", company_name="European Wax Center",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "unmatched"
    finally:
        conn.close()


def test_weak_provenance_keyword_source_without_corroboration_is_rejected(tmp_path):
    """A lead whose industry was stamped by the broad keyword/name source,
    with NO configured keyword/name term actually appearing in its own
    company_name/company_domain, is insufficient evidence - rejected even
    though industry/title/geography all nominally match."""
    campaigns = [
        _campaign(
            "camp-a", industry_in=["Tobacco & Smoking"], geography_in=["United States"],
            title_keywords_primary=["Owner"],
            leadsfinder_keywords=LeadsFinderKeywords(
                company_keyword_includes=["cigarette", "tobacco", "cigar"],
                company_name_includes=["tobacco", "cigar", "cigarette"],
                stamp_industry="Tobacco & Smoking",
            ),
        ),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Tobacco & Smoking", country="United States", job_title="Owner",
            company_name="Eastern Carolina Organics", company_domain="easterncarolinaorganics.com",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)
        _insert_source(conn, "l1", "apify_keyword_leads_finder")

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "unmatched"
        rejected = repository.get_current_assignment(conn, "l1", "camp-a")
        assert rejected.assignment_status == "rejected"
        assert rejected.score_breakdown["rejected_reason"] == "insufficient_evidence"
    finally:
        conn.close()


def test_weak_provenance_keyword_source_with_corroboration_is_assigned(tmp_path):
    """The gate must NOT blanket-reject every keyword-sourced lead - one
    whose company name genuinely contains the matched keyword is
    corroborated and assigned normally."""
    campaigns = [
        _campaign(
            "camp-a", industry_in=["Soap & Bath"], geography_in=["United States"],
            title_keywords_primary=["Owner"],
            leadsfinder_keywords=LeadsFinderKeywords(
                company_keyword_includes=["soap"], company_name_includes=["soap"],
                stamp_industry="Soap & Bath",
            ),
        ),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Soap & Bath", country="United States", job_title="Owner",
            company_name="Oregon Soap Company", company_domain="oregonsoapcompany.com",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)
        _insert_source(conn, "l1", "apify_keyword_leads_finder")

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "assigned"
        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert [a.campaign_id for a in current] == ["camp-a"]
    finally:
        conn.close()


def test_strong_provenance_discovery_source_is_not_rejected_by_evidence_gate(tmp_path):
    """A lead discovered via a confirmed-taxonomy source (not the broad
    keyword source) must never be rejected by this gate merely for lacking
    a keyword/name vocabulary to corroborate against - 'a legitimate lead
    must not be rejected merely because its discovery source used a broad
    taxonomy'."""
    campaigns = [
        _campaign(
            "camp-a", industry_in=["Industrial Products"], geography_in=["United States"],
            title_keywords_primary=["CEO"],
            # no leadsfinder_keywords at all - mirrors the real broad campaigns
        ),
    ]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Industrial Products", country="United States", job_title="CEO",
            company_name="Reotemp Instruments", company_domain="reotemp.com",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)
        _insert_source(conn, "l1", "hunter_discover")

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "assigned"
    finally:
        conn.close()


def test_lead_with_no_source_record_at_all_is_not_rejected_by_evidence_gate(tmp_path):
    """A hand-inserted/test lead with no lead_sources row at all must not be
    treated as weak provenance by default - fail-closed only applies to a
    CONFIRMED weak source, never to an absence of data."""
    campaigns = [_campaign("camp-a", industry_in=["Industrial Products"], geography_in=["United States"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Industrial Products", country="United States",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "assigned"
    finally:
        conn.close()


def test_rerouting_after_data_change_updates_current_state():
    """If a later run's data no longer supports a previously-assigned
    campaign, the new row becomes current — contradictory simultaneous
    states can't persist since only the latest row per pair counts."""
    import tempfile
    from pathlib import Path

    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    with tempfile.TemporaryDirectory() as tmp:
        conn = connect(Path(tmp) / "t.db")
        init_db(conn)
        repository.sync_campaigns(conn, campaigns)
        try:
            lead = _lead(industry="SaaS", candidate_campaign_ids=["camp-a"])
            repository.insert_lead(conn, lead)
            route_lead(conn, lead, {"camp-a": campaigns[0]}, run_id="run-1")
            assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == "assigned"

            lead.industry = "Retail"  # data changed between runs
            repository.update_lead(conn, lead)
            route_lead(conn, lead, {"camp-a": campaigns[0]}, run_id="run-2")

            assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == "rejected"
            assert repository.list_current_assignments(conn, "l1", status="assigned") == []
        finally:
            conn.close()


# ============================================================================
# 2026-10-10 "Investigate and safely prepare routing for locally plausible
# leads" — preview_local_evidence_routing() (NOT route_lead(), which stays
# completely untouched/unaffected by this whole section — see the explicit
# regression test below).
# ============================================================================


def test_locally_plausible_lead_that_would_match_is_previewed_as_would_pass(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        previews = preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        assert len(previews) == 1
        assert previews[0].campaign_id == "camp-a"
        assert previews[0].would_pass is True
        assert previews[0].score == 100
        assert previews[0].rejected_reason is None
    finally:
        conn.close()


def test_locally_plausible_lead_that_would_not_match_is_previewed_as_rejected(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"], minimum_score=100)]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Retail", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        previews = preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        assert len(previews) == 1
        assert previews[0].would_pass is False
    finally:
        conn.close()


def test_preview_uses_the_same_exclusion_and_title_gates_as_route_lead(tmp_path):
    """Not a reimplementation that could silently drift - same rejection for
    the same reason route_lead() itself would produce (exclusion rule)."""
    campaigns = [_campaign("camp-a", industry_in=["SaaS"], exclusions=[{"field": "country", "equals": "Cuba"}])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", country="Cuba",
            email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        previews = preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        assert previews[0].would_pass is False
        assert previews[0].exclusion_reason is not None
    finally:
        conn.close()


def test_preview_makes_no_database_write_of_any_kind(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)
        before_lead = repository.get_lead(conn, "l1")

        preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        assert repository.list_campaign_assignments(conn, "l1") == []  # no assignment row of any kind
        after_lead = repository.get_lead(conn, "l1")
        assert after_lead.status == before_lead.status  # lead row itself untouched
        assert after_lead.updated_at == before_lead.updated_at
    finally:
        conn.close()


def test_preview_never_sets_or_implies_externally_verified_status(tmp_path):
    """The preview computes campaign FIT only - it must never touch, read
    for its own purposes beyond candidacy, or imply anything about
    email_verification_status. Still 'unknown' after the call."""
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        after_lead = repository.get_lead(conn, "l1")
        assert after_lead.email_verification_status == "unknown"
        assert after_lead.email_local_evidence_level == "locally_plausible"
    finally:
        conn.close()


def test_suppressed_lead_preview_returns_empty_and_writes_nothing(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            suppressed=True, status="suppressed", industry="SaaS",
            email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        previews = preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        assert previews == []
        assert repository.list_campaign_assignments(conn, "l1") == []
    finally:
        conn.close()


def test_duplicate_lead_preview_returns_empty_and_writes_nothing(tmp_path):
    """CLAUDE.md §12: a merged-away record must never be routed - previewed
    or otherwise."""
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        canonical = _lead(lead_id="canonical-l9", industry="SaaS")
        repository.insert_lead(conn, canonical)
        lead = _lead(
            status="duplicate", duplicate_of_lead_id="canonical-l9", industry="SaaS",
            email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        previews = preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        assert previews == []
        assert repository.list_campaign_assignments(conn, "l1") == []
    finally:
        conn.close()


def test_ordinary_verified_routing_is_byte_for_byte_unaffected_by_the_preview_function_existing(tmp_path):
    """Regression guard: route_lead()'s own verified-only contract and
    output must be completely untouched by this whole 2026-10-10 addition -
    calling the new preview function first (or not at all) must never
    change what route_lead() itself decides or persists for a genuinely
    verified lead."""
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", email_verification_status="verified", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)

        # Calling the new preview function first must have zero effect on
        # what route_lead() subsequently decides/persists.
        preview_local_evidence_routing(conn, lead, {c.campaign_id: c for c in campaigns})

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "assigned"
        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert [a.campaign_id for a in current] == ["camp-a"]
    finally:
        conn.close()


def test_local_evidence_assignment_status_is_excluded_from_outreach_selection_eligibility():
    """leadgen/campaigns/outreach_selection.py's _ELIGIBLE_FOR_SELECTION is
    the gate select_outreach_campaign() uses to decide which (lead,
    campaign) pairs are even candidates for this cycle's outreach pick -
    the reserved local-evidence status must never appear there."""
    from leadgen.campaigns.outreach_selection import _ELIGIBLE_FOR_SELECTION

    assert LOCAL_EVIDENCE_ASSIGNMENT_STATUS not in _ELIGIBLE_FOR_SELECTION


def test_local_evidence_assignment_status_is_excluded_from_the_automatic_outreach_cycle_discovery_query():
    """leadgen/pipeline.py run_outreach_cycle()'s own discovery query
    (repository.list_lead_ids_with_current_assignment_status) is called with
    a hardcoded ["assigned", "retained_for_future"] literal - the reserved
    local-evidence status must never be one of those two literal values,
    or a future assignment using it would be silently swept into the
    automatic batch outreach cycle regardless of allow_local_evidence_export."""
    assert LOCAL_EVIDENCE_ASSIGNMENT_STATUS not in ("assigned", "retained_for_future")


def test_local_evidence_assignment_status_is_excluded_from_the_export_gate():
    """leadgen/export/final_validation.py's _EXPORTABLE_ASSIGNMENT_STATUSES
    is what export_lead() checks before ever writing to a real Sheet - the
    reserved local-evidence status must never appear there either."""
    from leadgen.export.final_validation import _EXPORTABLE_ASSIGNMENT_STATUSES

    assert LOCAL_EVIDENCE_ASSIGNMENT_STATUS not in _EXPORTABLE_ASSIGNMENT_STATUSES


def test_local_evidence_assignment_status_is_excluded_from_campaign_prep_whitelist(tmp_path):
    """leadgen/campaign_prep/sequence.py refuses to prepare content for any
    assignment_status outside its own small whitelist - the reserved
    local-evidence status must never be in it, so even if a future caller
    mistakenly tried to prepare content for one, it would be refused."""
    import pytest

    from leadgen.campaign_prep.sequence import prepare_campaign_content
    from leadgen.storage.models import CampaignAssignment

    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)
        repository.insert_campaign_assignment(
            conn,
            CampaignAssignment(
                lead_id="l1", campaign_id="camp-a", assignment_status=LOCAL_EVIDENCE_ASSIGNMENT_STATUS,
                created_at=now_iso(),
            ),
        )
        stored_assignment = repository.get_current_assignment(conn, "l1", "camp-a")

        with pytest.raises(ValueError):
            prepare_campaign_content(conn, lead, campaigns[0], stored_assignment, content_store=None)
    finally:
        conn.close()


# ============================================================================
# 2026-10-10 "Implement Isolated Local-Evidence Routing — One-Lead Test
# Only" — create_local_evidence_review_assignment()
# ============================================================================


def test_eligible_locally_plausible_lead_receives_the_review_only_status(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        assignment = create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert assignment.assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS
        stored = repository.get_current_assignment(conn, "l1", "camp-a")
        assert stored.assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS

        # Lead record itself must be completely untouched by this path.
        after_lead = repository.get_lead(conn, "l1")
        assert after_lead.email_verification_status == "unknown"
        assert after_lead.email_local_evidence_level == "locally_plausible"
        assert after_lead.status == lead.status  # route_lead()'s own lead.status="assigned" side effect never happens here
    finally:
        conn.close()


def test_externally_verified_routing_still_behaves_exactly_as_before(tmp_path):
    """route_lead()'s own verified-only path/output must be completely
    unaffected by this new function existing alongside it."""
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", email_verification_status="verified", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in campaigns})

        assert result.status == "assigned"
        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert [a.campaign_id for a in current] == ["camp-a"]
    finally:
        conn.close()


def test_verified_lead_without_local_evidence_cannot_use_the_review_only_path(tmp_path):
    """A genuinely verified lead's email_local_evidence_level is None (the
    local conservative check never runs once a real provider wins) - this
    path must refuse it exactly like any other non-locally_plausible lead,
    forcing route_lead() to be used instead."""
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="verified", email_local_evidence_level=None,
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        with pytest.raises(ValueError, match="not eligible"):
            create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert repository.list_campaign_assignments(conn, "l1") == []
    finally:
        conn.close()


def test_unknown_lead_with_no_local_evidence_cannot_use_the_review_only_path(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="unknown", email_local_evidence_level=None,
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        with pytest.raises(ValueError, match="not eligible"):
            create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
    finally:
        conn.close()


def test_invalid_lead_with_no_local_evidence_cannot_use_the_review_only_path(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="invalid", email_local_evidence_level=None,
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        with pytest.raises(ValueError, match="not eligible"):
            create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
    finally:
        conn.close()


def test_suppressed_locally_plausible_lead_is_rejected(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            suppressed=True, status="suppressed", industry="SaaS",
            email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        with pytest.raises(ValueError, match="suppressed"):
            create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert repository.list_campaign_assignments(conn, "l1") == []
    finally:
        conn.close()


def test_duplicate_locally_plausible_lead_is_rejected(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        canonical = _lead(lead_id="canonical-l9", industry="SaaS")
        repository.insert_lead(conn, canonical)
        lead = _lead(
            status="duplicate", duplicate_of_lead_id="canonical-l9", industry="SaaS",
            email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        with pytest.raises(ValueError, match="duplicate"):
            create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert repository.list_campaign_assignments(conn, "l1") == []
    finally:
        conn.close()


def test_no_match_locally_plausible_lead_is_rejected(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"], minimum_score=100)]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="Retail", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        with pytest.raises(ValueError, match="does not pass"):
            create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert repository.list_campaign_assignments(conn, "l1") == []
    finally:
        conn.close()


def test_repeated_invocation_cannot_create_duplicate_review_assignments(tmp_path):
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        first = create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        second = create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert first.assignment_status == second.assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS
        all_rows = repository.list_campaign_assignments(conn, "l1")
        assert len(all_rows) == 1  # second call inserted nothing
    finally:
        conn.close()


def test_existing_real_assignment_is_never_overwritten_by_the_review_only_path(tmp_path):
    """If a (lead, campaign) pair already has ANY current assignment (e.g.
    a genuine route_lead() outcome), this path must refuse rather than
    place a review-only row over it."""
    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(industry="SaaS", email_verification_status="verified", candidate_campaign_ids=["camp-a"])
        repository.insert_lead(conn, lead)
        route_lead(conn, lead, {c.campaign_id: c for c in campaigns})  # real "assigned" row
        assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == "assigned"

        # Now pretend (for this isolated test only) the lead also carries
        # local evidence - the review-only path must still refuse, because
        # a current assignment of a DIFFERENT status already exists.
        lead.email_local_evidence_level = "locally_plausible"
        with pytest.raises(ValueError, match="already has a current assignment"):
            create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == "assigned"  # untouched
    finally:
        conn.close()


def test_review_only_assignment_never_calls_verification_sheets_or_export_functions(tmp_path, monkeypatch):
    """Direct proof, not just by-inspection: patch the real verification,
    export, and Sheets-writer entry points to raise if called at all, then
    confirm create_local_evidence_review_assignment() never touches any of
    them."""
    import leadgen.export.google_sheets as google_sheets_module
    import leadgen.verification.email_verify as email_verify_module

    def _explode(*args, **kwargs):
        raise AssertionError("must never be called by create_local_evidence_review_assignment()")

    monkeypatch.setattr(email_verify_module, "verify_email", _explode)
    monkeypatch.setattr(google_sheets_module, "export_lead", _explode)

    campaigns = [_campaign("camp-a", industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            industry="SaaS", email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            candidate_campaign_ids=["camp-a"],
        )
        repository.insert_lead(conn, lead)

        assignment = create_local_evidence_review_assignment(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        assert assignment.assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS
    finally:
        conn.close()
