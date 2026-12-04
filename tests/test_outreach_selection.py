"""Real tests for leadgen/campaigns/outreach_selection.py and
leadgen/pipeline.py's run_outreach_cycle_for_lead() / run_outreach_cycle()
(2026-09-02 multi-campaign outreach safeguard, refined 2026-09-02
follow-up: explicit/auditable selection key + AUTOMATIC batch cycle).

Concepts under test, kept deliberately separate per the task:
  1. QUALIFICATION (router.py, UNCHANGED) - every valid match still gets
     its own "assigned" row, never collapsed to one.
  2. CURRENT OUTREACH SELECTION (outreach_selection.py) - exactly one
     valid match is chosen per cycle, via an explicit, auditable
     (priority, structural-specificity-fallback, campaign_id) key — never
     a raw industry-count number pretending to encode business value.
  3. AUTOMATIC FUTURE REUSE (pipeline.py run_outreach_cycle()) - processes
     EVERY lead with an eligible retained match in one call; no human
     decides lead by lead.

Synthetic campaigns only - never Docs/campaigns business rules. No real
Hunter/API call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.outreach_selection import select_outreach_campaign
from leadgen.campaigns.router import route_lead
from leadgen.campaigns.schema import Campaign, ICPRules, RetryConfig, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_outreach_cycle, run_outreach_cycle_for_lead
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


def _campaign(campaign_id, *, industries, priority=10, active=True) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=campaign_id,
        domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}",
        sheet_tab="Leads",
        priority=priority,
        active=active,
        config_version=1,
        mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=industries, geography_in=["United States"]),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


# 4 broad campaigns of clearly distinct breadth (mirrors the real config's
# shape: camp-01 < camp-04 < camp-02 < camp-03 in industry count), all at
# the same (tied, undifferentiated) configured priority=10 - so today the
# structural-specificity fallback is what decides among them. Plus one
# narrow specialist.
_BROAD_1 = _campaign("broad-1", industries=["A", "B", "C", "D"])
_BROAD_2 = _campaign("broad-2", industries=["A", "B", "C", "D", "E", "F"])
_BROAD_3 = _campaign("broad-3", industries=["A", "B", "C", "D", "E", "F", "G"])
_BROAD_4 = _campaign("broad-4", industries=["A", "B", "C", "D", "E"])
_SPECIALIST = _campaign("specialist", industries=["A"])

_FOUR_BROAD = [_BROAD_1, _BROAD_2, _BROAD_3, _BROAD_4]
_FOUR_BROAD_PLUS_SPECIALIST = _FOUR_BROAD + [_SPECIALIST]

# 4 campaigns with genuinely EQUAL industry_in breadth (5 each) and equal
# (tied) priority - neither the priority key nor the structural fallback
# can distinguish them, so this is the fixture that specifically proves
# the FINAL, purely-arbitrary campaign_id tie-break, never a claim that
# one is "more specialist" than another because of a raw count difference.
_EQUAL_BROAD_W = _campaign("w-equal", industries=["A", "B", "C", "D", "E"])
_EQUAL_BROAD_X = _campaign("x-equal", industries=["F", "G", "H", "I", "J"])
_EQUAL_BROAD_Y = _campaign("y-equal", industries=["K", "L", "M", "N", "O"])
_EQUAL_BROAD_Z = _campaign("z-equal", industries=["P", "Q", "R", "S", "T"])
_FOUR_EQUALLY_BROAD = [_EQUAL_BROAD_W, _EQUAL_BROAD_X, _EQUAL_BROAD_Y, _EQUAL_BROAD_Z]


def _lead(**overrides) -> Lead:
    defaults = dict(
        lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
        email="a@example.com", verified_email="a@example.com", email_verification_status="verified",
    )
    defaults.update(overrides)
    return Lead(**defaults)


def _db(tmp_path, campaigns):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)
    return conn


def _mark_assigned(conn, lead_id, campaign_id, *, score=100):
    repository.insert_campaign_assignment(
        conn,
        CampaignAssignment(
            lead_id=lead_id, campaign_id=campaign_id, assignment_status="assigned",
            score_breakdown={"score": score}, created_at=now_iso(),
        ),
    )


def _mark_exported(conn, lead_id, campaign_id):
    """Simulates a completed export outcome directly (bypassing the real
    exporter, which is tested elsewhere) so tests here can focus purely on
    selection behavior against a given current state."""
    repository.insert_campaign_assignment(
        conn,
        CampaignAssignment(
            lead_id=lead_id, campaign_id=campaign_id, assignment_status="exported",
            created_at=now_iso(),
        ),
    )


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0)


# --- 1/2. exactly one selected this cycle; the rest remain stored ----------


def test_lead_matching_four_campaigns_exports_to_exactly_one_this_cycle(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        selected = select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_BROAD})

        assert selected is not None
        assert selected.assignment_status == "outreach_selected"
        # narrowest industry_in (4 entries) wins - priority ties (all 10)
        assert selected.campaign_id == "broad-1"
        # auditable: the winning row records WHY, not just what.
        reason = selected.score_breakdown["outreach_selection"]
        assert reason["decisive_factor"] == "structural_specificity_fallback"
        assert reason["configured_priority"] == 10
        assert reason["structural_specificity_breadth"] == 4
    finally:
        conn.close()


def test_other_three_valid_matches_remain_stored_not_deleted(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_BROAD})

        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, "l1")}
        assert current["broad-1"] == "outreach_selected"
        assert current["broad-2"] == "retained_for_future"
        assert current["broad-3"] == "retained_for_future"
        assert current["broad-4"] == "retained_for_future"
        # nothing is missing/deleted - the FULL append-only history still
        # holds every original "assigned" row too.
        full_history = repository.list_campaign_assignments(conn, "l1")
        assigned_rows = [h for h in full_history if h.assignment_status == "assigned"]
        assert len(assigned_rows) == 4
    finally:
        conn.close()


# --- explicit selection key: priority first, structural fallback second ----


def test_specialist_beats_broad_via_structural_fallback_when_priority_ties(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD_PLUS_SPECIALIST)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD_PLUS_SPECIALIST:
            _mark_assigned(conn, "l1", c.campaign_id)

        selected = select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_BROAD_PLUS_SPECIALIST})

        assert selected.campaign_id == "specialist"
        assert selected.score_breakdown["outreach_selection"]["decisive_factor"] == "structural_specificity_fallback"
    finally:
        conn.close()


def test_configured_priority_overrides_structural_fallback_when_client_sets_it(tmp_path):
    """The 'easy to replace later with explicit campaign priorities' path:
    once a campaign is given a lower (more preferred) priority number, it
    wins regardless of industry_in breadth - no code change required."""
    broad_but_prioritized = _campaign("broad-1", industries=["A", "B", "C", "D", "E", "F", "G", "H"], priority=1)
    specialist_lower_priority = _campaign("specialist", industries=["A"], priority=5)
    campaigns = [broad_but_prioritized, specialist_lower_priority]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in campaigns:
            _mark_assigned(conn, "l1", c.campaign_id)

        selected = select_outreach_campaign(conn, lead, {c.campaign_id: c for c in campaigns})

        assert selected.campaign_id == "broad-1"  # priority 1 beats priority 5, despite being far broader
        assert selected.score_breakdown["outreach_selection"]["decisive_factor"] == "configured_priority"
    finally:
        conn.close()


def test_four_equally_broad_campaigns_produce_deterministic_selection(tmp_path):
    """Neither priority (all tied at 10) nor structural breadth (all
    exactly 5) can distinguish these four - proves the FINAL, purely
    arbitrary campaign_id tie-break decides, and that this is recorded
    honestly as such rather than implied to be a business preference."""
    conn = _db(tmp_path, _FOUR_EQUALLY_BROAD)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_EQUALLY_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        selected = select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_EQUALLY_BROAD})

        assert selected.campaign_id == "w-equal"  # alphabetically first campaign_id
        assert selected.score_breakdown["outreach_selection"]["decisive_factor"] == "campaign_id_tiebreak"

        # deterministic: re-running against the same input (a separate,
        # fresh DB file) gives the identical answer every time.
        conn2 = connect(tmp_path / "t2.db")
        init_db(conn2)
        repository.sync_campaigns(conn2, _FOUR_EQUALLY_BROAD)
        try:
            lead2 = _lead()
            repository.insert_lead(conn2, lead2)
            for c in _FOUR_EQUALLY_BROAD:
                _mark_assigned(conn2, "l1", c.campaign_id)
            selected2 = select_outreach_campaign(conn2, lead2, {c.campaign_id: c for c in _FOUR_EQUALLY_BROAD})
            assert selected2.campaign_id == selected.campaign_id
        finally:
            conn2.close()
    finally:
        conn.close()


def test_deterministic_tiebreak_does_not_change_campaign_qualification(tmp_path):
    """The tie-break only affects WHICH match is selected for outreach -
    QUALIFICATION (which campaigns the lead validly matches) is completely
    unaffected: all four remain "current" (assigned or retained), none is
    rejected/removed because it lost the tie-break."""
    conn = _db(tmp_path, _FOUR_EQUALLY_BROAD)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_EQUALLY_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_EQUALLY_BROAD})

        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, "l1")}
        assert set(current) == {"w-equal", "x-equal", "y-equal", "z-equal"}
        assert current["w-equal"] == "outreach_selected"
        for loser in ("x-equal", "y-equal", "z-equal"):
            assert current[loser] == "retained_for_future"  # still a VALID match, not rejected
        # the original QUALIFICATION rows are still in the full history too.
        full_history = repository.list_campaign_assignments(conn, "l1")
        assert len([h for h in full_history if h.assignment_status == "assigned"]) == 4
    finally:
        conn.close()


# --- future reuse (bare selection function) ---------------------------------


def test_future_selection_reuses_retained_match_without_another_sourcing_call(tmp_path):
    """select_outreach_campaign() takes no provider/adapter argument at
    all - it is a pure DB read/write over already-persisted data, so
    reusing a retained match structurally CANNOT trigger a Hunter/sourcing
    call."""
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        first = select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_BROAD})
        assert first.campaign_id == "broad-1"
        _mark_exported(conn, "l1", "broad-1")  # simulate first cycle completing

        second = select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_BROAD})

        assert second is not None
        assert second.assignment_status == "outreach_selected"
        assert second.campaign_id == "broad-4"  # next-narrowest remaining (5 entries)
        assert second.campaign_id != "broad-1"  # not reselecting the already-exported one
        assert len(repository.list_leads(conn)) == 1  # still exactly one lead row
    finally:
        conn.close()


# --- automatic batch cycle: run_outreach_cycle() ----------------------------


def test_run_outreach_cycle_automatically_selects_next_retained_campaign_no_manual_call(tmp_path):
    """The core requirement: NOTHING here names a specific lead_id. One
    call to the batch orchestrator discovers and processes every eligible
    lead itself."""
    conn = _db(tmp_path, _FOUR_BROAD_PLUS_SPECIALIST)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD_PLUS_SPECIALIST:
            _mark_assigned(conn, "l1", c.campaign_id)

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD_PLUS_SPECIALIST}
        writer = InMemorySheetWriter()

        first_cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())
        assert first_cycle.leads_considered == 1
        assert first_cycle.selected == 1
        assert first_cycle.exported == 1
        assert repository.get_current_assignment(conn, "l1", "specialist").assignment_status == "exported"

        # 2026-11-16 client rule (leadgen/campaigns/company_claims.py): a lead
        # exported to one campaign is never exported to another - its other
        # waiting matches are recorded as rejected, with the reason.
        second_cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())
        assert second_cycle.run_id != first_cycle.run_id  # a genuinely separate cycle/run
        assert second_cycle.selected == 0 and second_cycle.exported == 0
        broad_1 = repository.get_current_assignment(conn, "l1", "broad-1")
        assert broad_1.assignment_status == "rejected"
        assert broad_1.score_breakdown["cross_campaign_block"]["blocking_campaign_id"] == "specialist"

        # both cycles are recorded in the existing runs table, distinctly
        # tagged, without any new table.
        run1 = repository.get_run(conn, first_cycle.run_id)
        assert run1.counts["cycle_type"] == "outreach_reuse"
        assert run1.counts["exported"] == 1
    finally:
        conn.close()


def test_repeated_future_cycles_consume_retained_matches_one_at_a_time(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD_PLUS_SPECIALIST)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD_PLUS_SPECIALIST:
            _mark_assigned(conn, "l1", c.campaign_id)

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD_PLUS_SPECIALIST}
        writer = InMemorySheetWriter()

        # 2026-11-16 client rule (leadgen/campaigns/company_claims.py): a lead
        # exported to one campaign is never exported to another - its other
        # waiting matches are recorded as rejected, with the reason.
        exported_counts_per_cycle = []
        for _ in range(5):
            cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())
            exported_counts_per_cycle.append(cycle.exported)

        assert exported_counts_per_cycle == [1, 0, 0, 0, 0]
        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, "l1")}
        assert current == {"specialist": "exported", "broad-1": "rejected", "broad-2": "rejected",
                           "broad-3": "rejected", "broad-4": "rejected"}
    finally:
        conn.close()


def test_once_retained_matches_exhausted_no_further_campaign_selected(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD_PLUS_SPECIALIST)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD_PLUS_SPECIALIST:
            _mark_assigned(conn, "l1", c.campaign_id)

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD_PLUS_SPECIALIST}
        writer = InMemorySheetWriter()

        # 2026-11-16 client rule (leadgen/campaigns/company_claims.py): a lead
        # exported to one campaign is never exported to another - its other
        # waiting matches are recorded as rejected, with the reason.
        for _ in range(2):  # cycle 1 exports one; cycle 2 rejects the rest
            run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())

        final_cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())

        assert final_cycle.leads_considered == 0  # lead has nothing eligible left at all
        assert final_cycle.selected == 0
        assert final_cycle.exported == 0
        assert sum(len(rows) for rows in writer.rows.values()) == 1  # one campaign only, ever
    finally:
        conn.close()


def test_run_outreach_cycle_calls_no_provider_of_any_kind(tmp_path):
    """Structural proof: run_outreach_cycle()'s signature has no
    enrichment/verification/source-adapter parameter at all - reusing
    retained matches cannot spend Hunter (or any other provider) credit."""
    import inspect

    params = inspect.signature(run_outreach_cycle).parameters
    assert "source_adapters" not in params
    assert "enrichment_provider" not in params
    assert "verification_provider" not in params
    assert "cost_policy" not in params  # nothing here needs cost-policy gating - no provider is ever called


def test_already_used_campaign_assignment_not_selected_again_by_batch_cycle(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)
        _mark_exported(conn, "l1", "broad-1")  # already used in an earlier cycle

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD}
        writer = InMemorySheetWriter()
        cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())

        assert cycle.selected == 1
        # the newly selected one is NOT the already-used broad-1
        newly_exported = [a.campaign_id for a in repository.list_current_assignments(conn, "l1") if a.assignment_status == "exported" and a.campaign_id != "broad-1"]
        assert len(newly_exported) == 1
        assert repository.get_current_assignment(conn, "l1", "broad-1").assignment_status == "exported"  # untouched, not reselected
    finally:
        conn.close()


# --- suppression / verification hard gates, at the batch level -------------


def test_suppression_blocks_future_reuse_in_batch_cycle(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)
        from leadgen.suppression import suppression_list
        suppression_list.add_email(conn, "a@example.com", reason="unsubscribe")

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD}
        writer = InMemorySheetWriter()
        cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())

        assert cycle.leads_considered == 1  # the lead WAS discovered as eligible
        assert cycle.no_eligible_match == 1  # but suppression blocked selection
        assert cycle.selected == 0
        assert writer.rows == {}
        # every original match is still just "assigned" - retained, not deleted.
        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, "l1")}
        assert all(status == "assigned" for status in current.values())
    finally:
        conn.close()


def test_unverified_lead_never_gets_a_selection_in_batch_cycle(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead(email_verification_status="risky")
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD}
        cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), InMemorySheetWriter(), _retry_config())

        assert cycle.selected == 0
        assert cycle.no_eligible_match == 1
    finally:
        conn.close()


def test_select_outreach_campaign_still_enforces_suppression_and_verification_directly(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        suppressed_lead = _lead(suppressed=True, suppression_reason="unsubscribe")
        repository.insert_lead(conn, suppressed_lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        assert select_outreach_campaign(conn, suppressed_lead, {c.campaign_id: c for c in _FOUR_BROAD}) is None

        unverified_lead = _lead(lead_id="l2", email="b@example.com", verified_email="b@example.com", email_verification_status="unknown")
        repository.insert_lead(conn, unverified_lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l2", c.campaign_id)
        assert select_outreach_campaign(conn, unverified_lead, {c.campaign_id: c for c in _FOUR_BROAD}) is None
    finally:
        conn.close()


# --- 2026-10-09 "opt-in local-evidence export policy" --------------------


def test_locally_plausible_lead_not_selected_without_the_flag(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead(email_verification_status="unknown", email_local_evidence_level="locally_plausible")
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        assert select_outreach_campaign(conn, lead, {c.campaign_id: c for c in _FOUR_BROAD}) is None
    finally:
        conn.close()


def test_locally_plausible_lead_selected_when_flag_enabled(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead(email_verification_status="unknown", email_local_evidence_level="locally_plausible")
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        selected = select_outreach_campaign(
            conn, lead, {c.campaign_id: c for c in _FOUR_BROAD}, allow_local_evidence_export=True,
        )
        assert selected is not None
        assert selected.assignment_status == "outreach_selected"
    finally:
        conn.close()


def test_suppression_still_blocks_locally_plausible_lead_even_with_flag_enabled(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead(
            email_verification_status="unknown", email_local_evidence_level="locally_plausible",
            suppressed=True, suppression_reason="unsubscribe",
        )
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        assert select_outreach_campaign(
            conn, lead, {c.campaign_id: c for c in _FOUR_BROAD}, allow_local_evidence_export=True,
        ) is None
    finally:
        conn.close()


def test_non_locally_plausible_unknown_lead_still_not_selected_with_flag_enabled(tmp_path):
    """The flag only ever accepts the EXACT "locally_plausible" value -
    a plain unknown (no recorded local evidence) must stay blocked."""
    conn = _db(tmp_path, _FOUR_BROAD)
    try:
        lead = _lead(email_verification_status="unknown", email_local_evidence_level=None)
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD:
            _mark_assigned(conn, "l1", c.campaign_id)

        assert select_outreach_campaign(
            conn, lead, {c.campaign_id: c for c in _FOUR_BROAD}, allow_local_evidence_export=True,
        ) is None
    finally:
        conn.close()


# --- multiple contacts at the same company remain independent --------------


def test_contacts_at_the_same_company_never_go_to_competing_campaigns(tmp_path):
    """2026-11-16 client rule: a company already contacted by one campaign is
    excluded from every other campaign - a second contact at the same company
    may only go to the SAME campaign (here none of contact-b's matches is the
    specialist that reached the company, so contact-b is not exported)."""
    conn = _db(tmp_path, _FOUR_BROAD_PLUS_SPECIALIST)
    try:
        lead_a = _lead(lead_id="contact-a", email="buyer@company.com", verified_email="buyer@company.com", company_domain="company.com")
        lead_b = _lead(lead_id="contact-b", email="owner@company.com", verified_email="owner@company.com", company_domain="company.com")
        repository.insert_lead(conn, lead_a)
        repository.insert_lead(conn, lead_b)
        for c in _FOUR_BROAD_PLUS_SPECIALIST:
            _mark_assigned(conn, "contact-a", c.campaign_id)
        for c in _FOUR_BROAD:  # contact-b never matched the specialist
            _mark_assigned(conn, "contact-b", c.campaign_id)

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD_PLUS_SPECIALIST}
        writer = InMemorySheetWriter()
        cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())

        assert cycle.leads_considered == 2
        assert cycle.exported == 1
        assert repository.get_current_assignment(conn, "contact-a", "specialist").assignment_status == "exported"
        for c in _FOUR_BROAD:
            pair = repository.get_current_assignment(conn, "contact-b", c.campaign_id)
            assert pair.assignment_status == "rejected"
            block = pair.score_breakdown["cross_campaign_block"]
            assert block["match"] == "same_company" and block["company_key"] == "company.com"
        assert sum(len(rows) for rows in writer.rows.values()) == 1
    finally:
        conn.close()


# --- existing qualification/routing behavior is unchanged -------------------


def test_router_qualification_layer_completely_unaffected_by_outreach_selection(tmp_path):
    """route_lead() itself (CLAUDE.md §3 Phase 3/4) must still retain
    EVERY valid match as "assigned" - outreach_selection.py is a stage
    that runs AFTER routing, never a change to routing itself."""
    conn = _db(tmp_path, _FOUR_BROAD_PLUS_SPECIALIST)
    try:
        lead = Lead(
            lead_id="l1", status="scored", created_at=now_iso(), updated_at=now_iso(),
            industry="A", country="United States",
            candidate_campaign_ids=[c.campaign_id for c in _FOUR_BROAD_PLUS_SPECIALIST],
        )
        repository.insert_lead(conn, lead)

        result = route_lead(conn, lead, {c.campaign_id: c for c in _FOUR_BROAD_PLUS_SPECIALIST})

        assert result.status == "assigned"
        current_assigned = repository.list_current_assignments(conn, "l1", status="assigned")
        assert {a.campaign_id for a in current_assigned} == {
            "broad-1", "broad-2", "broad-3", "broad-4", "specialist",
        }
        assert repository.list_quarantine_entries(conn) == []
    finally:
        conn.close()


# --- run_outreach_cycle_for_lead() remains available as a lower-level ------
# building block (used internally by run_outreach_cycle(), still directly
# callable/testable on its own)


def test_run_outreach_cycle_for_lead_still_works_standalone(tmp_path):
    conn = _db(tmp_path, _FOUR_BROAD_PLUS_SPECIALIST)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        for c in _FOUR_BROAD_PLUS_SPECIALIST:
            _mark_assigned(conn, "l1", c.campaign_id)

        campaigns_by_id = {c.campaign_id: c for c in _FOUR_BROAD_PLUS_SPECIALIST}
        writer = InMemorySheetWriter()

        first = run_outreach_cycle_for_lead(conn, "l1", campaigns_by_id, _EmptyContentStore(), writer, _retry_config())
        assert first.assignment_status == "exported"
        assert first.campaign_id == "specialist"

        # 2026-11-16 client rule (leadgen/campaigns/company_claims.py): a lead
        # exported to one campaign is never exported to another - its other
        # waiting matches are recorded as rejected, with the reason.
        second = run_outreach_cycle_for_lead(conn, "l1", campaigns_by_id, _EmptyContentStore(), writer, _retry_config())
        assert second is None
    finally:
        conn.close()


# --- rerun does not duplicate leads or consume sourcing credits ---------
# (existing full-pipeline regression, unaffected by the selection-key change)


def test_rerun_same_pipeline_data_does_not_duplicate_leads_or_call_providers_twice(tmp_path):
    from leadgen.campaigns.schema import (
        CostPolicyConfig,
        CostPolicyProvider,
        DataPolicyConfig,
        MailboxDistributionEntry,
        PipelineConfig,
    )
    from leadgen.common.provider_status import ProviderStatus
    from leadgen.enrichment.enrich import EnrichmentResult
    from leadgen.pipeline import run_pipeline
    from leadgen.sourcing.base import RawLead, SourcingResult
    from leadgen.verification.email_verify import VerificationCallResult

    class _FakeSourceAdapter:
        def __init__(self, leads):
            self.leads = leads
            self.fetch_calls = 0

        def fetch(self):
            self.fetch_calls += 1
            return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.leads)

    class _CountingEnrichment:
        def __init__(self):
            self.calls = 0

        def fetch(self, lead, fields):
            self.calls += 1
            return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={"company_domain": "example.com"})

    class _CountingVerification:
        def __init__(self):
            self.calls = 0

        def verify(self, email):
            self.calls += 1
            return VerificationCallResult(provider_status="available", raw_status="OK")

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = _FOUR_BROAD_PLUS_SPECIALIST
        repository.sync_campaigns(conn, campaigns)
        raw = [RawLead(
            source="mock_source", source_record_id="rec-1", email="a@example.com",
            country="United States", industry="A", first_name="Ada", last_name="Lovelace", job_title="Buyer",
        )]
        adapter = _FakeSourceAdapter(raw)
        enrichment = _CountingEnrichment()
        verification = _CountingVerification()
        writer = InMemorySheetWriter()
        pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=5, expected_total_mailboxes=5,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=5, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=_retry_config(), dry_run_default=False,
        )
        cost_policy = CostPolicyConfig(providers={
            "enrich": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "verify": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        })
        data_policy = DataPolicyConfig(
            fields={
                "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
                "industry": ["icp_scoring", "export"],
                "country": ["icp_scoring", "suppression", "export"],
                "job_title": ["icp_scoring", "personalization", "export"],
                "email": ["email_selection", "email_verification", "suppression", "export"],
            },
            optional_fields={},
        )

        def _one_run():
            return run_pipeline(
                conn, source_adapters=[adapter], campaigns=campaigns, pipeline_config=pipeline_config,
                cost_policy=cost_policy, data_policy=data_policy,
                enrichment_provider_name="enrich", enrichment_provider=enrichment,
                verification_provider_name="verify", verification_provider=verification,
                verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
                sheet_writer=writer,
            )

        _one_run()
        _one_run()  # exact same raw lead, second time - "the pipeline ran again"

        canonical_leads = [l for l in repository.list_leads(conn) if l.status != "duplicate"]
        assert len(canonical_leads) == 1
        assert adapter.fetch_calls == 2  # the source adapter itself is called each run (pre-existing, unrelated to this change)
        assert enrichment.calls == 1  # NOT called again - pre-enrichment dedup caught the repeat before it
        assert verification.calls == 1  # NOT re-verified either
        assert sum(len(rows) for rows in writer.rows.values()) == 1  # exactly one export, no duplicate row
    finally:
        conn.close()


# =============================================================================
# Focused multi-cycle outreach reuse test (2026-09-02 follow-up).
#
# End-to-end proof, using the REAL run_pipeline() for cycle 1 (sourcing all
# the way through export) and the REAL automatic run_outreach_cycle() batch
# orchestrator for every later cycle - the same synthetic lead's canonical
# record, contact data, and verification result are reused across all 5
# cycles this lead's 5 valid matches produce, with zero further sourcing/
# enrichment/verification provider calls after cycle 1. No real Hunter/API/
# Google Sheets call anywhere - InMemorySheetWriter only, and provider
# fakes that raise if called more than once each.
# =============================================================================


def test_multi_cycle_outreach_reuse_full_lifecycle(tmp_path):
    from leadgen.campaigns.schema import (
        CostPolicyConfig,
        CostPolicyProvider,
        DataPolicyConfig,
        MailboxDistributionEntry,
        PipelineConfig,
    )
    from leadgen.common.provider_status import ProviderStatus
    from leadgen.enrichment.enrich import EnrichmentResult
    from leadgen.export.google_sheets import export_lead
    from leadgen.pipeline import run_pipeline
    from leadgen.sourcing.base import RawLead, SourcingResult
    from leadgen.verification.email_verify import VerificationCallResult

    class _FakeSourceAdapter:
        """fetch() called once per run_pipeline() invocation - never by
        run_outreach_cycle(), which has no source_adapters parameter at
        all (structurally cannot re-source)."""

        def __init__(self, leads):
            self.leads = leads
            self.fetch_calls = 0

        def fetch(self):
            self.fetch_calls += 1
            return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.leads)

    class _OneShotEnrichment:
        """Raises if called more than once - proves no cycle after the
        first ever re-enriches this lead."""

        def __init__(self):
            self.calls = 0

        def fetch(self, lead, fields):
            self.calls += 1
            if self.calls > 1:
                raise AssertionError("enrichment must not be called again during outreach reuse")
            return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={"company_domain": "examplecandleco.com"})

    class _OneShotVerification:
        """Raises if called more than once - proves no cycle after the
        first re-verifies this lead's already-verified email."""

        def __init__(self):
            self.calls = 0

        def verify(self, email):
            self.calls += 1
            if self.calls > 1:
                raise AssertionError("verification must not be called again during outreach reuse")
            return VerificationCallResult(provider_status="available", raw_status="OK")

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        # 4 broad campaigns (distinct breadth, mirrors config/campaigns.yaml's
        # real shape) + 1 specialist, all matching this lead's industry "A".
        campaigns = _FOUR_BROAD_PLUS_SPECIALIST
        campaigns_by_id = {c.campaign_id: c for c in campaigns}
        repository.sync_campaigns(conn, campaigns)

        adapter = _FakeSourceAdapter([RawLead(
            source="mock_source", source_record_id="rec-1", email="buyer@examplecandleco.com",
            country="United States", industry="A", first_name="Ada", last_name="Lovelace", job_title="Buyer",
        )])
        enrichment = _OneShotEnrichment()
        verification = _OneShotVerification()
        writer = InMemorySheetWriter()
        pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=5, expected_total_mailboxes=5,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=5, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=_retry_config(), dry_run_default=False,
        )
        cost_policy = CostPolicyConfig(providers={
            "enrich": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "verify": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        })
        data_policy = DataPolicyConfig(
            fields={
                "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
                "industry": ["icp_scoring", "export"],
                "country": ["icp_scoring", "suppression", "export"],
                "job_title": ["icp_scoring", "personalization", "export"],
                "email": ["email_selection", "email_verification", "suppression", "export"],
            },
            optional_fields={},
        )

        # --- Cycle 1: the REAL, full pipeline path -------------------------
        run_pipeline(
            conn, source_adapters=[adapter], campaigns=campaigns, pipeline_config=pipeline_config,
            cost_policy=cost_policy, data_policy=data_policy,
            enrichment_provider_name="enrich", enrichment_provider=enrichment,
            verification_provider_name="verify", verification_provider=verification,
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=writer,
        )

        leads = [l for l in repository.list_leads(conn) if l.status != "duplicate"]
        assert len(leads) == 1
        canonical_lead_id = leads[0].lead_id
        original_email = leads[0].email
        original_verified_at = leads[0].email_verified_at

        # Deterministic expected order under the (priority, structural
        # breadth, campaign_id) key - all priorities tied at 10, so breadth
        # decides: specialist(1) < broad-1(4) < broad-4(5) < broad-2(6) < broad-3(7).
        expected_order = ["specialist", "broad-1", "broad-4", "broad-2", "broad-3"]

        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, canonical_lead_id)}
        assert current[expected_order[0]] == "exported"  # cycle 1's pick
        for still_retained in expected_order[1:]:
            assert current[still_retained] == "retained_for_future"
        assert len(writer.rows[("SHEET_specialist", "Leads")]) == 1
        assert writer.rows[("SHEET_specialist", "Leads")][0]["lead_id"] == canonical_lead_id
        assert writer.rows[("SHEET_specialist", "Leads")][0]["campaign_id"] == "specialist"
        assert adapter.fetch_calls == 1
        assert enrichment.calls == 1
        assert verification.calls == 1

        # --- Cycle 2 (2026-11-16 client rule): the other 4 matches are
        # rejected - this lead is never exported to a second campaign. -----
        result = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())
        assert (result.leads_considered, result.selected, result.exported) == (1, 0, 0)
        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, canonical_lead_id)}
        assert current == {"specialist": "exported", **{c: "rejected" for c in expected_order[1:]}}
        assert sum(len(rows) for rows in writer.rows.values()) == 1
        assert (adapter.fetch_calls, enrichment.calls, verification.calls) == (1, 1, 1)


        # --- Exhaustion: a further cycle selects nothing -----------------
        final_cycle = run_outreach_cycle(conn, campaigns_by_id, _EmptyContentStore(), writer, _retry_config())
        assert final_cycle.leads_considered == 0
        assert final_cycle.selected == 0
        assert final_cycle.exported == 0
        total_rows = sum(len(rows) for rows in writer.rows.values())
        assert total_rows == 1  # exactly one campaign, unchanged by the exhausted later cycle

        # --- Export idempotency, verified directly against the exporter ----
        # (not merely "never reselected" - the underlying export_key
        # mechanism itself refuses to duplicate a row if invoked again).
        specialist_assignment = repository.get_current_assignment(conn, canonical_lead_id, "specialist")
        lead_row = repository.get_lead(conn, canonical_lead_id)
        repeat_result = export_lead(
            conn, lead_row, campaigns_by_id["specialist"], specialist_assignment, writer, _retry_config(),
        )
        assert repeat_result.assignment_status == "exported"
        assert len(writer.rows[("SHEET_specialist", "Leads")]) == 1  # still exactly one row, no duplicate
    finally:
        conn.close()


def test_multi_cycle_outreach_reuse_specialist_selected_before_broad_in_cycle_one(tmp_path):
    """Isolated, minimal restatement of the specialist-first requirement
    specifically in the multi-cycle context: cycle 1 (the real pipeline
    path) must pick the specialist, not any of the 4 broad matches, even
    though all 5 are simultaneously valid."""
    from leadgen.campaigns.schema import (
        CostPolicyConfig,
        CostPolicyProvider,
        DataPolicyConfig,
        MailboxDistributionEntry,
        PipelineConfig,
    )
    from leadgen.common.provider_status import ProviderStatus
    from leadgen.enrichment.enrich import EnrichmentResult
    from leadgen.pipeline import run_pipeline
    from leadgen.sourcing.base import RawLead, SourcingResult
    from leadgen.verification.email_verify import VerificationCallResult

    class _FakeSourceAdapter:
        def __init__(self, leads):
            self.leads = leads

        def fetch(self):
            return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.leads)

    class _Enrichment:
        def fetch(self, lead, fields):
            return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={"company_domain": "examplesoapco.com"})

    class _Verification:
        def verify(self, email):
            return VerificationCallResult(provider_status="available", raw_status="OK")

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = _FOUR_BROAD_PLUS_SPECIALIST
        repository.sync_campaigns(conn, campaigns)
        pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=5, expected_total_mailboxes=5,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=5, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=_retry_config(), dry_run_default=False,
        )
        cost_policy = CostPolicyConfig(providers={
            "enrich": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "verify": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        })
        data_policy = DataPolicyConfig(
            fields={
                "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
                "industry": ["icp_scoring", "export"],
                "country": ["icp_scoring", "suppression", "export"],
                "job_title": ["icp_scoring", "personalization", "export"],
                "email": ["email_selection", "email_verification", "suppression", "export"],
            },
            optional_fields={},
        )
        writer = InMemorySheetWriter()

        run_pipeline(
            conn,
            source_adapters=[_FakeSourceAdapter([RawLead(
                source="mock_source", source_record_id="rec-1", email="owner@examplesoapco.com",
                country="United States", industry="A", first_name="Sam", last_name="Rivera", job_title="Owner",
            )])],
            campaigns=campaigns, pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
            enrichment_provider_name="enrich", enrichment_provider=_Enrichment(),
            verification_provider_name="verify", verification_provider=_Verification(),
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=writer,
        )

        lead = next(l for l in repository.list_leads(conn) if l.status != "duplicate")
        assert repository.get_current_assignment(conn, lead.lead_id, "specialist").assignment_status == "exported"
        for broad_id in ("broad-1", "broad-2", "broad-3", "broad-4"):
            assert repository.get_current_assignment(conn, lead.lead_id, broad_id).assignment_status == "retained_for_future"
        assert ("SHEET_broad-1", "Leads") not in writer.rows  # only the specialist's sheet was written this cycle
    finally:
        conn.close()
