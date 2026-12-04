"""Real tests for leadgen/sourcing/location_coverage.py and
leadgen/pipeline.py's run_location_sourcing_cycle() (2026-09-02 geographic
sourcing coverage requirement).

Concepts kept deliberately separate, per the task:
  - COVERAGE (this file) = has sourcing already looked at this location?
  - DEDUPLICATION (leadgen/dedup/*.py, UNCHANGED) = do we already have
    this entity? Coverage never invents its own dedup logic — it reuses
    the existing pipeline/dedup path completely unmodified.
  - QUALIFICATION/OUTREACH SELECTION (router.py / outreach_selection.py,
    UNCHANGED) = which campaigns does a lead match, and which one gets
    outreach this cycle? Neither is affected by where a lead was sourced.

Synthetic config/campaigns only. No real Hunter/API call anywhere in this
file.
"""

from __future__ import annotations

from pathlib import Path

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
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_location_sourcing_cycle, run_outreach_cycle
from leadgen.sourcing.base import LocationSourcingPlan, RawLead, SourcingResult
from leadgen.sourcing.location_coverage import (
    LocationCoverageConfigError,
    location_coverage_to_hunter_discover_filter,
    mark_location_blocked,
    mark_location_completed,
    record_location_coverage_stats,
    select_next_sourcing_location,
)
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult

DATA_POLICY = DataPolicyConfig(
    fields={
        "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
        "industry": ["icp_scoring", "export"],
        "country": ["icp_scoring", "suppression", "export"],
        "job_title": ["icp_scoring", "personalization", "export"],
        "email": ["email_selection", "email_verification", "suppression", "export"],
    },
    optional_fields={},
)


def _location_config(*, starting_state=None, states=None) -> LocationCoverageConfig:
    return LocationCoverageConfig(country="United States", starting_state=starting_state, states=states or [])


def _state(name: str, cities: list[str]) -> StateCoverageConfig:
    return StateCoverageConfig(state=name, cities=cities)


def _campaign(campaign_id="camp-01", *, industries=None, priority=10) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=priority, active=True,
        config_version=1, mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=industries or ["A"], geography_in=["United States"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _select_and_complete(conn, config):
    """Test helper mirroring what run_location_sourcing_cycle() does after
    a successful sourcing pass — select, then mark done, so a sequential
    test can move on to the next location without needing a full fake
    pipeline run each time."""
    location = select_next_sourcing_location(conn, config)
    if location is not None:
        mark_location_completed(conn, location)
    return location


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0)


def _cost_policy() -> CostPolicyConfig:
    return CostPolicyConfig(providers={
        "enrich": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "verify": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })


def _pipeline_config(**overrides) -> PipelineConfig:
    defaults = dict(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=_retry_config(), dry_run_default=False,
    )
    defaults.update(overrides)
    return PipelineConfig(**defaults)


# --- 1. only the active state is eligible ------------------------------


def test_only_the_active_state_is_eligible_for_sourcing(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(
        starting_state="TX",
        states=[_state("TX", ["Austin", "Dallas"]), _state("CA", ["Fresno", "Sacramento"])],
    )
    try:
        first = select_next_sourcing_location(conn, config)
        assert first.state == "TX"
        assert repository.get_active_state(conn, "United States").state == "TX"

        # CA's cities are never selected while TX is still active, even
        # though CA has plenty of pending work of its own.
        second = select_next_sourcing_location(conn, config)
        assert second.state == "TX"  # still resuming TX's already-in_progress city (Austin)
    finally:
        conn.close()


# --- 2. cities processed sequentially -----------------------------------


def test_cities_are_processed_sequentially(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin", "Dallas", "Houston"])])
    try:
        order = []
        for _ in range(3):
            location = _select_and_complete(conn, config)
            order.append(location.city_or_area)
        assert order == ["Austin", "Dallas", "Houston"]
    finally:
        conn.close()


# --- 3. completed areas skipped on rerun --------------------------------


def test_completed_areas_are_skipped_on_rerun(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin", "Dallas"])])
    try:
        _select_and_complete(conn, config)  # Austin done
        second = select_next_sourcing_location(conn, config)
        assert second.city_or_area == "Dallas"

        # Calling select AGAIN without completing Dallas resumes Dallas,
        # never re-selects the already-completed Austin.
        third = select_next_sourcing_location(conn, config)
        assert third.city_or_area == "Dallas"
    finally:
        conn.close()


# --- 4. in-progress areas persisted correctly ---------------------------


def test_in_progress_areas_are_persisted_correctly(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    try:
        selected = select_next_sourcing_location(conn, config)
        assert selected.coverage_status == "in_progress"
        assert selected.first_processed_at is not None

        cities = repository.list_location_coverage_for_state(conn, "United States", "TX")
        assert len(cities) == 1
        assert cities[0].coverage_status == "in_progress"
        assert cities[0].city_or_area == "Austin"
    finally:
        conn.close()


# --- 5. completing a state activates the next configured one -----------


def test_completing_a_state_allows_the_next_configured_state(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(
        starting_state="TX",
        states=[_state("TX", ["Austin"]), _state("CA", ["Fresno"])],
    )
    try:
        _select_and_complete(conn, config)  # TX's only city done -> TX should complete
        next_location = select_next_sourcing_location(conn, config)

        assert next_location.state == "CA"
        assert next_location.city_or_area == "Fresno"
        assert repository.get_state_coverage(conn, "United States", "TX").coverage_status == "completed"
        assert repository.get_active_state(conn, "United States").state == "CA"
    finally:
        conn.close()


def test_completing_the_last_configured_state_leaves_nothing_active(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    try:
        _select_and_complete(conn, config)  # only state, only city -> everything done

        assert select_next_sourcing_location(conn, config) is None
        assert repository.get_active_state(conn, "United States") is None
        assert repository.get_state_coverage(conn, "United States", "TX").coverage_status == "completed"
    finally:
        conn.close()


# --- 6. no state selected when nothing configured -----------------------


def test_no_starting_state_configured_raises_clearly(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state=None, states=[_state("TX", ["Austin"])])
    try:
        import pytest
        with pytest.raises(LocationCoverageConfigError, match="starting_state"):
            select_next_sourcing_location(conn, config)
    finally:
        conn.close()


def test_no_states_configured_at_all_raises_clearly(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[])
    try:
        import pytest
        with pytest.raises(LocationCoverageConfigError, match="states configured"):
            select_next_sourcing_location(conn, config)
    finally:
        conn.close()


def test_starting_state_not_in_states_list_raises_clearly(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="NY", states=[_state("TX", ["Austin"])])
    try:
        import pytest
        with pytest.raises(LocationCoverageConfigError, match="does not match"):
            select_next_sourcing_location(conn, config)
    finally:
        conn.close()


def test_bad_config_never_partially_writes_state(tmp_path):
    """The validation check runs BEFORE any database write."""
    conn = _db(tmp_path)
    config = _location_config(starting_state=None, states=[_state("TX", ["Austin"])])
    try:
        import pytest
        with pytest.raises(LocationCoverageConfigError):
            select_next_sourcing_location(conn, config)
        assert repository.list_all_location_coverage(conn) == []
    finally:
        conn.close()


# --- Hunter Discover filter construction (pure, offline, evidence-based) --


def test_location_coverage_to_hunter_discover_filter_matches_confirmed_shape(tmp_path):
    """Confirmed via Hunter's own public API documentation (not invented):
    headquarters_location.include accepts country + state + city."""
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    try:
        location = select_next_sourcing_location(conn, config)
        filter_dict = location_coverage_to_hunter_discover_filter(location)
        assert filter_dict == {
            "headquarters_location": {"include": [{"country": "US", "state": "TX", "city": "Austin"}]}
        }
    finally:
        conn.close()


def test_location_coverage_to_hunter_discover_filter_rejects_state_level_row(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    try:
        select_next_sourcing_location(conn, config)
        state_row = repository.get_state_coverage(conn, "United States", "TX")
        import pytest
        with pytest.raises(ValueError):
            location_coverage_to_hunter_discover_filter(state_row)
    finally:
        conn.close()


# --- run_location_sourcing_cycle(): the full composed orchestrator -------


def _synthetic_leads(*, email="buyer@examplea.com", industry="A") -> list[RawLead]:
    # company_domain deliberately left unset - enrichment fills it in
    # (see _CountingEnrichment) so tests can genuinely observe whether a
    # SECOND pass for the same company re-enriches it or not.
    return [RawLead(
        source="mock_source", source_record_id="rec-1", email=email,
        country="United States", industry=industry, first_name="Ada", last_name="Lovelace",
        job_title="Buyer",
    )]


class _FakeSourceAdapter:
    def __init__(self, leads):
        self.leads = leads
        self.fetch_calls = 0

    def fetch(self):
        self.fetch_calls += 1
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.leads)


def _plan(*adapters, skipped=()) -> LocationSourcingPlan:
    """The factory contract run_location_sourcing_cycle() expects: which
    searches will run, and which canonical industry scopes deliberately
    will not (2026-09-03). These coverage tests care about the location
    machinery, not the industry machinery, so they declare a single generic
    scope; tests/test_location_industry_sourcing.py covers the real
    industry-scoped planning."""
    return LocationSourcingPlan(
        adapters=list(adapters), sourced_scopes=["A"], skipped_scopes=list(skipped),
    )


class _CountingEnrichment:
    def __init__(self):
        self.calls = 0

    def fetch(self, lead, fields):
        self.calls += 1
        return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={"company_domain": "examplea.com"})


class _CountingVerification:
    def __init__(self):
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        return VerificationCallResult(provider_status="available", raw_status="OK")


def test_run_location_sourcing_cycle_sources_the_selected_location_and_marks_it_complete(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    campaigns = [_campaign()]
    adapter = _FakeSourceAdapter(_synthetic_leads())
    enrichment, verification = _CountingEnrichment(), _CountingVerification()
    try:
        result = run_location_sourcing_cycle(
            conn, config, lambda location: _plan(adapter),
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=enrichment,
            verification_provider_name="verify", verification_provider=verification,
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        assert result.status == "sourced"
        assert result.location.city_or_area == "Austin"
        assert result.run.counts["discovered"] == 1
        assert adapter.fetch_calls == 1

        stored = repository.list_location_coverage_for_state(conn, "United States", "TX")[0]
        assert stored.coverage_status == "completed"
        assert stored.businesses_discovered == 1
        assert stored.canonical_leads_created == 1
        assert stored.duplicates == 0
        assert stored.exportable == 1  # one campaign assignment resulted
        assert stored.last_run_id == result.run.run_id
    finally:
        conn.close()


def test_run_location_sourcing_cycle_returns_none_when_nothing_eligible(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    campaigns = [_campaign()]
    try:
        _select_and_complete(conn, config)  # exhausts the only configured location

        def _factory(location):
            raise AssertionError("source_adapter_factory must not be called when nothing is selected")

        result = run_location_sourcing_cycle(
            conn, config, _factory,
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=_CountingEnrichment(),
            verification_provider_name="verify", verification_provider=_CountingVerification(),
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        assert result.status == "no_location_selected"
        assert result.location is None
        assert result.run is None
    finally:
        conn.close()


# --- 7/8/12. existing canonical leads reused; no duplicate lead records --


def test_same_company_across_two_location_cycles_reuses_the_canonical_lead(tmp_path):
    """A company sourced once should not be re-enriched/re-verified, and
    must not produce a second canonical lead record, merely because a
    later city/area sourcing pass happens to surface it again — the
    EXISTING pre-enrichment dedup (CLAUDE.md §12) does this, unmodified;
    coverage tracking adds nothing new here."""
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin", "Dallas"])])
    campaigns = [_campaign()]
    same_company_leads = _synthetic_leads()  # identical email/domain both times
    enrichment, verification = _CountingEnrichment(), _CountingVerification()
    try:
        run_location_sourcing_cycle(
            conn, config, lambda location: _plan(_FakeSourceAdapter(same_company_leads)),
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=enrichment,
            verification_provider_name="verify", verification_provider=verification,
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )  # Austin: fresh company

        second = run_location_sourcing_cycle(
            conn, config, lambda location: _plan(_FakeSourceAdapter(same_company_leads)),
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=enrichment,
            verification_provider_name="verify", verification_provider=verification,
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )  # Dallas: SAME company again

        assert second.location.city_or_area == "Dallas"
        canonical_leads = [l for l in repository.list_leads(conn) if l.status != "duplicate"]
        assert len(canonical_leads) == 1  # no duplicate canonical lead record
        assert enrichment.calls == 1  # not re-enriched for Dallas's pass
        assert verification.calls == 1  # not re-verified for Dallas's pass

        dallas_stats = repository.list_location_coverage_for_state(conn, "United States", "TX")[1]
        assert dallas_stats.city_or_area == "Dallas"
        assert dallas_stats.duplicates == 1  # correctly recorded as a duplicate at THIS location
        assert dallas_stats.canonical_leads_created == 0  # no NEW canonical lead resulted here
    finally:
        conn.close()


def test_rerunning_the_same_geographic_coverage_produces_no_duplicate_lead_records(tmp_path):
    """A location manually reset to 'queued' (a plausible real ops action)
    and reprocessed with the SAME underlying source data must not create
    a second canonical lead — stats accumulate onto the same location row
    rather than resetting."""
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    campaigns = [_campaign()]
    leads = _synthetic_leads()
    enrichment, verification = _CountingEnrichment(), _CountingVerification()
    try:
        run_location_sourcing_cycle(
            conn, config, lambda location: _plan(_FakeSourceAdapter(leads)),
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=enrichment,
            verification_provider_name="verify", verification_provider=verification,
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )
        austin = repository.list_location_coverage_for_state(conn, "United States", "TX")[0]
        assert austin.coverage_status == "completed"

        # Manually reset (the kind of explicit action a human/ops script
        # would take) and rerun the SAME location with the SAME data.
        austin.coverage_status = "queued"
        repository.update_location_coverage(conn, austin)

        run_location_sourcing_cycle(
            conn, config, lambda location: _plan(_FakeSourceAdapter(leads)),
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=enrichment,
            verification_provider_name="verify", verification_provider=verification,
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        canonical_leads = [l for l in repository.list_leads(conn) if l.status != "duplicate"]
        assert len(canonical_leads) == 1
        assert enrichment.calls == 1
        assert verification.calls == 1

        austin_again = repository.list_location_coverage_for_state(conn, "United States", "TX")[0]
        assert austin_again.coverage_status == "completed"
        assert austin_again.businesses_discovered == 2  # accumulated across both passes
        assert austin_again.duplicates == 1  # the rerun correctly recorded as a duplicate
        assert austin_again.canonical_leads_created == 1  # still only ONE real new lead, ever
    finally:
        conn.close()


# --- 9. multiple campaigns can still match a lead from one location ------


def test_multiple_campaigns_can_still_match_a_lead_discovered_in_one_location(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    broad_1 = _campaign("broad-1", industries=["A", "B", "C", "D"])
    broad_2 = _campaign("broad-2", industries=["A", "B", "C", "D", "E", "F"])
    specialist = _campaign("specialist", industries=["A"])
    campaigns = [broad_1, broad_2, specialist]
    try:
        result = run_location_sourcing_cycle(
            conn, config, lambda location: _plan(_FakeSourceAdapter(_synthetic_leads())),
            campaigns=campaigns, pipeline_config=_pipeline_config(
                expected_campaign_count=3, expected_total_mailboxes=3,
                expected_mailbox_distribution=[MailboxDistributionEntry(domains=3, mailboxes_per_domain=1)],
            ),
            cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="enrich", enrichment_provider=_CountingEnrichment(),
            verification_provider_name="verify", verification_provider=_CountingVerification(),
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        lead = next(l for l in repository.list_leads(conn) if l.status != "duplicate")
        # QUALIFICATION: all three campaigns validly match, regardless of
        # which location the lead came from.
        assigned = repository.list_current_assignments(conn, lead.lead_id, status="assigned")
        assigned_and_beyond = {a.campaign_id for a in repository.list_current_assignments(conn, lead.lead_id)}
        assert assigned_and_beyond == {"broad-1", "broad-2", "specialist"}
        # OUTREACH SELECTION safeguard still applies: only ONE was
        # actually selected/exported this cycle (the specialist).
        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, lead.lead_id)}
        assert current["specialist"] == "exported"
        assert current["broad-1"] == "retained_for_future"
        assert current["broad-2"] == "retained_for_future"

        stored = repository.list_location_coverage_for_state(conn, "United States", "TX")[0]
        # exportable = sum of per-campaign "assigned" (qualification) counts,
        # not "exported" - one lead matching 3 campaigns contributes 3, even
        # though only 1 was actually selected/exported this cycle (CLAUDE.md
        # §18: a lead with multiple approved assignments contributes to
        # each campaign's count).
        assert stored.exportable == 3
    finally:
        conn.close()


# --- 10. outreach-reuse cycles remain completely separate -----------------


def test_sourcing_cycle_never_touches_outreach_selection_and_vice_versa(tmp_path):
    """Structural + functional proof: neither module imports/calls the
    other's core function, and a lead's retained campaign match is never
    disturbed by (or a trigger for) a sourcing cycle."""
    import inspect

    import leadgen.pipeline as pipeline_module

    sourcing_source = inspect.getsource(pipeline_module.run_location_sourcing_cycle)
    assert "select_outreach_campaign" not in sourcing_source
    assert "run_outreach_cycle" not in sourcing_source

    outreach_source = inspect.getsource(pipeline_module.run_outreach_cycle)
    outreach_for_lead_source = inspect.getsource(pipeline_module.run_outreach_cycle_for_lead)
    for source in (outreach_source, outreach_for_lead_source):
        assert "select_next_sourcing_location" not in source
        assert "location_coverage" not in source.lower()

    # Functional: a lead with a retained match, run through a normal
    # outreach cycle, behaves exactly as leadgen/campaigns/outreach_
    # selection.py's own test suite already proves — this location-
    # coverage feature changes nothing about that.
    conn = _db(tmp_path)
    try:
        campaigns = [_campaign("camp-a", industries=["A"]), _campaign("camp-b", industries=["A", "B"])]
        repository.sync_campaigns(conn, campaigns)
        from leadgen.storage.models import CampaignAssignment, Lead

        lead = Lead(
            lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email="a@example.com", verified_email="a@example.com", email_verification_status="verified",
        )
        repository.insert_lead(conn, lead)
        for c in campaigns:
            repository.insert_campaign_assignment(
                conn, CampaignAssignment(lead_id="l1", campaign_id=c.campaign_id, assignment_status="assigned",
                                          score_breakdown={"score": 100}, created_at=now_iso())
            )

        cycle = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _EmptyContentStore(), InMemorySheetWriter(), _retry_config())
        assert cycle.selected == 1
        assert cycle.exported == 1
        # no location_coverage row was ever created by this
        assert repository.list_all_location_coverage(conn) == []
    finally:
        conn.close()


# --- 11. coverage tracking never bypasses suppression/verification/export -


def test_suppressed_lead_discovered_via_location_sourcing_is_not_exported(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    campaigns = [_campaign()]
    from leadgen.suppression import suppression_list

    suppression_list.add_email(conn, "buyer@examplea.com", reason="test: existing customer")
    try:
        result = run_location_sourcing_cycle(
            conn, config, lambda location: _plan(_FakeSourceAdapter(_synthetic_leads())),
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=_CountingEnrichment(),
            verification_provider_name="verify", verification_provider=_CountingVerification(),
            verification_status_mapping={"OK": "verified"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        lead = next(l for l in repository.list_leads(conn))
        assert lead.suppressed is True
        assert repository.list_campaign_assignments(conn, lead.lead_id) == []  # never reached routing at all

        stored = repository.list_location_coverage_for_state(conn, "United States", "TX")[0]
        assert stored.coverage_status == "completed"  # coverage still correctly recorded as processed
        assert stored.suppressed == 1
        assert stored.exportable == 0  # nothing exportable resulted - the gate held
    finally:
        conn.close()


def test_unverified_lead_discovered_via_location_sourcing_is_not_exported(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    campaigns = [_campaign()]

    class _RejectingVerification:
        def verify(self, email):
            return VerificationCallResult(provider_status="available", raw_status="BAD")

    try:
        run_location_sourcing_cycle(
            conn, config, lambda location: _plan(_FakeSourceAdapter(_synthetic_leads())),
            campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="enrich", enrichment_provider=_CountingEnrichment(),
            verification_provider_name="verify", verification_provider=_RejectingVerification(),
            verification_status_mapping={"BAD": "invalid"}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status == "invalid"
        assert repository.list_campaign_assignments(conn, lead.lead_id) == []  # never reached routing

        stored = repository.list_location_coverage_for_state(conn, "United States", "TX")[0]
        assert stored.exportable == 0
    finally:
        conn.close()


def test_mark_location_blocked_is_never_called_automatically(tmp_path):
    """'blocked' is an explicit, deliberate signal only - proven by
    confirming run_location_sourcing_cycle() never references it."""
    import inspect

    import leadgen.pipeline as pipeline_module

    source = inspect.getsource(pipeline_module.run_location_sourcing_cycle)
    assert "mark_location_blocked" not in source


def test_mark_location_blocked_records_reason_and_stops_selection(tmp_path):
    conn = _db(tmp_path)
    config = _location_config(starting_state="TX", states=[_state("TX", ["Austin", "Dallas"])])
    try:
        austin = select_next_sourcing_location(conn, config)
        mark_location_blocked(conn, austin, reason="test: permanently invalid address")

        next_location = select_next_sourcing_location(conn, config)
        assert next_location.city_or_area == "Dallas"  # blocked Austin is never reselected

        austin_reloaded = repository.list_location_coverage_for_state(conn, "United States", "TX")[0]
        assert austin_reloaded.coverage_status == "blocked"
        assert austin_reloaded.notes == "test: permanently invalid address"
    finally:
        conn.close()


# =============================================================================
# 2026-09-02 follow-up: confirmed initial rollout — United States ->
# California -> Los Angeles. All against the REAL shipped
# config/location_coverage.yaml unless noted otherwise.
# =============================================================================

from leadgen.campaigns.loader import load_location_coverage_config as _load_location_coverage_config  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONFIG_DIR = _REPO_ROOT / "config"


def _real_location_config():
    return _load_location_coverage_config(_CONFIG_DIR / "location_coverage.yaml")


# --- 1/2. California selected as starting state; Los Angeles first city ---


def test_california_is_selected_as_the_configured_starting_state(tmp_path):
    conn = _db(tmp_path)
    try:
        select_next_sourcing_location(conn, _real_location_config())
        assert repository.get_active_state(conn, "United States").state == "CA"
    finally:
        conn.close()


def test_los_angeles_is_selected_as_the_first_configured_location(tmp_path):
    conn = _db(tmp_path)
    try:
        location = select_next_sourcing_location(conn, _real_location_config())
        assert location.state == "CA"
        assert location.city_or_area == "Los Angeles"
        assert location.country == "United States"
    finally:
        conn.close()


# --- 3. state/city values loaded from config, not hard-coded in Python ----


def test_state_and_city_values_come_from_config_not_hardcoded(tmp_path):
    """Swap in a config with DIFFERENT values than California/Los Angeles
    and confirm selection follows the config exactly — if California/Los
    Angeles were hard-coded anywhere in the selection logic, this would
    still (wrongly) return them."""
    conn = _db(tmp_path)
    different_config = _location_config(
        starting_state="WA", states=[_state("WA", ["Spokane", "Tacoma"])]
    )
    try:
        location = select_next_sourcing_location(conn, different_config)
        assert location.state == "WA"
        assert location.city_or_area == "Spokane"
        assert location.state != "CA"
        assert location.city_or_area != "Los Angeles"
    finally:
        conn.close()


def test_changing_the_config_file_alone_changes_the_selected_location(tmp_path):
    """Same selection function, two different config FILES on disk — the
    only thing that differs is what's in config, never Python code."""
    conn = connect(tmp_path / "t1.db")
    init_db(conn)
    try:
        real_result = select_next_sourcing_location(conn, _real_location_config())
        assert (real_result.state, real_result.city_or_area) == ("CA", "Los Angeles")
    finally:
        conn.close()

    conn2 = connect(tmp_path / "t2.db")
    init_db(conn2)
    alt_file = tmp_path / "alt_location_coverage.yaml"
    alt_file.write_text(
        'country: "United States"\nstarting_state: "OR"\nstates:\n  - state: "OR"\n    cities: ["Portland"]\n',
        encoding="utf-8",
    )
    try:
        alt_config = _load_location_coverage_config(alt_file)
        alt_result = select_next_sourcing_location(conn2, alt_config)
        assert (alt_result.state, alt_result.city_or_area) == ("OR", "Portland")
    finally:
        conn2.close()


# --- 5. completed Los Angeles coverage skipped on rerun --------------------


def test_completed_los_angeles_coverage_is_skipped_on_rerun(tmp_path):
    """2026-09-08 'USA-wide campaign-demand-driven sourcing' task: the real
    config now queues San Diego/San Francisco after Los Angeles (plus NY/IL
    as further states) — completing Los Angeles correctly advances to San
    Diego next, still within California, rather than exhausting the whole
    country the way it used to when LA was the only configured city."""
    conn = _db(tmp_path)
    config = _real_location_config()
    try:
        first = select_next_sourcing_location(conn, config)
        assert first.city_or_area == "Los Angeles"
        mark_location_completed(conn, first)

        # Re-running selection against the SAME (real) config again must
        # not re-select the now-completed Los Angeles - it advances to the
        # next configured California city instead.
        second = select_next_sourcing_location(conn, config)
        assert second is not None
        assert second.city_or_area == "San Diego"
        assert second.state == "CA"
        assert repository.get_state_coverage(conn, "United States", "CA").coverage_status == "in_progress"

        la_row = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert la_row.city_or_area == "Los Angeles"
        assert la_row.coverage_status == "completed"  # Los Angeles's own completion is preserved, not reset
    finally:
        conn.close()


# --- 6. the next configured city is selected automatically -----------------


def test_next_configured_city_is_selected_automatically_once_added(tmp_path):
    """The real shipped config currently queues only Los Angeles for
    California - this proves that once a SECOND city is added to that
    same state's config (the client's own documented way to extend the
    queue, per config/location_coverage.yaml's comments), it is picked up
    automatically after Los Angeles completes, with no code change."""
    conn = _db(tmp_path)
    config = _location_config(
        starting_state="CA", states=[_state("CA", ["Los Angeles", "San Diego"])]
    )
    try:
        first = select_next_sourcing_location(conn, config)
        assert first.city_or_area == "Los Angeles"
        mark_location_completed(conn, first)

        second = select_next_sourcing_location(conn, config)
        assert second.city_or_area == "San Diego"
        assert second.state == "CA"  # still the same state - not yet completed
    finally:
        conn.close()


# --- 8. existing outreach-reuse cycles remain unaffected -------------------


def test_outreach_reuse_cycle_is_unaffected_by_the_california_rollout(tmp_path):
    """A retained-match outreach cycle for an unrelated lead behaves
    identically whether or not California/Los Angeles sourcing has ever
    run - the two concepts share no state."""
    conn = _db(tmp_path)
    try:
        # California sourcing has "happened" in this DB...
        select_next_sourcing_location(conn, _real_location_config())

        # ...but an unrelated lead's outreach reuse is completely
        # unaffected by that.
        campaigns = [_campaign("camp-a", industries=["A"]), _campaign("camp-b", industries=["A", "B"])]
        repository.sync_campaigns(conn, campaigns)
        from leadgen.storage.models import CampaignAssignment, Lead

        lead = Lead(
            lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email="a@example.com", verified_email="a@example.com", email_verification_status="verified",
        )
        repository.insert_lead(conn, lead)
        for c in campaigns:
            repository.insert_campaign_assignment(
                conn, CampaignAssignment(lead_id="l1", campaign_id=c.campaign_id, assignment_status="assigned",
                                          score_breakdown={"score": 100}, created_at=now_iso())
            )

        cycle = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _EmptyContentStore(), InMemorySheetWriter(), _retry_config())
        assert cycle.selected == 1
        assert cycle.exported == 1
    finally:
        conn.close()


# --- 9. an unset tracking sheet ID never blocks production lead-sheet checks
# (2026-09-08: the REAL config/location_coverage.yaml now has a real,
# client-confirmed tracking_google_sheet_id — see
# tests/test_tracking_sheet_real_config.py for that. These two tests prove
# the GENERAL mechanism still behaves correctly if it were ever unset again
# — e.g. a fresh deployment, or a client reset — using a synthetic unset
# config rather than the real one, which is no longer unset.)


def test_unset_tracking_sheet_id_does_not_block_campaign_startup_validation():
    """run_startup_validation() (CLAUDE.md §20, gates the real
    scripts/run_pipeline.py AND scripts/run_location_sourcing_cycle.py)
    validates the 8 campaigns' own config - it has no parameter for, and
    no awareness of, location_coverage.yaml's tracking_google_sheet_id at
    all. An unset tracking sheet ID can never surface as a campaign
    validation failure."""
    from leadgen.campaigns.loader import load_campaigns, load_pipeline_config
    from leadgen.campaigns.validate import run_startup_validation

    location_config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    assert location_config.tracking_google_sheet_id == ""  # synthetic, deliberately unset

    _, campaigns = load_campaigns(_CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(_CONFIG_DIR / "pipeline.yaml")
    # Raises ConfigValidationError if anything is wrong with the 8
    # campaigns - it must not raise merely because the UNRELATED tracking
    # sheet ID happens to be empty. required_env_vars intentionally
    # omitted here - real credential presence is a separate concern
    # (scripts/run_pipeline.py's own required_env_vars check), not what
    # this test is proving.
    run_startup_validation(campaigns, pipeline_config)


def test_unset_tracking_sheet_id_only_blocks_the_tracking_export_itself(tmp_path):
    """The ONLY thing an unset tracking_google_sheet_id blocks is the
    tracking-sheet snapshot export - never sourcing, never the 8 campaign
    sheets, never outreach reuse."""
    from leadgen.export.google_sheets import SheetWriteError
    from leadgen.export.location_tracking_sheet import export_location_coverage_snapshot

    conn = _db(tmp_path)
    location_config = _location_config(starting_state="TX", states=[_state("TX", ["Austin"])])
    try:
        # Sourcing selection works fine regardless.
        location = select_next_sourcing_location(conn, location_config)
        assert location is not None

        import pytest
        with pytest.raises(SheetWriteError, match="not configured"):
            export_location_coverage_snapshot(
                conn, InMemorySheetWriter(), _retry_config(),
                sheet_id=location_config.tracking_google_sheet_id,  # "" - unset
            )
    finally:
        conn.close()
