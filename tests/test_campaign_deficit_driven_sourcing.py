"""Real tests for leadgen.pipeline.run_campaign_deficit_driven_sourcing_cycle()
(2026-09-08 "USA-wide campaign-demand-driven sourcing" task) — the second,
separate sourcing entry point alongside run_bounded_location_sourcing_cycle():
walks the FULL configured location sequence for one or more campaigns'
own industries, independent of the single global "active location"
pointer, so a campaign's real deficit is never permanently trapped by one
empty/exhausted city.

No real Hunter/Apify/Overture/OSM/HTTP call anywhere in this file — every
"industry unit" is a hand-rolled fake SourceAdapter/CompanyDiscoveryProvider.
"""

from __future__ import annotations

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
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_campaign_deficit_driven_sourcing_cycle
from leadgen.sourcing.base import LocationSourcingPlan, SourcingResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult

DATA_POLICY = DataPolicyConfig(
    fields={
        "company_name": ["personalization", "export"],
        "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
        "industry": ["icp_scoring", "export"],
        "country": ["icp_scoring", "suppression", "export"],
        "first_name": ["personalization", "export"],
        "last_name": ["personalization", "export"],
        "job_title": ["icp_scoring", "personalization", "export"],
        "email": ["email_selection", "email_verification", "suppression", "export"],
    },
    optional_fields={},
)


def _location_config(*, starting_state="CA", states=None) -> LocationCoverageConfig:
    return LocationCoverageConfig(
        country="United States", starting_state=starting_state,
        states=states or [
            StateCoverageConfig(state="CA", cities=["Los Angeles", "San Diego"]),
            StateCoverageConfig(state="NY", cities=["New York City"]),
        ],
    )


def _campaign(campaign_id, *, industries, minimum_score=60) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(
            industry_in=industries, geography_in=["United States"],
            title_keywords_primary=["Purchasing Manager", "Owner", "Founder"],
        ),
        minimum_score=minimum_score, exclusions=[], template_ids=TemplateIds(),
    )


def _pipeline_config(n_campaigns=1) -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=n_campaigns, expected_total_mailboxes=n_campaigns,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=n_campaigns, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0), dry_run_default=False,
        # 1 mailbox * 1 lead/mailbox/day = daily_target 1 - so exactly ONE
        # real exported lead satisfies a campaign's deficit in these
        # tests, keeping fixtures small (one fake company per location)
        # without accidentally exercising an "insufficient volume" edge
        # case unrelated to what each test actually checks.
        target_leads_per_mailbox_per_day=1, working_days_per_week=5,
    )


def _cost_policy() -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    return CostPolicyConfig(providers=dict([free("fake_company_discovery"), free("fake_contact"), free("fake_email"), free("verification_fallback_chain")]))


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _UnexpectedEnrichment:
    def fetch(self, lead, fields):
        raise AssertionError("enrichment not expected in these tests")


class _AlwaysVerified:
    def __init__(self):
        self.calls = []

    def verify(self, email):
        self.calls.append(email)
        return VerificationCallResult(provider_status="available", raw_status="OK")


_VERIFICATION_STATUS_MAPPING = {"OK": "verified"}


class _NoCompanies:
    """An industry unit that genuinely finds nothing at this location -
    the real, honest 'no qualifying businesses found' case."""

    def discover(self):
        from leadgen.sourcing.company_discovery import CompanyDiscoveryResult

        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[])


class _RealCompanyWithContact:
    """One company with a domain and a name+title+email contact already
    resolved - the simplest possible real, qualifying, exportable unit."""

    def __init__(self, *, domain, name, industry):
        self.domain = domain
        self.name = name
        self.industry = industry

    def discover(self):
        from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult

        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
            CompanyCandidate(domain=self.domain, name=self.name, source="fake_company_discovery",
                              country="United States", industry=self.industry),
        ])


class _RaisesIfCalled:
    def discover(self, *a, **kw):
        raise AssertionError("must not have been called")

    def find_email(self, **kw):
        raise AssertionError("must not have been called")


def _contact_provider(email):
    from leadgen.sourcing.contact_discovery import ContactCandidate, ContactDiscoveryResult

    class _Found:
        def discover(self, company_name, company_domain):
            return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[
                ContactCandidate(company_domain=company_domain, company_name=company_name,
                                  first_name="Jamie", last_name="Lee", job_title="Purchasing Manager",
                                  source="fake_contact", email=email),
            ])
    return _Found()


def _adapter(conn, *, company_provider, contact_provider=None, email_finder=None, cost_policy=None):
    from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
    from leadgen.sourcing.contact_discovery import TitleTierLists

    return HunterSourceAdapter(
        conn,
        HunterSourceAdapterConfig(
            company_discovery_provider_name="fake_company_discovery",
            company_discovery_provider=company_provider,
            contact_discovery_providers=[("fake_contact", contact_provider or _RaisesIfCalled())],
            email_finder_provider_name="fake_email",
            email_finder_provider=email_finder or _RaisesIfCalled(),
            tiers=TitleTierLists(primary=["Purchasing Manager", "Owner", "Founder"], secondary=[], executive=[]),
            cost_policy=cost_policy or _cost_policy(),
        ),
    )


def _run(conn, factory, *, campaigns, target_campaign_ids=None, pipeline_config=None, max_units_total=10, max_locations=5, dry_run=False):
    return run_campaign_deficit_driven_sourcing_cycle(
        conn, _location_config(), factory,
        campaigns=campaigns, target_campaign_ids=target_campaign_ids,
        pipeline_config=pipeline_config or _pipeline_config(len(campaigns)), cost_policy=_cost_policy(),
        data_policy=DATA_POLICY,
        enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
        verification_provider_name="verification_fallback_chain", verification_provider=_AlwaysVerified(),
        verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
        content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        max_units_total=max_units_total, max_locations=max_locations, dry_run=dry_run,
    )


# =============================================================================
# A campaign is not permanently blocked by an empty city; advances to the
# next configured US location
# =============================================================================


def test_empty_first_city_does_not_block_a_campaign_advances_to_next_location(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapter = _adapter(conn, company_provider=_NoCompanies())
            elif location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="realcandleco.com", name="Real Candle Co", industry="Candles",
                ), contact_provider=_contact_provider("jamie@realcandleco.com"))
            else:
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign])

        assert result.status == "satisfied"
        assert result.locations_visited == ["CA/Los Angeles", "CA/San Diego"]
        outcomes = {u.location_label: u.outcome for u in result.units}
        assert outcomes["CA/Los Angeles"] == "no_qualifying_businesses_found"
        assert outcomes["CA/San Diego"] == "exported"
    finally:
        conn.close()


def test_a_campaign_deficit_triggers_additional_geographic_sourcing(tmp_path):
    """The cycle only visits San Diego at ALL because camp-x still has a
    real, unmet deficit after Los Angeles found nothing - proving demand,
    not blind city-by-city grinding, drives the advance."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        calls = {"San Diego": 0}

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapter = _adapter(conn, company_provider=_NoCompanies())
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])
            if location.city_or_area == "San Diego":
                calls["San Diego"] += 1
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-candles.com", name="SD Candles", industry="Candles",
                ), contact_provider=_contact_provider("jamie@sd-candles.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign])

        assert calls["San Diego"] == 1  # genuinely reached, not skipped
        assert result.status == "satisfied"
    finally:
        conn.close()


def test_satisfied_campaign_never_triggers_sourcing_at_all(tmp_path):
    """Zero-cost: a campaign with NO deficit today gets a 'no_deficit'
    result and the factory is never even called once."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        # Fully satisfy today's target (mailbox_count=1 -> target=6) via
        # already-exported assignments, so compute_daily_deficits() sees 0.
        from leadgen.campaigns.targets import compute_campaign_target
        from leadgen.storage.models import CampaignAssignment, Lead

        target = compute_campaign_target(campaign, _pipeline_config(1))
        for i in range(target.daily_target):
            lead_id = f"met-{i}"
            repository.insert_lead(conn, Lead(lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso()))
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=lead_id, campaign_id="camp-x", assignment_status="exported", created_at=now_iso(),
            ))

        def factory(location):
            raise AssertionError("factory must never be called when there is no real deficit")

        result = _run(conn, factory, campaigns=[campaign])

        assert result.status == "no_deficit"
        assert result.units == []
    finally:
        conn.close()


# =============================================================================
# Location history remains intact; idempotent re-runs
# =============================================================================


def test_los_angeles_history_is_preserved_not_reset_by_expanding_to_new_cities(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="la-candles.com", name="LA Candles", industry="Candles",
                ), contact_provider=_contact_provider("jamie@la-candles.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign])
        assert result.status == "satisfied"
        assert result.locations_visited == ["CA/Los Angeles"]  # never even reached San Diego - satisfied immediately

        la_row = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert la_row.city_or_area == "Los Angeles"
        assert la_row.businesses_discovered >= 1  # real stats recorded, not reset
        assert la_row.coverage_status != "completed"  # this cycle NEVER marks a whole location completed
    finally:
        conn.close()


def test_repeated_calls_are_idempotent_no_duplicate_export_no_duplicate_call(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        provider = _RealCompanyWithContact(domain="repeat-candles.com", name="Repeat Candles", industry="Candles")
        calls = {"n": 0}

        real_discover = provider.discover

        def counting_discover():
            calls["n"] += 1
            return real_discover()

        provider.discover = counting_discover

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapter = _adapter(conn, company_provider=provider, contact_provider=_contact_provider("jamie@repeat-candles.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        first = _run(conn, factory, campaigns=[campaign])
        assert first.status == "satisfied"
        assert calls["n"] == 1

        # A second call: the campaign is now satisfied (target met today),
        # so the factory must never be reached again at all.
        def raising_factory(location):
            raise AssertionError("must not source again once satisfied")

        second = _run(conn, raising_factory, campaigns=[campaign])
        assert second.status == "no_deficit"

        sheet_writer_rows_query = conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_assignments WHERE campaign_id='camp-x' AND assignment_status='exported'"
        ).fetchone()
        assert sheet_writer_rows_query["n"] == 1  # never duplicated
    finally:
        conn.close()


# =============================================================================
# Multiple campaigns source from different locations independently
# =============================================================================


def test_multiple_campaigns_source_from_different_locations_independently(tmp_path):
    """camp-candles is satisfiable only in San Diego; camp-soap is
    satisfiable only in New York City - each finds its own real path,
    neither blocks the other, and a company found in one city is never
    misattributed to the other campaign's unrelated industry."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        camp_candles = _campaign("camp-candles", industries=["Candles"])
        camp_soap = _campaign("camp-soap", industries=["Soap"])
        campaigns = [camp_candles, camp_soap]
        repository.sync_campaigns(conn, campaigns)

        def factory(location):
            adapters, scopes = [], []
            if location.city_or_area == "San Diego":
                adapters.append(_adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-candle.com", name="SD Candle Co", industry="Candles",
                ), contact_provider=_contact_provider("jamie@sd-candle.com")))
                scopes.append("Candles")
            if location.city_or_area == "New York City":
                adapters.append(_adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="ny-soap.com", name="NY Soap Co", industry="Soap",
                ), contact_provider=_contact_provider("robin@ny-soap.com")))
                scopes.append("Soap")
            return LocationSourcingPlan(adapters=adapters, sourced_scopes=scopes, skipped_scopes=[])

        result = _run(conn, factory, campaigns=campaigns, max_locations=10, max_units_total=10)

        # Both campaigns' real deficits are gone.
        assert result.status == "satisfied"
        candle_lead = repository.find_lead_by_source_record(conn, "fake_company_discovery", None) or None
        # Verify by real assignment content instead of source_record_id (not set here).
        rows = conn.execute("SELECT campaign_id, lead_id FROM campaign_assignments WHERE assignment_status='exported'").fetchall()
        exported_campaigns = {r["campaign_id"] for r in rows}
        assert exported_campaigns == {"camp-candles", "camp-soap"}
    finally:
        conn.close()


# =============================================================================
# Provider outage does not terminate the campaign's sourcing attempt;
# distinguishes real outcome categories
# =============================================================================


def test_provider_outage_at_one_location_does_not_stop_the_whole_cycle(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        class _Unavailable:
            def discover(self):
                from leadgen.sourcing.company_discovery import CompanyDiscoveryResult

                return CompanyDiscoveryResult(status=ProviderStatus.UNAVAILABLE, companies=[])

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapter = _adapter(conn, company_provider=_Unavailable())
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])
            if location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-after-outage.com", name="SD After Outage", industry="Candles",
                ), contact_provider=_contact_provider("j@sd-after-outage.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign])

        assert result.status == "satisfied"  # the outage never aborted the whole cycle
        outcomes = {u.location_label: u.outcome for u in result.units}
        assert outcomes["CA/Los Angeles"] == "provider_unavailable"
        assert outcomes["CA/San Diego"] == "exported"
    finally:
        conn.close()


def test_domain_unavailable_is_classified_distinctly_from_no_businesses_found(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        class _NoDomainCompany:
            def discover(self):
                from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult

                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
                    CompanyCandidate(domain=None, name="No Domain Candle Co", source="fake_company_discovery",
                                      country="United States", industry="Candles"),
                ])

        def factory(location):
            if location.city_or_area != "Los Angeles":
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            adapter = _adapter(conn, company_provider=_NoDomainCompany())  # no domain_resolution_provider configured
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], max_locations=1)

        assert result.status == "bounded_stop" or result.status == "coverage_exhausted"
        assert result.units[0].outcome == "domain_unavailable"
        assert result.units[0].discovered == 0  # never even became a RawLead
    finally:
        conn.close()


def test_geographic_coverage_exhausted_is_reported_honestly_not_as_success(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        def factory(location):
            adapter = _adapter(conn, company_provider=_NoCompanies())
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], max_locations=10, max_units_total=10)

        assert result.status == "coverage_exhausted"
        assert result.final_deficits["camp-x"] > 0  # a real, honest, unmet shortfall
        assert len(result.locations_visited) == 3  # every configured location was genuinely tried
    finally:
        conn.close()


def test_bounded_stop_when_max_locations_reached_before_satisfied(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        def factory(location):
            adapter = _adapter(conn, company_provider=_NoCompanies())
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], max_locations=1, max_units_total=10)

        assert result.status == "bounded_stop"
        assert len(result.locations_visited) == 1
    finally:
        conn.close()


# =============================================================================
# Contact discovery continues through every permitted free fallback; no
# guessed domains/emails; verification and suppression remain hard gates;
# zero-cost enforcement
# =============================================================================


def test_contact_discovery_falls_through_to_a_second_configured_provider(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.sourcing.contact_discovery import ContactDiscoveryResult
        from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
        from leadgen.sourcing.contact_discovery import TitleTierLists

        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        class _FirstFindsNothing:
            def discover(self, company_name, company_domain):
                return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[])

        def factory(location):
            if location.city_or_area != "Los Angeles":
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            adapter = HunterSourceAdapter(
                conn,
                HunterSourceAdapterConfig(
                    company_discovery_provider_name="fake_company_discovery",
                    company_discovery_provider=_RealCompanyWithContact(
                        domain="fallback-candles.com", name="Fallback Candles", industry="Candles",
                    ),
                    contact_discovery_providers=[
                        ("fake_contact_primary", _FirstFindsNothing()),
                        ("fake_contact_secondary", _contact_provider("found@fallback-candles.com")),
                    ],
                    email_finder_provider_name="fake_email", email_finder_provider=_RaisesIfCalled(),
                    tiers=TitleTierLists(primary=["Purchasing Manager", "Owner", "Founder"], secondary=[], executive=[]),
                    cost_policy=CostPolicyConfig(providers={
                        name: CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
                        for name in ["fake_company_discovery", "fake_contact_primary", "fake_contact_secondary", "fake_email", "verification_fallback_chain"]
                    }),
                ),
            )
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], max_locations=1)

        assert result.status == "satisfied"
        assert result.units[0].outcome == "exported"
    finally:
        conn.close()


def test_no_domain_ever_guessed_even_across_multiple_locations(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        class _NoDomainCompany:
            def discover(self):
                from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult

                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
                    CompanyCandidate(domain=None, name="Guessable Candle Co", source="fake_company_discovery",
                                      country="United States", industry="Candles"),
                ])

        def factory(location):
            adapter = _adapter(conn, company_provider=_NoDomainCompany())
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], max_locations=3, max_units_total=3)

        assert result.status == "coverage_exhausted"
        for lead in repository.list_leads(conn):
            assert lead.company_domain is None or "guessable" not in (lead.company_domain or "").lower()
        assert all(u.outcome == "domain_unavailable" for u in result.units)
        assert all(u.exported == 0 for u in result.units)
    finally:
        conn.close()


def test_verification_hard_gate_still_blocks_export_across_locations(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        class _NeverVerified:
            def verify(self, email):
                return VerificationCallResult(provider_status="available", raw_status="RISKY")

        def factory(location):
            if location.city_or_area != "Los Angeles":
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain="unverifiable-candles.com", name="Unverifiable Candles", industry="Candles",
            ), contact_provider=_contact_provider("risky@unverifiable-candles.com"))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = run_campaign_deficit_driven_sourcing_cycle(
            conn, _location_config(), factory,
            campaigns=[campaign], target_campaign_ids=None, pipeline_config=_pipeline_config(1),
            cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=_NeverVerified(),
            verification_status_mapping={"RISKY": "risky"},
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
            max_units_total=1, max_locations=1,
        )

        assert result.units[0].outcome == "verification_failure"
        assert result.units[0].exported == 0
        rows = conn.execute("SELECT COUNT(*) AS n FROM campaign_assignments WHERE assignment_status='exported'").fetchone()
        assert rows["n"] == 0
    finally:
        conn.close()


def test_suppressed_lead_still_blocked_regardless_of_which_location_found_it(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        repository.insert_suppression_entry(conn, type="email", value="blocked@suppressed-candles.com", reason="unsubscribe")

        def factory(location):
            if location.city_or_area != "Los Angeles":
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain="suppressed-candles.com", name="Suppressed Candles", industry="Candles",
            ), contact_provider=_contact_provider("blocked@suppressed-candles.com"))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], max_locations=1, max_units_total=1)

        assert result.units[0].exported == 0
        rows = conn.execute("SELECT COUNT(*) AS n FROM campaign_assignments WHERE assignment_status='exported'").fetchone()
        assert rows["n"] == 0
    finally:
        conn.close()


def test_zero_cost_policy_blocks_a_disabled_source_at_every_location(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        blocked_cost_policy = CostPolicyConfig(providers={
            "fake_company_discovery": CostPolicyProvider(enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False),
        })

        def factory(location):
            adapter = _adapter(conn, company_provider=_RaisesIfCalled(), cost_policy=blocked_cost_policy)
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = run_campaign_deficit_driven_sourcing_cycle(
            conn, _location_config(), factory,
            campaigns=[campaign], target_campaign_ids=None, pipeline_config=_pipeline_config(1),
            cost_policy=blocked_cost_policy, data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=_AlwaysVerified(),
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
            max_units_total=3, max_locations=3,
        )

        assert result.status == "coverage_exhausted"
        assert all(u.outcome == "provider_blocked_by_cost_policy" for u in result.units)
    finally:
        conn.close()


def test_max_units_total_and_max_locations_must_be_positive(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        import pytest

        with pytest.raises(ValueError):
            _run(conn, lambda l: LocationSourcingPlan(), campaigns=[campaign], max_units_total=0)
        with pytest.raises(ValueError):
            _run(conn, lambda l: LocationSourcingPlan(), campaigns=[campaign], max_locations=0)
    finally:
        conn.close()


def test_never_marks_a_whole_location_completed(tmp_path):
    """This function only ever processes a SUBSET (the target campaigns'
    own industries) - marking a whole location 'completed' remains
    exclusively run_bounded_location_sourcing_cycle()'s job."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        def factory(location):
            if location.city_or_area != "Los Angeles":
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain="never-completes-la.com", name="Never Completes LA", industry="Candles",
            ), contact_provider=_contact_provider("j@never-completes-la.com"))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        _run(conn, factory, campaigns=[campaign], max_locations=1)

        la_row = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert la_row.coverage_status == "in_progress" or la_row.coverage_status == "queued"
        assert la_row.coverage_status != "completed"
    finally:
        conn.close()


def test_target_campaign_ids_restricts_scope_to_only_those_campaigns(tmp_path):
    """Passing an explicit target_campaign_ids never sources for an
    unrelated campaign's industry, even if it also has a deficit."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        camp_a = _campaign("camp-a", industries=["Candles"])
        camp_b = _campaign("camp-b", industries=["Soap"])
        campaigns = [camp_a, camp_b]
        repository.sync_campaigns(conn, campaigns)

        def factory(location):
            # Only ever offers "Candles" - if camp-b's "Soap" were
            # accidentally targeted too, this factory's sourced_scopes
            # would need to include it, but ensure_location_industry_units
            # would then create a pending "Soap" unit that never gets
            # sourced (fine either way) - the REAL proof is the aggregate
            # union computed inside the function only used camp-a's
            # industries because of the explicit list below.
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain="only-candles.com", name="Only Candles Co", industry="Candles",
            ), contact_provider=_contact_provider("j@only-candles.com"))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=campaigns, target_campaign_ids=["camp-a"], max_locations=1)

        assert result.target_campaign_ids == ["camp-a"]
        assert result.status == "satisfied"
        # camp-b was never targeted, so its own deficit is untouched/unreported here.
        assert "camp-b" not in result.final_deficits
    finally:
        conn.close()


# =============================================================================
# 2026-09-08 "continuous campaign-coverage/replenishment" task (item 4/11):
# the inventory/reserve buffer - sourcing keeps going past today's exact
# export target when the campaign's own configurable reserve isn't full yet.
# =============================================================================


def _pipeline_config_with_reserve(n_campaigns, multiplier) -> PipelineConfig:
    from dataclasses import replace

    return replace(_pipeline_config(n_campaigns), inventory_reserve_multiplier=multiplier)


def _already_exported(conn, lead_id: str, campaign_id: str) -> None:
    """Records one already-exported (lead, campaign) pair - the real shape
    of 'today's own exact target already met', used to isolate the RESERVE
    deficit (as opposed to today's plain daily_remaining) in the tests
    below."""
    from leadgen.storage.models import CampaignAssignment, Lead

    repository.insert_lead(conn, Lead(lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso()))
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id=lead_id, campaign_id=campaign_id, assignment_status="exported", created_at=now_iso(),
    ))


def test_reserve_deficit_keeps_sourcing_after_todays_exact_target_is_met(tmp_path):
    """CLAUDE.md item 4/11: 'today's usable inventory < target + reserve ->
    source additional leads' - even once today's own daily_target (1, per
    _pipeline_config()) is already fully exported, a thin reserve still
    drives real, additional sourcing at the next configured location."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        pipeline_config = _pipeline_config_with_reserve(1, 2.0)  # daily_target=1 -> reserve_target=2

        # Already met today's exact target via one already-exported lead -
        # compute_daily_deficits() would report 0 here.
        _already_exported(conn, "already-exported", "camp-x")

        calls = {"n": 0}

        def factory(location):
            calls["n"] += 1
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain=f"candles-{calls['n']}.com", name=f"Candles Co {calls['n']}", industry="Candles",
            ), contact_provider=_contact_provider(f"j@candles-{calls['n']}.com"))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], pipeline_config=pipeline_config, max_locations=5)

        # Today's export target alone would have reported "no_deficit" and
        # never called the factory at all (see test_satisfied_campaign_
        # never_triggers_sourcing_at_all above) - the reserve is what makes
        # this genuinely different.
        assert calls["n"] >= 1
        assert result.status == "satisfied"
        assert result.starting_deficits["camp-x"] > 0  # reserve_deficit, not daily_remaining (which was already 0)
    finally:
        conn.close()


def test_reserve_deficit_alone_selects_a_campaign_with_default_target_campaign_ids(tmp_path):
    """target_campaign_ids=None must resolve to every ACTIVE campaign with
    a real sourcing_deficit (reserve-aware) - not just plain daily_remaining
    - CLAUDE.md item 11: 'a campaign below its reserve must remain an
    active replenishment priority'."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        pipeline_config = _pipeline_config_with_reserve(1, 1.0)  # daily_target=1 -> reserve_target=1

        _already_exported(conn, "already-exported", "camp-x")

        def factory(location):
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain="reserve-candles.com", name="Reserve Candles", industry="Candles",
            ), contact_provider=_contact_provider("j@reserve-candles.com"))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        # target_campaign_ids intentionally omitted (defaults to None)
        result = run_campaign_deficit_driven_sourcing_cycle(
            conn, _location_config(), factory,
            campaigns=[campaign], target_campaign_ids=None,
            pipeline_config=pipeline_config, cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=_AlwaysVerified(),
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
            max_units_total=5, max_locations=5, dry_run=False,
        )

        assert result.target_campaign_ids == ["camp-x"]  # auto-selected purely from its reserve deficit
        assert result.status == "satisfied"
    finally:
        conn.close()


# =============================================================================
# 2026-09-10 "fair campaign sourcing allocation" fix - real production
# incident 2026-09-09: camp-01-04's pending backlog at Los Angeles consumed
# the ENTIRE max_units_total budget before camp-05-08 (whose own LA-side
# industries were already complete) ever got a chance to advance to their
# own next configured city, even though all 8 campaigns had a real deficit.
# =============================================================================


def test_a_campaigns_big_backlog_does_not_starve_a_different_campaign(tmp_path):
    """The exact real-world shape: camp-a has 3 pending industries at the
    FIRST location (Los Angeles); camp-b has ONE industry with zero
    pending work at that same first location but real work at the SECOND
    location (San Diego). With a bound (max_units_total=3) that camp-a's
    own backlog alone could fully consume, camp-b must still get a real
    sourcing attempt this cycle (the default floor is 1)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        camp_a = _campaign("camp-a", industries=["IndA1", "IndA2", "IndA3"])
        camp_b = _campaign("camp-b", industries=["IndB"])
        campaigns = [camp_a, camp_b]
        repository.sync_campaigns(conn, campaigns)
        pipeline_config = _pipeline_config(len(campaigns))  # target=1 each

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapters, scopes = [], []
                for i, ind in enumerate(["IndA1", "IndA2", "IndA3"]):
                    adapters.append(_adapter(conn, company_provider=_RealCompanyWithContact(
                        domain=f"la-a{i}.com", name=f"LA A Co {i}", industry=ind,
                    ), contact_provider=_contact_provider(f"j{i}@la-a{i}.com")))
                    scopes.append(ind)
                return LocationSourcingPlan(adapters=adapters, sourced_scopes=scopes, skipped_scopes=[])
            if location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-b.com", name="SD B Co", industry="IndB",
                ), contact_provider=_contact_provider("robin@sd-b.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["IndB"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(
            conn, factory, campaigns=campaigns, pipeline_config=pipeline_config,
            max_units_total=3, max_locations=5,
        )

        # camp-b's real industry was reached and exported despite camp-a
        # having enough backlog at the FIRST location to consume the
        # entire budget on its own.
        rows = conn.execute(
            "SELECT campaign_id FROM campaign_assignments WHERE assignment_status='exported'"
        ).fetchall()
        exported_campaigns = {r["campaign_id"] for r in rows}
        assert "camp-b" in exported_campaigns, (
            f"camp-b was starved by camp-a's backlog - only exported to {exported_campaigns}"
        )
        assert "San Diego" in [loc.split("/")[-1] for loc in result.locations_visited]
    finally:
        conn.close()


def test_starvation_prevention_holds_across_multiple_crowding_campaigns(tmp_path):
    """Three campaigns (camp-a1/a2/a3) each have their own pending
    industry at Los Angeles; camp-b has real work only at San Diego. With
    a budget exactly covering every deficient campaign's floor (4 units,
    floor=1, 4 campaigns), all 4 - including camp-b - get served, even
    though LA alone could satisfy the first 3 without ever leaving it."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        crowd = [_campaign(f"camp-a{i}", industries=[f"IndA{i}"]) for i in range(1, 4)]
        camp_b = _campaign("camp-b", industries=["IndB"])
        campaigns = crowd + [camp_b]
        repository.sync_campaigns(conn, campaigns)
        pipeline_config = _pipeline_config(len(campaigns))

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapters, scopes = [], []
                for i in range(1, 4):
                    adapters.append(_adapter(conn, company_provider=_RealCompanyWithContact(
                        domain=f"la-a{i}.com", name=f"LA A Co {i}", industry=f"IndA{i}",
                    ), contact_provider=_contact_provider(f"j{i}@la-a{i}.com")))
                    scopes.append(f"IndA{i}")
                return LocationSourcingPlan(adapters=adapters, sourced_scopes=scopes, skipped_scopes=[])
            if location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-b.com", name="SD B Co", industry="IndB",
                ), contact_provider=_contact_provider("robin@sd-b.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["IndB"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(
            conn, factory, campaigns=campaigns, pipeline_config=pipeline_config,
            max_units_total=4, max_locations=5,
        )

        rows = conn.execute(
            "SELECT campaign_id FROM campaign_assignments WHERE assignment_status='exported'"
        ).fetchall()
        exported_campaigns = {r["campaign_id"] for r in rows}
        assert exported_campaigns == {"camp-a1", "camp-a2", "camp-a3", "camp-b"}
    finally:
        conn.close()


def test_starvation_is_not_indefinite_across_consecutive_daily_cycles(tmp_path):
    """The honest, achievable guarantee this fix actually makes: within
    ONE bounded cycle, a budget too small to cover every simultaneously-
    tied campaign's floor may still leave one short (max_units_total=3
    for 4 equally-deficient campaigns here) - but that campaign is never
    PERMANENTLY ignored. Calling the SAME cycle again (the next scheduled
    day, fresh deficits) - with no code change, no manual intervention -
    must reach the campaign that missed out the first time, because the
    crowding campaigns that already got served no longer compete for
    priority once their own deficit reaches zero."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        crowd = [_campaign(f"camp-a{i}", industries=[f"IndA{i}"]) for i in range(1, 4)]
        camp_b = _campaign("camp-b", industries=["IndB"])
        campaigns = crowd + [camp_b]
        repository.sync_campaigns(conn, campaigns)
        pipeline_config = _pipeline_config(len(campaigns))

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapters, scopes = [], []
                for i in range(1, 4):
                    adapters.append(_adapter(conn, company_provider=_RealCompanyWithContact(
                        domain=f"la-a{i}.com", name=f"LA A Co {i}", industry=f"IndA{i}",
                    ), contact_provider=_contact_provider(f"j{i}@la-a{i}.com")))
                    scopes.append(f"IndA{i}")
                return LocationSourcingPlan(adapters=adapters, sourced_scopes=scopes, skipped_scopes=[])
            if location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-b.com", name="SD B Co", industry="IndB",
                ), contact_provider=_contact_provider("robin@sd-b.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["IndB"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        # Cycle 1: budget (3) is one short of what all 4 tied campaigns
        # would need (4) - a real, honest, bounded shortfall.
        _run(conn, factory, campaigns=campaigns, pipeline_config=pipeline_config, max_units_total=3, max_locations=5)
        exported_after_cycle_1 = {
            r["campaign_id"] for r in conn.execute(
                "SELECT campaign_id FROM campaign_assignments WHERE assignment_status='exported'"
            ).fetchall()
        }
        assert len(exported_after_cycle_1) == 3  # exactly one campaign missed out this cycle

        # Cycle 2 (target_campaign_ids re-resolved fresh, same as a real
        # next-day scheduled run): the 3 already-satisfied campaigns no
        # longer have a deficit, so they are not even targeted again -
        # only the missed campaign remains, and it is reached immediately.
        _run(conn, factory, campaigns=campaigns, pipeline_config=pipeline_config, max_units_total=3, max_locations=5)
        exported_after_cycle_2 = {
            r["campaign_id"] for r in conn.execute(
                "SELECT campaign_id FROM campaign_assignments WHERE assignment_status='exported'"
            ).fetchall()
        }
        assert exported_after_cycle_2 == {"camp-a1", "camp-a2", "camp-a3", "camp-b"}, (
            "the campaign missed in cycle 1 was still starved in cycle 2 - starvation is not bounded"
        )
    finally:
        conn.close()


def test_a_permanently_unreachable_campaign_does_not_block_others_fair_share(tmp_path):
    """Real second-order bug found during live production validation
    2026-09-09: camp-dead's ONLY industry is fully exhausted at every
    configured location (already 'completed' everywhere, confirmed via a
    prior real sweep - it can NEVER reach its own floor, since no pending
    unit for it exists or ever will within this run). This must NOT
    indefinitely block camp-live's real, available work at a later
    location - a campaign with genuinely zero reachable work is a
    distinct, honest outcome from being crowded out, and must not act as
    a permanent 'wait for me' gate for everyone else."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        camp_dead = _campaign("camp-dead", industries=["IndDead"])
        camp_live = _campaign("camp-live", industries=["IndLive"])
        campaigns = [camp_dead, camp_live]
        repository.sync_campaigns(conn, campaigns)
        pipeline_config = _pipeline_config(len(campaigns))

        # Pre-seed IndDead as 'completed' at BOTH configured cities (Los
        # Angeles, San Diego - see _location_config()'s default CA state)
        # - a real, honest, already-exhausted-everywhere state, exactly
        # like camp-07's Candles & Home Fragrance in the real incident.
        repository.sync_location_coverage(conn, _location_config())
        for city in ["Los Angeles", "San Diego"]:
            loc = next(
                l for l in repository.list_location_coverage_for_state(conn, "United States", "CA")
                if l.city_or_area == city
            )
            repository.ensure_location_industry_units(conn, loc.id, ["IndDead"])
            repository.mark_location_industry_unit_completed(conn, loc.id, "IndDead", run_id=None)

        def factory(location):
            if location.city_or_area == "Los Angeles":
                # IndDead is (correctly) never offered here again by a
                # real factory once exhausted - only IndLive genuinely
                # has nothing at LA specifically.
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            if location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-live.com", name="SD Live Co", industry="IndLive",
                ), contact_provider=_contact_provider("robin@sd-live.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["IndLive"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(
            conn, factory, campaigns=campaigns, pipeline_config=pipeline_config,
            max_units_total=5, max_locations=5,
        )

        rows = conn.execute(
            "SELECT campaign_id FROM campaign_assignments WHERE assignment_status='exported'"
        ).fetchall()
        exported_campaigns = {r["campaign_id"] for r in rows}
        assert "camp-live" in exported_campaigns, (
            f"camp-live was blocked by camp-dead's permanently-unreachable floor - units: "
            f"{[(u.location_label, u.industry) for u in result.units]}"
        )
    finally:
        conn.close()


def test_fairness_floor_is_configurable(tmp_path):
    """min_sourcing_units_per_deficient_campaign=0 must reproduce the
    exact prior (pre-fix) greedy-by-deficit-score behavior - the fairness
    guarantee is an explicit, human-adjustable config value, never an
    unconditional hardcoded rule."""
    from dataclasses import replace

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        camp_a = _campaign("camp-a", industries=["IndA1", "IndA2", "IndA3"])
        camp_b = _campaign("camp-b", industries=["IndB"])
        campaigns = [camp_a, camp_b]
        repository.sync_campaigns(conn, campaigns)
        pipeline_config = replace(_pipeline_config(len(campaigns)), min_sourcing_units_per_deficient_campaign=0)

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapters, scopes = [], []
                for i, ind in enumerate(["IndA1", "IndA2", "IndA3"]):
                    adapters.append(_adapter(conn, company_provider=_RealCompanyWithContact(
                        domain=f"la-a{i}.com", name=f"LA A Co {i}", industry=ind,
                    ), contact_provider=_contact_provider(f"j{i}@la-a{i}.com")))
                    scopes.append(ind)
                return LocationSourcingPlan(adapters=adapters, sourced_scopes=scopes, skipped_scopes=[])
            if location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-b.com", name="SD B Co", industry="IndB",
                ), contact_provider=_contact_provider("robin@sd-b.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["IndB"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(
            conn, factory, campaigns=campaigns, pipeline_config=pipeline_config,
            max_units_total=3, max_locations=5,
        )

        # floor=0 -> no fairness guarantee -> camp-a's 3-unit LA backlog
        # consumes the entire budget, San Diego is never reached, exactly
        # reproducing the real 2026-09-09 incident.
        assert result.locations_visited == ["CA/Los Angeles"]
        rows = conn.execute(
            "SELECT campaign_id FROM campaign_assignments WHERE assignment_status='exported'"
        ).fetchall()
        exported_campaigns = {r["campaign_id"] for r in rows}
        assert "camp-b" not in exported_campaigns
    finally:
        conn.close()


def test_fairness_does_not_re_serve_a_campaign_that_already_hit_its_floor(tmp_path):
    """Once camp-a receives its guaranteed floor (1 unit) and still has
    MORE pending industries at the same location, those extra units must
    be deferred (not processed ahead of camp-b) until camp-b has also
    received its own floor - proving the fairness check is re-evaluated
    live, per unit, not just once per location."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        camp_a = _campaign("camp-a", industries=["IndA1", "IndA2"])
        camp_b = _campaign("camp-b", industries=["IndB"])
        campaigns = [camp_a, camp_b]
        repository.sync_campaigns(conn, campaigns)
        pipeline_config = _pipeline_config(len(campaigns))

        def factory(location):
            if location.city_or_area == "Los Angeles":
                adapters, scopes = [], []
                for i, ind in enumerate(["IndA1", "IndA2"]):
                    adapters.append(_adapter(conn, company_provider=_RealCompanyWithContact(
                        domain=f"la-a{i}.com", name=f"LA A Co {i}", industry=ind,
                    ), contact_provider=_contact_provider(f"j{i}@la-a{i}.com")))
                    scopes.append(ind)
                return LocationSourcingPlan(adapters=adapters, sourced_scopes=scopes, skipped_scopes=[])
            if location.city_or_area == "San Diego":
                adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                    domain="sd-b.com", name="SD B Co", industry="IndB",
                ), contact_provider=_contact_provider("robin@sd-b.com"))
                return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["IndB"], skipped_scopes=[])
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        result = _run(
            conn, factory, campaigns=campaigns, pipeline_config=pipeline_config,
            max_units_total=2, max_locations=5,
        )

        # With only 2 total units allowed and 2 campaigns each needing a
        # floor of 1: camp-a gets its 1 (IndA1, higher/tied score, at LA),
        # then - even though IndA2 is still pending at LA - the SECOND
        # unit must go to camp-b's real work at San Diego (its own floor
        # not yet met), never a second helping for camp-a.
        units_by_campaign_industry = [(u.location_label, u.industry) for u in result.units]
        assert ("CA/San Diego", "IndB") in units_by_campaign_industry, (
            f"camp-b never got its floor met within the bound - units processed: {units_by_campaign_industry}"
        )
        assert len([u for u in units_by_campaign_industry if u[0] == "CA/Los Angeles"]) == 1, (
            "camp-a consumed a second LA unit before camp-b got its floor met"
        )
    finally:
        conn.close()


def test_reserve_off_by_default_never_changes_prior_behavior(tmp_path):
    """The default multiplier (0.0, when a caller's PipelineConfig doesn't
    set it) must reproduce the exact pre-2026-09-08 'no_deficit, factory
    never called' outcome - a real backward-compatibility guarantee."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        _already_exported(conn, "already-exported", "camp-x")

        def factory(location):
            raise AssertionError("reserve_multiplier=0.0 must reproduce the exact prior no_deficit behavior")

        result = _run(conn, factory, campaigns=[campaign])  # _pipeline_config() default: multiplier 0.0

        assert result.status == "no_deficit"
    finally:
        conn.close()


def test_a_fully_swept_location_does_not_use_up_max_locations(tmp_path):
    """2026-10-23 real production fix: with --max-locations N, the first N
    configured cities were re-visited every day even after their target
    units were all completed, so the walk never reached pending work further
    down the list. A location with nothing pending for the target campaigns
    must be skipped without counting toward max_locations."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        companies = {
            "Los Angeles": ("la-candles.com", "LA Candle Co", "jo@la-candles.com"),
            "San Diego": ("sd-candles.com", "SD Candle Co", "sam@sd-candles.com"),
        }

        def factory(location):
            if location.city_or_area not in companies:
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            domain, name, email = companies[location.city_or_area]
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain=domain, name=name, industry="Candles"), contact_provider=_contact_provider(email))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        import dataclasses

        pc = dataclasses.replace(_pipeline_config(1), target_leads_per_mailbox_per_day=5)  # 1 export != satisfied
        first = _run(conn, factory, campaigns=[campaign], pipeline_config=pc, max_locations=1, max_units_total=1)
        assert first.locations_visited == ["CA/Los Angeles"]

        second = _run(conn, factory, campaigns=[campaign], pipeline_config=pc, max_locations=1, max_units_total=1)
        assert second.locations_visited == ["CA/San Diego"]  # LA (nothing pending) skipped, not counted
        assert [u.location_label for u in second.units] == ["CA/San Diego"]
    finally:
        conn.close()
