"""The controlled local/mock production simulation required by the
2026-09-22 "campaign fulfillment must be deficit-driven" fix: all 8
campaigns, mirroring the REAL configured mailbox allocation (4,4,1,4,2,2,
4,4 -> daily targets 24,24,6,24,12,12,24,24 - CLAUDE.md Section 2 /
config/campaigns.yaml), with different starting inventory and deficits,
proving the orchestration attempts all eight independently rather than
stopping after whichever campaign happens to have leads available.

No real Hunter/Apify/Google Sheets call anywhere in this file — every
source is a hand-rolled fake SourceAdapter, every Sheet write goes to
leadgen.export.google_sheets.InMemorySheetWriter.
"""

from __future__ import annotations

from leadgen.campaigns.schema import (
    Campaign,
    CostPolicyConfig,
    CostPolicyProvider,
    DataPolicyConfig,
    ICPRules,
    MailboxDistributionEntry,
    PipelineConfig,
    RetryConfig,
    TemplateIds,
)
from leadgen.campaigns.target_tracking import compute_all_campaign_target_statuses, compute_daily_deficits
from leadgen.campaigns.targets import compute_campaign_targets
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_outreach_cycle, run_pipeline
from leadgen.sourcing.base import RawLead, SourcingResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead
from leadgen.verification.email_verify import VerificationCallResult

# --- the real approved mailbox allocation (CLAUDE.md Section 2) ------------
_MAILBOX_COUNTS = {
    "camp-01": 4, "camp-02": 4, "camp-03": 1, "camp-04": 4,
    "camp-05": 2, "camp-06": 2, "camp-07": 4, "camp-08": 4,
}
# Each campaign's own ICP - deliberately UNEVEN overlap, like the real
# config: some industries are shared by several campaigns, some are
# exclusive to one - so a single sourced batch legitimately helps some
# campaigns and not others, exactly like Automotive did/didn't in the real
# incident this fix addresses.
_INDUSTRIES = {
    "camp-01": ["Food & Beverage", "Cosmetics"],
    "camp-02": ["Food & Beverage", "Automotive"],
    "camp-03": ["Automotive"],
    "camp-04": ["Automotive", "Toys"],
    "camp-05": ["Vape"],
    "camp-06": ["Tobacco"],
    "camp-07": ["Candles"],
    "camp-08": ["Soap"],
}


def _campaign(campaign_id: str) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=10, active=True,
        config_version=1,
        mailboxes=[f"a{i}@{campaign_id}.example.com" for i in range(_MAILBOX_COUNTS[campaign_id])],
        icp_rules=ICPRules(industry_in=_INDUSTRIES[campaign_id], geography_in=["United States"]),
        minimum_score=1, exclusions=[], template_ids=TemplateIds(),
    )


ALL_8_CAMPAIGNS = [_campaign(cid) for cid in _MAILBOX_COUNTS]


def _pipeline_config() -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=8, expected_total_mailboxes=25,
        expected_mailbox_distribution=[
            MailboxDistributionEntry(domains=5, mailboxes_per_domain=4),
            MailboxDistributionEntry(domains=2, mailboxes_per_domain=2),
            MailboxDistributionEntry(domains=1, mailboxes_per_domain=1),
        ],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
        dry_run_default=False,
        target_leads_per_mailbox_per_day=6, working_days_per_week=5,
    )


def _cost_policy() -> CostPolicyConfig:
    return CostPolicyConfig(providers={
        "enrich": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "verify": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })


DATA_POLICY = DataPolicyConfig(fields={}, optional_fields={})


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _Enrichment:
    def fetch(self, lead, fields):
        return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={})


class _Verification:
    def verify(self, email):
        return VerificationCallResult(provider_status="available", raw_status="OK")


class _FakeSourceAdapter:
    def __init__(self, leads):
        self.leads = leads

    def fetch(self):
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.leads)


def test_real_mailbox_allocation_produces_the_approved_section_2_targets():
    """Sanity check the fixture itself matches the approved table before
    trusting anything built on top of it."""
    targets = compute_campaign_targets(ALL_8_CAMPAIGNS, _pipeline_config())
    assert {cid: t.daily_target for cid, t in targets.items()} == {
        "camp-01": 24, "camp-02": 24, "camp-03": 6, "camp-04": 24,
        "camp-05": 12, "camp-06": 12, "camp-07": 24, "camp-08": 24,
    }


def _seed_retained_inventory(conn, campaign_id: str, count: int, *, prefix: str) -> None:
    """Simulates leads ALREADY on file with a valid, currently-eligible
    match for exactly this one campaign - the 07:00 outreach cycle's
    starting inventory."""
    for i in range(count):
        lead_id = f"{prefix}-{i}"
        repository.insert_lead(conn, Lead(
            lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email=f"{lead_id}@retained.example.com", verified_email=f"{lead_id}@retained.example.com", email_verified_at=now_iso(),
            email_verification_status="verified",
        ))
        repository.insert_campaign_assignment(conn, CampaignAssignment(
            lead_id=lead_id, campaign_id=campaign_id, assignment_status="assigned", created_at=now_iso(),
        ))


def test_all_8_campaigns_are_evaluated_and_a_deficit_is_never_silently_skipped(tmp_path):
    """The core simulation: 8 campaigns start with WILDLY different
    inventory - camp-01/02 have some retained leads, camp-03 starts
    already fully met, camp-04 through camp-08 start completely empty.
    After the (deficit-aware) 07:00 outreach cycle AND the (deficit-aware)
    08:00-style fresh sourcing pass, every one of the 8 campaigns must
    have been genuinely evaluated - not just the ones that happened to
    have inventory."""
    conn = connect(tmp_path / "sim.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, ALL_8_CAMPAIGNS)
        pipeline_config = _pipeline_config()
        campaigns_by_id = {c.campaign_id: c for c in ALL_8_CAMPAIGNS}

        # --- starting inventory: deliberately uneven ---
        _seed_retained_inventory(conn, "camp-01", 3, prefix="r01")
        _seed_retained_inventory(conn, "camp-02", 2, prefix="r02")
        # camp-03: already fully met today (6/6, its whole target) via 6
        # already-EXPORTED (terminal) assignments - nothing left to select.
        for i in range(6):
            lead_id = f"already-{i}"
            repository.insert_lead(conn, Lead(lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso()))
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=lead_id, campaign_id="camp-03", assignment_status="exported", created_at=now_iso(),
            ))
        # camp-04..camp-08: zero retained inventory at all.

        # --- 07:00: outreach reuse, deficit-aware ---
        outreach_result = run_outreach_cycle(
            conn, campaigns_by_id, _EmptyContentStore(), InMemorySheetWriter(),
            pipeline_config.retry, dry_run=False, pipeline_config=pipeline_config,
        )
        assert outreach_result.exported == 5  # the 3 + 2 retained leads, nothing invented

        statuses_after_outreach = compute_all_campaign_target_statuses(conn, ALL_8_CAMPAIGNS, pipeline_config)
        assert set(statuses_after_outreach.keys()) == set(_MAILBOX_COUNTS.keys())  # all 8, always
        assert statuses_after_outreach["camp-01"].daily_exported == 3
        assert statuses_after_outreach["camp-02"].daily_exported == 2
        assert statuses_after_outreach["camp-03"].daily_remaining == 0  # already fully met - correctly not re-worked
        for cid in ("camp-04", "camp-05", "camp-06", "camp-07", "camp-08"):
            assert statuses_after_outreach[cid].daily_exported == 0
            assert statuses_after_outreach[cid].daily_remaining == statuses_after_outreach[cid].target.daily_target

        # --- 08:00-style: a fresh sourced batch, deficit-aware routing ---
        # Automotive-shaped batch: matches camp-02/03/04 (mirrors the real
        # incident) but NOT camp-01/05/06/07/08 at all.
        automotive_leads = [
            RawLead(
                source="mock_source", source_record_id=f"auto-{i}",
                first_name=f"First{i}", last_name=f"Last{i}", email=f"auto{i}@example.com",
                company_name=f"AutoCo{i}", company_domain=f"autoco{i}.example.com",
                country="United States", industry="Automotive", job_title="Buyer",
            )
            for i in range(5)
        ]
        run_pipeline(
            conn, source_adapters=[_FakeSourceAdapter(automotive_leads)], campaigns=ALL_8_CAMPAIGNS,
            pipeline_config=pipeline_config, cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="enrich", enrichment_provider=_Enrichment(),
            verification_provider_name="verify", verification_provider=_Verification(),
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(), dry_run=False,
        )

        after_sourcing = compute_all_campaign_target_statuses(conn, ALL_8_CAMPAIGNS, pipeline_config)
        assert set(after_sourcing.keys()) == set(_MAILBOX_COUNTS.keys())  # still all 8 - never collapsed

        # camp-03 already met -> the fresh Automotive leads must NOT pile
        # onto it further this run (deficit preference correctly ranks it
        # below camp-02/camp-04, which are still genuinely deficient).
        assert after_sourcing["camp-03"].daily_exported == 6  # unchanged - never overshot past its own target

        # Each of the 5 newly-sourced companies matches 3 campaigns at once
        # (camp-02/camp-03/camp-04 all have "Automotive" in icp_rules).
        # select_outreach_campaign() exports exactly ONE match per lead THIS
        # run (the multi-campaign "safeguard" - leadgen/campaigns/
        # outreach_selection.py) and explicitly RETAINS every other valid
        # match for a later cycle - it does not export the same physical
        # lead into all 3 sheets in one pass, and it does not silently drop
        # the other 2 valid matches either.
        # 2026-10-23: the 5 shared leads are now split by each campaign's
        # unmet SHARE of its own target (camp-04 started at 24/24 unmet,
        # camp-02 at 22/24) instead of the old campaign_id tie-break that
        # sent all 5 to camp-02 and left camp-04 at zero. Same total, both
        # campaigns genuinely worked, every other match still RETAINED.
        new_02 = after_sourcing["camp-02"].daily_exported - 2
        new_04 = after_sourcing["camp-04"].daily_exported
        assert new_02 + new_04 == 5
        assert new_04 > 0 and new_02 > 0  # neither starved (old behaviour: 5 and 0)

        # camp-01/05/06/07/08 - no leads existed that matched their ICP at
        # all this cycle - a REAL, honest shortfall, not silently dropped
        # from the report and not fabricated to look fulfilled.
        for cid in ("camp-05", "camp-06", "camp-07", "camp-08"):
            assert after_sourcing[cid].daily_exported == 0
            assert after_sourcing[cid].daily_remaining == after_sourcing[cid].target.daily_target
        assert after_sourcing["camp-01"].daily_exported == 3  # only its earlier retained leads - untouched by Automotive

        # Every one of the 5 new companies still has a real, retained
        # camp-03 AND camp-04 match on file (camp-03's own assignment for
        # THESE particular leads is retained too, even though camp-03 hit
        # its OWN target earlier via unrelated leads - a campaign at target
        # is deprioritized, never excluded, per the module docstring).
        retained_campaign_ids = set()
        for i in range(5):
            lead = repository.find_lead_by_source_record(conn, "mock_source", f"auto-{i}")
            assignments = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, lead.lead_id)}
            # exactly ONE of camp-02/camp-04 exported this run, the other retained
            assert {assignments.get("camp-02"), assignments.get("camp-04")} == {"exported", "retained_for_future"}
            retained_campaign_ids.add(assignments.get("camp-03"))
        assert retained_campaign_ids == {"retained_for_future"}

        # --- "next" 07:00-style outreach cycle. 2026-11-16 client rule
        # (leadgen/campaigns/company_claims.py): a company already exported
        # to one campaign is never exported to another, so the retained
        # matches are now RECORDED AS REJECTED (with the reason) - not
        # exported, not silently dropped. ---
        next_outreach_result = run_outreach_cycle(
            conn, campaigns_by_id, _EmptyContentStore(), InMemorySheetWriter(),
            pipeline_config.retry, dry_run=False, pipeline_config=pipeline_config,
        )
        assert next_outreach_result.exported == 0
        for i in range(5):
            lead = repository.find_lead_by_source_record(conn, "mock_source", f"auto-{i}")
            assignments = {a.campaign_id: a for a in repository.list_current_assignments(conn, lead.lead_id)}
            statuses = sorted(a.assignment_status for cid, a in assignments.items() if cid in ("camp-02", "camp-03", "camp-04"))
            assert statuses == ["exported", "rejected", "rejected"]
            assert all("cross_campaign_block" in (a.score_breakdown or {})
                       for a in assignments.values() if a.assignment_status == "rejected")

        final_statuses = compute_all_campaign_target_statuses(conn, ALL_8_CAMPAIGNS, pipeline_config)
        assert final_statuses["camp-04"].daily_exported == new_04  # unchanged - no second-brand export
        assert final_statuses["camp-02"].daily_exported == 2 + new_02
        for cid in ("camp-05", "camp-06", "camp-07", "camp-08"):
            assert final_statuses[cid].daily_exported == 0  # still a real, honest shortfall - never fabricated
    finally:
        conn.close()


def test_no_lead_is_duplicated_merely_to_fill_quotas(tmp_path):
    """One physically discovered company/contact must produce exactly ONE
    canonical lead row, no matter how many campaigns it legitimately
    matches or how deficient they are - multi-campaign eligibility means
    multiple ASSIGNMENTS to the same canonical lead_id, never multiple
    lead rows invented to pad out counts."""
    conn = connect(tmp_path / "sim.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, ALL_8_CAMPAIGNS)
        pipeline_config = _pipeline_config()

        # Matches camp-02, camp-03, camp-04 (all Automotive-eligible).
        raw = RawLead(
            source="mock_source", source_record_id="single-co",
            first_name="Sam", last_name="Rivera", email="sam@singleco.example.com",
            company_name="SingleCo", company_domain="singleco.example.com",
            country="United States", industry="Automotive", job_title="Buyer",
        )
        run_pipeline(
            conn, source_adapters=[_FakeSourceAdapter([raw])], campaigns=ALL_8_CAMPAIGNS,
            pipeline_config=pipeline_config, cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="enrich", enrichment_provider=_Enrichment(),
            verification_provider_name="verify", verification_provider=_Verification(),
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(), dry_run=False,
        )

        canonical_leads = [l for l in repository.list_leads(conn) if l.status != "duplicate"]
        assert len(canonical_leads) == 1  # exactly one physical lead row

        lead_id = canonical_leads[0].lead_id
        assignments = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, lead_id)}
        matched = {cid for cid, status in assignments.items() if status in ("exported", "retained_for_future", "outreach_selected")}
        assert matched == {"camp-02", "camp-03", "camp-04"}  # every LEGITIMATE match, no more, no less
        assert sum(1 for status in assignments.values() if status == "exported") == 1  # exactly one exported this cycle
    finally:
        conn.close()


def test_rerunning_the_same_production_day_does_not_duplicate_exports(tmp_path):
    """Idempotency across a rerun of the SAME cycle (e.g. a scheduled task
    fired twice, or was manually retried) - no lead/campaign pair is ever
    exported/counted twice."""
    conn = connect(tmp_path / "sim.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, ALL_8_CAMPAIGNS)
        pipeline_config = _pipeline_config()
        campaigns_by_id = {c.campaign_id: c for c in ALL_8_CAMPAIGNS}
        _seed_retained_inventory(conn, "camp-01", 3, prefix="r01")

        writer = InMemorySheetWriter()
        first = run_outreach_cycle(
            conn, campaigns_by_id, _EmptyContentStore(), writer,
            pipeline_config.retry, dry_run=False, pipeline_config=pipeline_config,
        )
        second = run_outreach_cycle(
            conn, campaigns_by_id, _EmptyContentStore(), writer,
            pipeline_config.retry, dry_run=False, pipeline_config=pipeline_config,
        )

        assert first.exported == 3
        # The 3 leads are now assignment_status="exported" (terminal), so
        # they no longer appear in list_lead_ids_with_current_assignment_
        # status(["assigned", "retained_for_future"]) at all - the second
        # cycle correctly finds nothing left to even consider, rather than
        # considering them again and re-exporting.
        assert second.leads_considered == 0
        assert second.exported == 0  # nothing left eligible - correctly a no-op, not a re-export
        assert second.no_eligible_match == 0

        rows = repository.list_current_assignments(conn, "r01-0")
        exported_rows = [a for a in rows if a.campaign_id == "camp-01" and a.assignment_status == "exported"]
        assert len(exported_rows) == 1  # one real export row, not duplicated by the second run

        # export_records.export_key has a real UNIQUE constraint - a
        # second attempt at the SAME key can never have inserted a
        # duplicate row.
        cur = conn.execute("SELECT COUNT(*) AS n FROM export_records WHERE export_key = ?", ("camp-01:r01-0",))
        assert cur.fetchone()["n"] == 1
    finally:
        conn.close()


def test_geographic_coverage_state_never_suppresses_a_real_campaign_deficit(tmp_path):
    """compute_daily_deficits() must never be influenced by location_
    coverage/location_industry_units state - a campaign's real deficit is
    reported the same whether its location is 'in_progress', 'completed',
    or does not exist in location_coverage at all. The two state machines
    are structurally independent (compute_daily_deficits() takes no
    location argument at all)."""
    import ast
    import inspect
    import textwrap

    from leadgen.campaigns import target_tracking as target_tracking_module

    # Check the executable BODY only (never the prose docstring, which
    # legitimately explains the relationship to run_bounded_location_
    # sourcing_cycle() by name) for any reference to a location-tracking
    # table/column - the two state machines must stay structurally
    # independent in the actual code, not merely in comments about it.
    source = inspect.getsource(target_tracking_module.compute_daily_deficits)
    tree = ast.parse(textwrap.dedent(source))
    func_node = tree.body[0]
    assert isinstance(func_node, ast.FunctionDef)
    body_without_docstring = ast.get_source_segment(source, func_node.body[-1]) if not isinstance(func_node.body[0], ast.Expr) else "\n".join(
        ast.get_source_segment(source, n) for n in func_node.body[1:]
    )
    assert "location" not in body_without_docstring.lower()
    # And the function's own signature takes no location parameter at all.
    assert "location" not in str(inspect.signature(target_tracking_module.compute_daily_deficits)).lower()

    conn = connect(tmp_path / "sim.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, ALL_8_CAMPAIGNS)
        pipeline_config = _pipeline_config()

        # No location_coverage rows exist at all in this DB - deficits must
        # still be fully computable and non-zero for every campaign.
        deficits = compute_daily_deficits(conn, ALL_8_CAMPAIGNS, pipeline_config)
        assert deficits == {cid: compute_campaign_targets(ALL_8_CAMPAIGNS, pipeline_config)[cid].daily_target for cid in _MAILBOX_COUNTS}
    finally:
        conn.close()


def test_provider_quota_and_cost_gates_remain_enforced_under_deficit_aware_ordering(tmp_path):
    """CLAUDE.md §12B is absolute and takes no exception for demand: a
    verification provider that is not permitted under the zero-cost policy
    must still block every export, even for a campaign with the largest
    possible deficit (empty, target=24) and even though the new deficit-
    aware ordering would otherwise prefer routing every lead straight to
    it. Deficit-awareness only ever changes ORDER/PREFERENCE among already-
    permitted work - it must never grant permission a cost-policy check
    would otherwise withhold."""
    conn = connect(tmp_path / "sim.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, ALL_8_CAMPAIGNS)
        pipeline_config = _pipeline_config()

        # "verify" is NOT enabled -> evaluate_provider() must refuse it,
        # regardless of how deficient every campaign is.
        blocked_cost_policy = CostPolicyConfig(providers={
            "enrich": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "verify": CostPolicyProvider(enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False),
        })

        leads = [
            RawLead(
                source="mock_source", source_record_id=f"blocked-{i}",
                first_name=f"First{i}", last_name=f"Last{i}", email=f"blocked{i}@example.com",
                company_name=f"BlockedCo{i}", company_domain=f"blockedco{i}.example.com",
                country="United States", industry="Automotive", job_title="Buyer",
            )
            for i in range(3)
        ]
        run_pipeline(
            conn, source_adapters=[_FakeSourceAdapter(leads)], campaigns=ALL_8_CAMPAIGNS,
            pipeline_config=pipeline_config, cost_policy=blocked_cost_policy, data_policy=DATA_POLICY,
            enrichment_provider_name="enrich", enrichment_provider=_Enrichment(),
            verification_provider_name="verify", verification_provider=_Verification(),
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(), dry_run=False,
        )

        statuses = compute_all_campaign_target_statuses(conn, ALL_8_CAMPAIGNS, pipeline_config)
        # Every campaign (including the empty, maximally-deficient ones)
        # still shows zero exports - the cost-policy block was honored,
        # not silently bypassed to satisfy demand.
        for cid in _MAILBOX_COUNTS:
            assert statuses[cid].daily_exported == 0

        for i in range(3):
            lead = repository.find_lead_by_source_record(conn, "mock_source", f"blocked-{i}")
            assert lead.email_verification_status == "verification_failed"
            assert lead.email_verification_reason is not None
            assert lead.email_verification_reason.startswith("blocked_by_cost_policy")

        errors = repository.list_processing_errors(conn)
        blocked_errors = [e for e in errors if e.error_type == "blocked_by_cost_policy" and e.stage == "email_verification"]
        assert len(blocked_errors) == 3  # one per lead - recorded, not silently dropped (CLAUDE.md §7)
    finally:
        conn.close()
