"""Real tests for the 2026-09-22 "campaign fulfillment must be deficit-
driven" fix.

Root cause this fixes (confirmed from a real scheduled production run):
leadgen/campaigns/outreach_selection.py's select_outreach_campaign() picked
exactly one of a lead's valid campaign matches using a FIXED key
(configured priority, then structural industry-count breadth, then
campaign_id) — completely blind to which campaigns actually still needed
today's leads. With all 8 real campaigns tied on priority, this key is a
static function of campaign STRUCTURE alone, so it picks the exact same
winner every single cycle for any given set of eligible campaigns,
regardless of demand — confirmed by a real run where camp-03/camp-04 won
every cycle while campaigns with a genuine daily deficit got nothing.

These tests prove the fix: `campaign_deficits` (leadgen.campaigns.
target_tracking.compute_daily_deficits()) now makes the pick PREFER a
still-deficient campaign among the lead's already-qualified matches —
never inventing a match, never bypassing qualification (router.py,
unchanged), never duplicating a lead. Omitting `campaign_deficits`
reproduces the OLD selection exactly (tested here and already proven by
every pre-existing test in tests/test_outreach_selection.py, all of which
still pass unmodified).
"""

from __future__ import annotations

from leadgen.campaigns.outreach_selection import select_outreach_campaign
from leadgen.campaigns.schema import Campaign, ICPRules, PipelineConfig, RetryConfig, TemplateIds
from leadgen.campaigns.target_tracking import compute_daily_deficits
from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_outreach_cycle
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


def _campaign(campaign_id, *, mailboxes=1, industries=None, priority=10, active=True) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=priority, active=active,
        config_version=1, mailboxes=[f"a{i}@{campaign_id}.example.com" for i in range(mailboxes)],
        icp_rules=ICPRules(industry_in=industries or ["A", "B", "C", "D"], geography_in=["United States"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _pipeline_config(**overrides) -> PipelineConfig:
    from leadgen.campaigns.schema import MailboxDistributionEntry
    defaults = dict(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
        dry_run_default=False,
        target_leads_per_mailbox_per_day=6, working_days_per_week=5,
    )
    defaults.update(overrides)
    return PipelineConfig(**defaults)


def _lead(lead_id="l1", **overrides) -> Lead:
    defaults = dict(
        lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso(),
        email=f"{lead_id}@example.com", verified_email=f"{lead_id}@example.com", email_verification_status="verified", email_verified_at=now_iso(),
    )
    defaults.update(overrides)
    return Lead(**defaults)


def _db(tmp_path, campaigns):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)
    return conn


def _assign(conn, lead_id, campaign_id, *, status="assigned"):
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id=lead_id, campaign_id=campaign_id, assignment_status=status, created_at=now_iso(),
    ))


def _export(conn, lead_id, campaign_id):
    repository.insert_lead(conn, Lead(lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso()))
    _assign(conn, lead_id, campaign_id, status="exported")


# --- select_outreach_campaign(): unit-level deficit preference -------------


def test_without_campaign_deficits_selection_is_unchanged_from_before_the_fix(tmp_path):
    """The narrowest-breadth campaign (old, fixed tie-break) still wins
    when no deficit info is supplied - exact backward compatibility."""
    narrow = _campaign("narrow", industries=["A"])
    broad = _campaign("broad", industries=["A", "B", "C", "D", "E", "F"])
    conn = _db(tmp_path, [narrow, broad])
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        _assign(conn, "l1", "narrow")
        _assign(conn, "l1", "broad")

        selected = select_outreach_campaign(conn, lead, {"narrow": narrow, "broad": broad})

        assert selected.campaign_id == "narrow"
        assert selected.score_breakdown["outreach_selection"]["decisive_factor"] == "structural_specificity_fallback"
    finally:
        conn.close()


def test_deficit_preference_overrides_the_structural_tie_break(tmp_path):
    """The real fix: even though 'narrow' would normally win on structural
    breadth, 'broad' wins here because it still has a real deficit today
    and 'narrow' has already met its target."""
    narrow = _campaign("narrow", mailboxes=1, industries=["A"])  # daily target 6
    broad = _campaign("broad", mailboxes=1, industries=["A", "B", "C", "D", "E", "F"])  # daily target 6
    conn = _db(tmp_path, [narrow, broad])
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        _assign(conn, "l1", "narrow")
        _assign(conn, "l1", "broad")

        # narrow already fully met today (6/6); broad has zero so far.
        campaign_deficits = {"narrow": 0, "broad": 6}

        selected = select_outreach_campaign(
            conn, lead, {"narrow": narrow, "broad": broad}, campaign_deficits=campaign_deficits,
        )

        assert selected.campaign_id == "broad"
        reason = selected.score_breakdown["outreach_selection"]
        assert reason["decisive_factor"] == "campaign_deficit_preference"
        assert reason["campaign_deficit_at_selection"] == 6
    finally:
        conn.close()


def test_deficit_preference_never_excludes_an_already_fulfilled_campaign(tmp_path):
    """A campaign that already met its target can still legitimately win
    when it is the lead's ONLY eligible match - deficit awareness is a
    preference among candidates, never a filter that drops a valid one."""
    only_option = _campaign("only-option", mailboxes=1)
    conn = _db(tmp_path, [only_option])
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        _assign(conn, "l1", "only-option")

        selected = select_outreach_campaign(
            conn, lead, {"only-option": only_option}, campaign_deficits={"only-option": 0},
        )

        assert selected is not None
        assert selected.campaign_id == "only-option"
    finally:
        conn.close()


def test_deficit_preference_falls_back_to_existing_rule_among_equally_deficient_campaigns(tmp_path):
    """When multiple candidates are ALL still deficient by the SAME share
    of their own targets, the existing (priority, structural-specificity,
    campaign_id) rule still decides among them - the fix adds preference
    LEVELS, it does not replace the existing business rule. (2026-10-23:
    equal unmet SHARE is the tie now - see the next test for unequal.)"""
    narrow = _campaign("narrow", industries=["A"])
    broad = _campaign("broad", industries=["A", "B", "C", "D", "E", "F"])
    conn = _db(tmp_path, [narrow, broad])
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        _assign(conn, "l1", "narrow")
        _assign(conn, "l1", "broad")

        selected = select_outreach_campaign(
            conn, lead, {"narrow": narrow, "broad": broad}, campaign_deficits={"narrow": 3, "broad": 3},
        )

        assert selected.campaign_id == "narrow"  # equally deficient -> old structural rule decides
        assert selected.score_breakdown["outreach_selection"]["decisive_factor"] == "structural_specificity_fallback"
    finally:
        conn.close()


def test_the_campaign_with_the_larger_unmet_share_of_its_target_wins(tmp_path):
    """2026-10-23 real defect: camp-03 (1 mailbox, the broadest industry
    list) lost EVERY shared lead to camp-01/02/04 on the structural
    fallback while their big 24/day targets stayed open - it received 0 of
    the 9 leads it was eligible for. Unmet share of its OWN target now
    decides first: camp-03 at 6/6 unmet beats camp-01 at 20/24."""
    small_broad = _campaign("camp-03", mailboxes=1, industries=["A", "B", "C", "D", "E", "F"])
    big_narrow = _campaign("camp-01", mailboxes=4, industries=["A"])
    conn = _db(tmp_path, [small_broad, big_narrow])
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)
        _assign(conn, "l1", "camp-03")
        _assign(conn, "l1", "camp-01")
        selected = select_outreach_campaign(
            conn, lead, {"camp-03": small_broad, "camp-01": big_narrow},
            campaign_deficits={"camp-03": 6, "camp-01": 20},
        )
        assert selected.campaign_id == "camp-03"
        assert selected.score_breakdown["outreach_selection"]["decisive_factor"] == "campaign_deficit_share_preference"
    finally:
        conn.close()


# --- run_outreach_cycle(): integration-level, multiple leads/campaigns -----


def _seed_shared_leads(conn, campaigns, n: int) -> None:
    repository.sync_campaigns(conn, campaigns)
    for i in range(n):
        lead_id = f"lead-{i}"
        repository.insert_lead(conn, Lead(
            lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email=f"{lead_id}@{lead_id}-co.com", verified_email=f"{lead_id}@{lead_id}-co.com", email_verification_status="verified", email_verified_at=now_iso(),
        ))
        _assign(conn, lead_id, "narrow")
        _assign(conn, lead_id, "broad")


def test_run_outreach_cycle_without_the_fix_piles_every_lead_onto_one_campaign(tmp_path):
    """Baseline (the real, confirmed bug): several leads each valid for
    the SAME two campaigns, with no `pipeline_config` (deficit-blind, the
    exact old behavior) - ALL of them go to whichever campaign wins the
    fixed structural tie-break, EVEN PAST that campaign's own daily
    target (10 leads sent to 'narrow' even though its target is only 6),
    while 'broad' receives zero, forever - exactly what a real scheduled
    production run confirmed happening to camp-03/camp-04 vs. the rest."""
    narrow = _campaign("narrow", mailboxes=1, industries=["A"])
    broad = _campaign("broad", mailboxes=1, industries=["A", "B", "C", "D", "E", "F"])
    campaigns = [narrow, broad]

    conn = connect(tmp_path / "baseline.db")
    init_db(conn)
    try:
        _seed_shared_leads(conn, campaigns, 10)

        result = run_outreach_cycle(
            conn, {c.campaign_id: c for c in campaigns}, _EmptyContentStore(), InMemorySheetWriter(),
            RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
            dry_run=False,  # pipeline_config omitted -> old, deficit-blind behavior
        )
        assert result.exported == 10
        for i in range(10):
            assert repository.get_current_assignment(conn, f"lead-{i}", "narrow").assignment_status == "exported"
            assert repository.get_current_assignment(conn, f"lead-{i}", "broad").assignment_status == "retained_for_future"
    finally:
        conn.close()


def test_run_outreach_cycle_with_the_fix_spreads_shared_leads_across_deficient_campaigns(tmp_path):
    """The fix: same setup, but with `pipeline_config` supplied, and MORE
    leads than either campaign's own daily target (10 leads, target 6
    each) - enough to prove the real crossover behavior: 'narrow' still
    wins first (both campaigns start equally deficient, so the existing
    structural rule still applies while both remain deficient), but the
    INSTANT narrow's target is met it stops winning — 'broad' picks up
    every remaining lead instead of being starved forever, which is
    exactly the real production defect this fixes (the OLD code kept
    piling every lead onto the same campaign even past its own target,
    while the other received nothing, ever)."""
    narrow = _campaign("narrow", mailboxes=1, industries=["A"])   # daily target 6
    broad = _campaign("broad", mailboxes=1, industries=["A", "B", "C", "D", "E", "F"])  # daily target 6
    campaigns = [narrow, broad]
    pipeline_config = _pipeline_config()

    conn = connect(tmp_path / "fixed.db")
    init_db(conn)
    try:
        _seed_shared_leads(conn, campaigns, 10)

        result = run_outreach_cycle(
            conn, {c.campaign_id: c for c in campaigns}, _EmptyContentStore(), InMemorySheetWriter(),
            RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
            dry_run=False, pipeline_config=pipeline_config,
        )
        assert result.exported == 10

        narrow_wins = sum(
            1 for i in range(10) if repository.get_current_assignment(conn, f"lead-{i}", "narrow").assignment_status == "exported"
        )
        broad_wins = 10 - narrow_wins
        # 2026-10-23: equal targets -> the leads now ALTERNATE by unmet
        # share (each campaign's deficit is worked in proportion), instead
        # of the old "fill narrow to its target first". Neither campaign is
        # starved and neither is overshot past its own target (6).
        assert narrow_wins == 5 and broad_wins == 5
        assert narrow_wins <= 6 and broad_wins <= 6
    finally:
        conn.close()


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def test_a_campaign_with_zero_matching_inventory_is_not_starved_by_a_shared_favorite(tmp_path):
    """A third campaign with NO leads at all today must still show up as a
    real, reported deficit - never silently ignored merely because two
    OTHER campaigns had inventory to work with."""
    narrow = _campaign("narrow", mailboxes=1, industries=["A"])
    broad = _campaign("broad", mailboxes=1, industries=["A", "B"])
    empty_campaign = _campaign("empty", mailboxes=1, industries=["Z"])  # no leads ever match this one here
    campaigns = [narrow, broad, empty_campaign]
    pipeline_config = _pipeline_config()

    conn = _db(tmp_path, campaigns)
    try:
        lead_id = "lead-0"
        repository.insert_lead(conn, Lead(lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso(),
                                           email="a@x.com", verified_email="a@x.com", email_verification_status="verified", email_verified_at=now_iso()))
        _assign(conn, lead_id, "narrow")
        _assign(conn, lead_id, "broad")

        run_outreach_cycle(
            conn, {c.campaign_id: c for c in campaigns}, _EmptyContentStore(), InMemorySheetWriter(),
            RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
            dry_run=False, pipeline_config=pipeline_config,
        )

        deficits = compute_daily_deficits(conn, campaigns, pipeline_config)
        # Exactly one of narrow/broad "won" the one lead this cycle (its
        # deficit dropped by 1); the other stayed at its full target. The
        # "empty" campaign - which had zero matching leads at all - is
        # STILL present, still evaluated, and still reports its FULL
        # deficit: never silently dropped just because narrow/broad had
        # inventory to work with.
        assert sorted(deficits.values()) == [5, 6, 6]
        assert deficits["empty"] == 6
    finally:
        conn.close()
