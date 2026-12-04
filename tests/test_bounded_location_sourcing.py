"""Real tests for leadgen.pipeline.run_bounded_location_sourcing_cycle()
(2026-09-21 "bounded/resumable geographic sourcing" requirement): a single
scheduled execution processes only a bounded, configurable number of
canonical-industry units, persists progress after each one, never marks a
location completed until every unit is done, and safely resumes after
interruption without re-processing already-completed units.

No real Hunter/Apify/OSM/Overture/LA-open-data call anywhere in this file —
every "industry unit" is a hand-rolled fake SourceAdapter; this file is
purely about the ORCHESTRATION/checkpointing layer, not any real provider.
"""

from __future__ import annotations

import pytest

from leadgen.campaigns.schema import (
    Campaign,
    CostPolicyConfig,
    CostPolicyProvider,
    DataPolicyConfig,
    ICPRules,
    LocationCoverageConfig,
    MailboxDistributionEntry,
    PipelineConfig,
    RetryConfig,
    StateCoverageConfig,
    TemplateIds,
)
from leadgen.common.provider_status import ProviderStatus
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_bounded_location_sourcing_cycle
from leadgen.sourcing.base import LocationSourcingPlan, RawLead, SourcingResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _campaign(industries: list[str]) -> Campaign:
    return Campaign(
        campaign_id="camp-01", campaign_name="camp-01", domain="camp-01.example.com",
        google_sheet_id="SHEET_1", sheet_tab="Leads", priority=10, active=True,
        config_version=1, mailboxes=["a@camp-01.example.com"],
        icp_rules=ICPRules(industry_in=industries, geography_in=["United States"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _pipeline_config() -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
        dry_run_default=False,
    )


def _cost_policy() -> CostPolicyConfig:
    return CostPolicyConfig(providers={})


DATA_POLICY = DataPolicyConfig(fields={}, optional_fields={})


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _UnreachableProvider:
    def fetch(self, lead, fields):
        raise AssertionError("enrichment must not be reached - every fake adapter here yields zero leads")

    def verify(self, email):
        raise AssertionError("verification must not be reached - every fake adapter here yields zero leads")


class _FakeUnitAdapter:
    """One canonical-industry "unit" of sourcing work. raise_if_called lets
    a test prove an already-completed unit is never re-attempted."""

    def __init__(self, *, raise_if_called: bool = False):
        self.calls = 0
        self.raise_if_called = raise_if_called

    def fetch(self) -> SourcingResult:
        self.calls += 1
        if self.raise_if_called:
            raise AssertionError("this unit's adapter must not have been called again - it was already completed")
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=[])


def _location_config() -> LocationCoverageConfig:
    return LocationCoverageConfig(
        country="United States", starting_state="CA",
        states=[StateCoverageConfig(state="CA", cities=["Los Angeles"])],
    )


def _three_unit_factory(adapters: dict[str, _FakeUnitAdapter]):
    def factory(location):
        return LocationSourcingPlan(
            adapters=[adapters["A"], adapters["B"], adapters["C"]],
            sourced_scopes=["Industry A", "Industry B", "Industry C"],
            skipped_scopes=[],
        )
    return factory


def _run(conn, factory, *, max_units_per_run: int, dry_run: bool = False, campaigns=None, pipeline_config=None):
    return run_bounded_location_sourcing_cycle(
        conn, _location_config(), factory,
        campaigns=campaigns or [_campaign(["Industry A", "Industry B", "Industry C"])],
        pipeline_config=pipeline_config or _pipeline_config(), cost_policy=_cost_policy(), data_policy=DATA_POLICY,
        enrichment_provider_name="not_configured", enrichment_provider=_UnreachableProvider(),
        verification_provider_name="not_configured", verification_provider=_UnreachableProvider(),
        verification_status_mapping={}, content_store=_EmptyContentStore(),
        sheet_writer=InMemorySheetWriter(),
        max_units_per_run=max_units_per_run, dry_run=dry_run,
    )


def test_max_units_per_run_must_be_positive(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        with pytest.raises(ValueError):
            _run(conn, _three_unit_factory(adapters), max_units_per_run=0)
    finally:
        conn.close()


def test_bounded_batch_processes_only_the_configured_number_of_units(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        result = _run(conn, _three_unit_factory(adapters), max_units_per_run=1)

        assert result.status == "sourced"
        assert result.units_processed_this_run == ["Industry A"]
        assert adapters["A"].calls == 1
        assert adapters["B"].calls == 0
        assert adapters["C"].calls == 0
        assert result.units_pending_remaining == 2

        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "in_progress"  # NOT completed - 2 units still pending
    finally:
        conn.close()


def test_partial_location_progress_is_persisted_per_unit(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        _run(conn, _three_unit_factory(adapters), max_units_per_run=1)

        location_id = repository.list_location_coverage_for_state(conn, "United States", "CA")[0].id
        units = repository.list_location_industry_units(conn, location_id)
        statuses = {u.canonical_industry: u.status for u in units}
        assert statuses == {"Industry A": "completed", "Industry B": "pending", "Industry C": "pending"}
    finally:
        conn.close()


def test_pending_units_are_ordered_by_campaign_deficit_not_alphabetically(tmp_path):
    """2026-09-22 'campaign fulfillment must be deficit-driven' fix: three
    pending industries sort alphabetically A, B, C by default
    (leadgen/sourcing/company_discovery.py's IndustrySourcingPlan), but
    here Industry C is the ONLY industry that serves a campaign with a
    real remaining deficit (camp-c, target 10, 0 exported yet) while the
    campaign that owns Industry A already met its own target today
    (camp-a, target 5, already exported 5) and Industry B serves no active
    campaign at all. A single-unit budget must reach the genuinely
    deficient industry (C) first, not the alphabetically-first one (A)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        def _named_campaign(campaign_id: str, sheet_id: str, industries: list[str]) -> Campaign:
            return Campaign(
                campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
                google_sheet_id=sheet_id, sheet_tab="Leads", priority=10, active=True,
                config_version=1, mailboxes=[f"a@{campaign_id}.example.com"],
                icp_rules=ICPRules(industry_in=industries, geography_in=["United States"]),
                minimum_score=60, exclusions=[], template_ids=TemplateIds(),
            )

        campaign_a = _named_campaign("camp-a", "SHEET_A", ["Industry A"])
        campaign_c = _named_campaign("camp-c", "SHEET_C", ["Industry C"])
        campaigns = [campaign_a, campaign_c]
        two_campaign_pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=2, expected_total_mailboxes=2,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
            dry_run_default=False,
        )

        repository.sync_campaigns(conn, campaigns)
        # camp-a already fully met today (target = mailbox_count * default
        # target_leads_per_mailbox_per_day) via already-exported
        # assignments - zero remaining deficit. camp-c starts with none.
        from leadgen.campaigns.targets import compute_campaign_target
        from leadgen.common.ids import now_iso
        from leadgen.storage.models import CampaignAssignment, Lead

        target_a = compute_campaign_target(campaign_a, two_campaign_pipeline_config)
        for i in range(target_a.daily_target):
            lead_id = f"met-{i}"
            repository.insert_lead(conn, Lead(lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso()))
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=lead_id, campaign_id="camp-a", assignment_status="exported", created_at=now_iso(),
            ))

        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        result = _run(
            conn, _three_unit_factory(adapters), max_units_per_run=1,
            campaigns=campaigns, pipeline_config=two_campaign_pipeline_config,
        )

        assert result.units_processed_this_run == ["Industry C"]  # deficit-driven, not alphabetical
        assert adapters["C"].calls == 1
        assert adapters["A"].calls == 0
        assert adapters["B"].calls == 0
    finally:
        conn.close()


def test_resume_after_interruption_continues_from_where_it_left_off(tmp_path):
    """Simulates a crash: run 1 processes unit A only (max_units_per_run=1).
    A brand-new call (as a fresh process/run would make) must resume with
    B, never re-attempting A."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(raise_if_called=False), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        _run(conn, _three_unit_factory(adapters), max_units_per_run=1)
        assert adapters["A"].calls == 1

        # "Resume" - a fresh adapter for A that would fail the test if
        # called again, proving the resumed run skips it.
        adapters["A"] = _FakeUnitAdapter(raise_if_called=True)
        result = _run(conn, _three_unit_factory(adapters), max_units_per_run=1)

        assert result.units_processed_this_run == ["Industry B"]
        assert adapters["A"].calls == 0
        assert adapters["B"].calls == 1
    finally:
        conn.close()


def test_completed_unit_is_never_reprocessed_even_with_a_larger_batch_bound(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        _run(conn, _three_unit_factory(adapters), max_units_per_run=1)  # completes A only

        adapters["A"] = _FakeUnitAdapter(raise_if_called=True)
        result = _run(conn, _three_unit_factory(adapters), max_units_per_run=10)  # bound larger than remaining work

        assert set(result.units_processed_this_run) == {"Industry B", "Industry C"}
        assert adapters["A"].calls == 0
    finally:
        conn.close()


def test_location_marked_completed_only_once_every_unit_is_processed(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        r1 = _run(conn, _three_unit_factory(adapters), max_units_per_run=2)
        assert r1.status == "sourced"
        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "in_progress"

        r2 = _run(conn, _three_unit_factory(adapters), max_units_per_run=2)
        assert r2.status == "completed"
        assert r2.units_pending_remaining == 0
        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "completed"
    finally:
        conn.close()


def test_rerunning_after_full_completion_reprocesses_nothing(tmp_path):
    """Idempotency: calling again once every unit is already completed must
    not re-call any adapter. Once ALL units for the only configured city
    are done, the city (and, cascading, the only configured state) becomes
    fully 'completed' too - select_next_sourcing_location() then correctly
    reports no_location_selected (existing, unchanged state-machine
    behavior - the same outcome any other exhausted-configuration cycle
    already reports), never re-selecting that location to re-check its
    (already all-completed) units."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        r1 = _run(conn, _three_unit_factory(adapters), max_units_per_run=3)  # completes everything in one batch
        assert r1.status == "completed"

        adapters_v2 = {k: _FakeUnitAdapter(raise_if_called=True) for k in ("A", "B", "C")}
        result = _run(conn, _three_unit_factory(adapters_v2), max_units_per_run=3)

        assert result.status == "no_location_selected"
        assert all(a.calls == 0 for a in adapters_v2.values())
    finally:
        conn.close()


def test_rerunning_a_not_yet_fully_completed_location_reprocesses_nothing_already_done(tmp_path):
    """Same idempotency guarantee, but for a location that is NOT yet fully
    completed (so it stays selectable) - a second call with pending units
    remaining must still never re-call an already-completed unit's
    adapter, only the genuinely remaining one(s)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        _run(conn, _three_unit_factory(adapters), max_units_per_run=2)  # completes A and B, C left pending

        adapters_v2 = {
            "A": _FakeUnitAdapter(raise_if_called=True),
            "B": _FakeUnitAdapter(raise_if_called=True),
            "C": _FakeUnitAdapter(),
        }
        result = _run(conn, _three_unit_factory(adapters_v2), max_units_per_run=2)

        assert result.status == "completed"
        assert result.units_processed_this_run == ["Industry C"]
        assert adapters_v2["A"].calls == 0
        assert adapters_v2["B"].calls == 0
        assert adapters_v2["C"].calls == 1
    finally:
        conn.close()


def test_dry_run_is_bounded_and_never_processes_all_industries(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        result = _run(conn, _three_unit_factory(adapters), max_units_per_run=1, dry_run=True)

        assert result.units_processed_this_run == ["Industry A"]
        assert adapters["B"].calls == 0
        assert adapters["C"].calls == 0
    finally:
        conn.close()


def test_dry_run_never_persists_unit_or_location_completion(tmp_path):
    """A dry run performs the real bounded sourcing work (existing
    convention: dry_run only skips the Sheets write) but must never
    advance the persisted checkpoint - so validating via --dry-run can
    never accidentally lock a location out of being completed for real
    later."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        _run(conn, _three_unit_factory(adapters), max_units_per_run=3, dry_run=True)

        location_id = repository.list_location_coverage_for_state(conn, "United States", "CA")[0].id
        units = repository.list_location_industry_units(conn, location_id)
        assert all(u.status == "pending" for u in units)  # nothing marked completed
        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "in_progress"

        # A SUBSEQUENT live run must still be able to process all 3 for real.
        adapters_v2 = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        result = _run(conn, _three_unit_factory(adapters_v2), max_units_per_run=3, dry_run=False)
        assert result.status == "completed"
        assert set(result.units_processed_this_run) == {"Industry A", "Industry B", "Industry C"}
    finally:
        conn.close()


# --- provider/network exception during a unit (2026-09-21 real-production-
# failure fix) -------------------------------------------------------------
#
# The real first bounded LA production run crashed with an uncaught
# provider exception INSIDE run_pipeline() (a Hunter Domain Search call
# raised requests.exceptions.ConnectionError past its own classification).
# That specific case is now caught and classified at the fallback-chain
# boundary (leadgen/sourcing/contact_discovery.py etc.) and no longer
# propagates at all - but if some OTHER, genuinely unexpected exception
# ever does escape all the way up through run_pipeline() (which now
# finalizes ITS OWN run as "interrupted" before re-raising - see
# tests/test_pipeline_e2e.py), run_bounded_location_sourcing_cycle() must
# still do exactly what it already does for any other propagating
# exception: leave the affected unit "pending" (never falsely "completed"),
# leave the location "in_progress", and respect the configured batch bound
# (never silently continue on to a DIFFERENT unit in the same batch as if
# nothing happened).


class _CrashingUnitAdapter:
    """Simulates a unit whose failure survives all the way up through
    run_pipeline() (e.g. a genuinely unexpected bug, not a classifiable
    provider status) - distinct from _FakeUnitAdapter's raise_if_called
    (which raises AssertionError purely as a test tripwire)."""

    def __init__(self):
        self.calls = 0

    def fetch(self) -> SourcingResult:
        self.calls += 1
        raise RuntimeError("simulated unit-level crash surviving past all fallback handling")


def test_provider_exception_leaves_the_unit_pending_not_falsely_completed(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _CrashingUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        with pytest.raises(RuntimeError):
            _run(conn, _three_unit_factory(adapters), max_units_per_run=1)

        location_id = repository.list_location_coverage_for_state(conn, "United States", "CA")[0].id
        units = repository.list_location_industry_units(conn, location_id)
        statuses = {u.canonical_industry: u.status for u in units}
        assert statuses["Industry A"] == "pending"  # never falsely marked complete

        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "in_progress"
    finally:
        conn.close()


def test_bounded_limit_still_respected_when_a_unit_crashes(tmp_path):
    """max_units_per_run=1 means only ONE unit is even attempted - a crash
    in that one unit must not cause the batch to silently move on to
    another unit instead (which would violate the configured bound)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        crashing = _CrashingUnitAdapter()
        b = _FakeUnitAdapter()
        c = _FakeUnitAdapter()
        adapters = {"A": crashing, "B": b, "C": c}
        with pytest.raises(RuntimeError):
            _run(conn, _three_unit_factory(adapters), max_units_per_run=1)

        assert crashing.calls == 1
        assert b.calls == 0  # never attempted - the batch was bounded to 1
        assert c.calls == 0
    finally:
        conn.close()


def test_successful_retry_after_a_crash_marks_the_unit_complete(tmp_path):
    """The real resumability guarantee: after a crash, a LATER invocation
    with a working adapter for the SAME unit must succeed and mark it
    complete - proving the failure was recoverable, not permanent."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapters = {"A": _CrashingUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        with pytest.raises(RuntimeError):
            _run(conn, _three_unit_factory(adapters), max_units_per_run=1)

        # Retry: a working adapter for "Industry A" this time.
        adapters_v2 = {"A": _FakeUnitAdapter(), "B": _FakeUnitAdapter(), "C": _FakeUnitAdapter()}
        result = _run(conn, _three_unit_factory(adapters_v2), max_units_per_run=1)

        assert result.status == "sourced"
        assert result.units_processed_this_run == ["Industry A"]
        location_id = repository.list_location_coverage_for_state(conn, "United States", "CA")[0].id
        units = repository.list_location_industry_units(conn, location_id)
        statuses = {u.canonical_industry: u.status for u in units}
        assert statuses["Industry A"] == "completed"
        assert statuses["Industry B"] == "pending"
        assert statuses["Industry C"] == "pending"
    finally:
        conn.close()
