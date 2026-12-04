"""2026-10-24 "improve daily lead supply" regression tests:
  * a location/industry unit whose search never really happened (contact
    discovery blocked, paid budget refused, provider outage) stays PENDING
    and is retried - never closed as "searched"; a genuine empty search is;
  * every attempt and its yield is recorded (search_yield_log);
  * the walk stops on a budget/contact-discovery refusal instead of
    spending further units on the same refusal;
  * locations that produced qualified leads are visited first;
  * query terms: proven duplicates-only terms are dropped, proven
    QUALIFIED yield ranks first.
Fakes / local SQLite only - no network, no paid call."""

from __future__ import annotations

from leadgen.common import errors as errors_module
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.pipeline import _classify_campaign_deficit_unit_outcome
from leadgen.sourcing.base import LocationSourcingPlan, SourcingResult
from leadgen.sourcing.keyword_variations import QueryVariation
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import ProcessingError
from tests.test_campaign_deficit_driven_sourcing import (
    _adapter,
    _campaign,
    _contact_provider,
    _RealCompanyWithContact,
    _run,
)


def _err(stage, provider, error_type):
    return ProcessingError(stage=stage, provider=provider, error_type=error_type, timestamp=now_iso())


# --- classification -------------------------------------------------------------


def test_companies_found_but_every_contact_provider_out_is_not_an_empty_search():
    errors = [_err("contact_discovery", "hunter_domain_search", "quota_insufficient"),
              _err("contact_discovery", "apify_contact_discovery", "quota_exhausted"),
              _err("contact_discovery", "website_team_page_scraper", "blocked_by_cost_policy")]
    assert _classify_campaign_deficit_unit_outcome({"discovered": 0}, errors, []) == "contact_discovery_unavailable"


def test_one_contact_provider_out_while_another_searched_is_a_real_empty_result():
    errors = [_err("contact_discovery", "hunter_domain_search", "quota_insufficient")]
    assert _classify_campaign_deficit_unit_outcome({"discovered": 0}, errors, []) == "no_qualifying_businesses_found"


def test_a_paid_budget_refusal_is_its_own_retryable_outcome():
    errors = [_err("apify_paid_budget", "apify_3", "blocked_by_paid_budget_policy")]
    outcome = _classify_campaign_deficit_unit_outcome({"discovered": 0}, errors, [])
    assert outcome == "paid_budget_exhausted" and outcome in repository.RETRYABLE_UNIT_OUTCOMES


# --- the walk ---------------------------------------------------------------------


class _ContactOutageAdapter:
    """A company search that ran, but every contact provider was refused."""

    def __init__(self, conn):
        self.conn = conn

    def fetch(self):
        for provider, err in (("hunter_domain_search", "quota_insufficient"),
                              ("apify_contact_discovery", "quota_exhausted")):
            errors_module.record_error(self.conn, stage="contact_discovery", error_type=err, provider=provider,
                                       retryable=True)
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=[])


def _unit(conn, city, industry="Candles"):
    return conn.execute(
        "SELECT u.* FROM location_industry_units u JOIN location_coverage l ON l.id = u.location_coverage_id "
        "WHERE l.city_or_area = ? AND u.canonical_industry = ?", (city, industry),
    ).fetchone()


def test_a_unit_blocked_by_a_contact_outage_stays_pending_and_the_walk_stops(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        def factory(location):
            return LocationSourcingPlan(adapters=[_ContactOutageAdapter(conn)], sourced_scopes=["Candles"],
                                        skipped_scopes=[])

        result = _run(conn, factory, campaigns=[campaign], max_locations=5, max_units_total=5)
        assert result.status == "provider_stop" and len(result.units) == 1  # no further units wasted
        unit = _unit(conn, "Los Angeles")
        assert unit["status"] == "pending" and unit["attempts"] == 1
        assert unit["last_outcome"] == "contact_discovery_unavailable"
        log = conn.execute("SELECT * FROM search_yield_log").fetchall()
        assert len(log) == 1 and log[0]["outcome"] == "contact_discovery_unavailable"
    finally:
        conn.close()


def test_a_real_search_is_completed_and_its_qualified_yield_recorded(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])

        def factory(location):
            if location.city_or_area != "Los Angeles":
                return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])
            adapter = _adapter(conn, company_provider=_RealCompanyWithContact(
                domain="lacandle.com", name="LA Candle Co", industry="Candles"),
                contact_provider=_contact_provider("jo@lacandle.com"))
            return LocationSourcingPlan(adapters=[adapter], sourced_scopes=["Candles"], skipped_scopes=[])

        _run(conn, factory, campaigns=[campaign], max_locations=1, max_units_total=1)
        unit = _unit(conn, "Los Angeles")
        assert unit["status"] == "completed" and unit["attempts"] == 1 and unit["last_outcome"] == "exported"
        log = conn.execute("SELECT * FROM search_yield_log").fetchone()
        assert log["qualified_leads"] == 1 and log["new_leads"] == 1 and log["location_label"] == "CA/Los Angeles"
        assert repository.location_qualified_yield(conn) == {unit["location_coverage_id"]: 1}
    finally:
        conn.close()


def test_a_location_with_qualified_yield_is_visited_first(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-x", industries=["Candles"])
        repository.sync_campaigns(conn, [campaign])
        visited = []

        def factory(location):
            visited.append(location.city_or_area)
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=[])

        _run(conn, factory, campaigns=[campaign], max_locations=1, max_units_total=1)  # seeds coverage rows
        sd = conn.execute("SELECT id FROM location_coverage WHERE city_or_area = 'San Diego'").fetchone()["id"]
        repository.record_search_yield(conn, search_kind="location_unit", outcome="exported", run_id="r",
                                       location_coverage_id=sd, discovered=2, qualified_leads=2)
        visited.clear()
        _run(conn, factory, campaigns=[campaign], max_locations=1, max_units_total=1)
        assert visited[0] == "San Diego"
    finally:
        conn.close()


# --- query-term ranking --------------------------------------------------------------


def test_duplicates_only_terms_are_dropped_and_qualified_yield_ranks_first(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        terms = ["dup", "good", "untried"]
        repository.sync_query_terms(conn, "camp-05", [QueryVariation(t, t, "base_term") for t in terms])
        for _ in range(2):
            repository.record_query_term_pull(conn, "camp-05", "dup", items_returned=15, exhausted=False,
                                              useful_new=0, run_id="r", duplicates=15)
        repository.record_query_term_pull(conn, "camp-05", "good", items_returned=15, exhausted=False,
                                          useful_new=0, run_id="r", qualified=2, duplicates=13)
        first = repository.next_query_term(conn, "camp-05", terms)
        assert first["term"] == "good"  # proven qualified yield, even though its LAST pull had 0 new
        rest = repository.next_query_term(conn, "camp-05", terms, skip={"good"})
        assert rest["term"] == "untried"
        assert repository.next_query_term(conn, "camp-05", terms, skip={"good", "untried"}) is None  # "dup" dropped
    finally:
        conn.close()
