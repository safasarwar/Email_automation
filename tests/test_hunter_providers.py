"""Real tests for leadgen/sourcing/providers.py's Hunter-specific
implementations (HunterDiscoverProvider, HunterDomainSearchProvider,
HunterEmailFinderProvider) and the verification mapping. All HTTP is a
fake transport — no real network call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider, RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.contact_discovery import TitleTierLists
from leadgen.sourcing.hunter_client import HttpResponse, HunterClient
from leadgen.sourcing.providers import (
    HUNTER_VERIFICATION_STATUS_MAPPING,
    HunterDiscoverProvider,
    HunterDomainSearchProvider,
    HunterEmailFinderProvider,
    _map_hunter_verification,
    refresh_hunter_quota_pools,
)
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _tiers() -> TitleTierLists:
    return TitleTierLists(
        primary=["Procurement Manager", "Buyer", "Packaging"],
        secondary=["Supply Chain Manager", "Operations"],
        executive=["Founder", "Owner", "CEO"],
    )


class _FakeTransport:
    def __init__(self, response: HttpResponse):
        self.response = response
        self.calls: list[dict] = []

    def request(self, method, url, *, params=None, json_body=None, headers=None):
        self.calls.append({"method": method, "url": url, "params": params, "json_body": json_body})
        return self.response


def _client(response: HttpResponse) -> tuple[HunterClient, _FakeTransport]:
    transport = _FakeTransport(response)
    client = HunterClient("key", transport, retry_config=RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0))
    return client, transport


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


# --- verification mapping ----------------------------------------------


def test_verification_mapping_table_covers_all_confirmed_statuses():
    assert HUNTER_VERIFICATION_STATUS_MAPPING == {
        "valid": "verified",
        "accept_all": "risky",
        "unknown": "unknown",
        "invalid": "invalid",
    }


def test_map_verification_valid_becomes_verified():
    fields = _map_hunter_verification({"status": "valid", "date": "2026-08-20"}, "hunter_domain_search")
    assert fields["email_verification_status"] == "verified"
    assert fields["email_verified_at"] == "2026-08-20"
    assert fields["email_verification_provider"] == "hunter_domain_search"


def test_map_verification_accept_all_becomes_risky_non_exportable():
    fields = _map_hunter_verification({"status": "accept_all", "date": "2026-08-20"}, "p")
    assert fields["email_verification_status"] == "risky"


def test_map_verification_unknown_stays_unknown():
    fields = _map_hunter_verification({"status": "unknown", "date": "2026-08-20"}, "p")
    assert fields["email_verification_status"] == "unknown"


def test_map_verification_invalid_stays_invalid():
    fields = _map_hunter_verification({"status": "invalid", "date": "2026-08-20"}, "p")
    assert fields["email_verification_status"] == "invalid"


def test_map_verification_no_result_becomes_not_verified_never_verified():
    """CLAUDE.md: 'Do not map a positive Hunter result merely from HTTP
    200.' Missing/null status must never become verified."""
    assert _map_hunter_verification(None, "p")["email_verification_status"] == "not_verified"
    assert _map_hunter_verification({}, "p")["email_verification_status"] == "not_verified"
    assert _map_hunter_verification({"status": None}, "p")["email_verification_status"] == "not_verified"


def test_map_verification_unrecognized_raw_status_fails_closed_to_unknown():
    fields = _map_hunter_verification({"status": "some_new_status_hunter_added", "date": "x"}, "p")
    assert fields["email_verification_status"] == "unknown"


# --- HunterDiscoverProvider --------------------------------------------


def test_discover_provider_parses_companies():
    client, _ = _client(HttpResponse(200, {"data": [
        {"domain": "x.com", "organization": "X Co"},
        {"domain": "y.com", "organization": "Y Co"},
    ]}, {}))
    provider = HunterDiscoverProvider(client, {"industry": {"include": ["Cosmetics"]}})

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert [c.domain for c in result.companies] == ["x.com", "y.com"]
    assert result.companies[0].source == "hunter_discover"


def test_discover_provider_stamps_known_country_on_every_result():
    """Discover's own response has no per-company location field - the
    country comes from the search filter the caller used, stamped
    uniformly since every result necessarily matches that filter."""
    client, _ = _client(HttpResponse(200, {"data": [
        {"domain": "x.com", "organization": "X Co"}, {"domain": "y.com", "organization": "Y Co"},
    ]}, {}))
    provider = HunterDiscoverProvider(client, {"headquarters_location": {"include": [{"country": "US"}]}}, known_country="United States")

    result = provider.discover()

    assert all(c.country == "United States" for c in result.companies)


def test_discover_provider_no_known_country_leaves_it_none():
    client, _ = _client(HttpResponse(200, {"data": [{"domain": "x.com", "organization": "X Co"}]}, {}))
    provider = HunterDiscoverProvider(client, {})
    result = provider.discover()
    assert result.companies[0].country is None


def test_discover_provider_stamps_known_industry_on_every_result():
    """Same reasoning as known_country: Discover's response carries none of
    OUR canonical config/campaigns.yaml industry_in labels, so a caller who
    deliberately searched using one confirmed label stamps it here -
    letting icp.py's industry_in scoring dimension match without a separate
    enrichment call."""
    client, _ = _client(HttpResponse(200, {"data": [
        {"domain": "x.com", "organization": "X Co"}, {"domain": "y.com", "organization": "Y Co"},
    ]}, {}))
    provider = HunterDiscoverProvider(client, {}, known_industry="Candles & Home Fragrance")

    result = provider.discover()

    assert all(c.industry == "Candles & Home Fragrance" for c in result.companies)


def test_discover_provider_no_known_industry_leaves_it_none():
    client, _ = _client(HttpResponse(200, {"data": [{"domain": "x.com", "organization": "X Co"}]}, {}))
    provider = HunterDiscoverProvider(client, {})
    result = provider.discover()
    assert result.companies[0].industry is None


def test_discover_provider_skips_entries_without_domain():
    client, _ = _client(HttpResponse(200, {"data": [{"organization": "No Domain Co"}]}, {}))
    provider = HunterDiscoverProvider(client, {})
    assert provider.discover().companies == []


def test_discover_provider_propagates_failure_status():
    client, _ = _client(HttpResponse(429, {"errors": [{"id": "too_many_requests", "code": 429}]}, {}))
    provider = HunterDiscoverProvider(client, {})
    result = provider.discover()
    assert result.status == ProviderStatus.QUOTA_EXHAUSTED
    assert result.companies == []


# --- HunterDomainSearchProvider ------------------------------------------


_DOMAIN_SEARCH_RESPONSE = {
    "data": {
        "domain": "malinandgoetz.com",
        "emails": [
            {"value": "owner@malinandgoetz.com", "first_name": "Andrew", "last_name": "Gotz",
             "position": "Owner", "decision_maker": True, "confidence": 99,
             "verification": {"date": "2026-08-21", "status": "valid"}, "sources": [{"uri": "https://linkedin.com/x"}]},
            {"value": "s.rice@malinandgoetz.com", "first_name": "Shantaija", "last_name": "Rice",
             "position": "Senior Packaging Engineer, Global Innovation", "decision_maker": False, "confidence": 98,
             "verification": {"date": "2026-08-20", "status": "valid"}, "sources": [{"uri": "https://linkedin.com/y"}]},
        ],
    }
}


def test_domain_search_preserves_every_relevant_candidate_undiscarded(tmp_path):
    """Design correction: the provider must NOT rank/truncate to one
    candidate internally - it returns Hunter's full relevant-contact list,
    with the extra fields (seniority, decision_maker, confidence) preserved
    for the pipeline's own ranking logic to use. Selecting the single
    strongest candidate happens in leadgen/sourcing/contact_discovery.py's
    discover_contact() (see test_contact_discovery.py), not here."""
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(200, _DOMAIN_SEARCH_RESPONSE, {}))
        provider = HunterDomainSearchProvider(client, _tiers(), conn)

        result = provider.discover("Malin+Goetz", "malinandgoetz.com")

        assert len(result.candidates) == 2  # both contacts preserved, none discarded
        by_name = {c.first_name: c for c in result.candidates}

        owner = by_name["Andrew"]
        assert owner.last_name == "Gotz"
        assert owner.job_title == "Owner"
        assert owner.decision_maker is True
        assert owner.confidence == 99
        assert owner.email == "owner@malinandgoetz.com"
        assert owner.email_verification_status == "verified"
        assert owner.source_url == "https://linkedin.com/x"

        packaging = by_name["Shantaija"]
        assert packaging.last_name == "Rice"
        assert packaging.job_title == "Senior Packaging Engineer, Global Innovation"
        assert packaging.decision_maker is False
        assert packaging.confidence == 98
        assert packaging.email == "s.rice@malinandgoetz.com"
        assert packaging.email_verification_status == "verified"
        assert packaging.source_url == "https://linkedin.com/y"
    finally:
        conn.close()


def test_domain_search_sends_job_titles_filter_and_limit(tmp_path):
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(200, {"data": {"emails": []}}, {}))
        provider = HunterDomainSearchProvider(client, _tiers(), conn)
        provider.discover(None, "x.com")
        call = transport.calls[0]
        assert call["params"]["domain"] == "x.com"
        assert "Procurement" in call["params"]["job_titles"]
        assert call["params"]["limit"] == 10
    finally:
        conn.close()


def test_domain_search_caches_and_second_call_does_not_hit_transport(tmp_path):
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(200, _DOMAIN_SEARCH_RESPONSE, {}))
        provider = HunterDomainSearchProvider(client, _tiers(), conn)

        first = provider.discover("Malin+Goetz", "malinandgoetz.com")
        second = provider.discover("Malin+Goetz", "malinandgoetz.com")

        assert len(transport.calls) == 1  # second call served from cache
        assert len(first.candidates) == len(second.candidates) == 2  # whole list round-trips through the cache
        assert {c.email for c in first.candidates} == {c.email for c in second.candidates}
    finally:
        conn.close()


def test_domain_search_no_contacts_caches_empty_result(tmp_path):
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(200, {"data": {"emails": []}}, {}))
        provider = HunterDomainSearchProvider(client, _tiers(), conn)

        first = provider.discover(None, "x.com")
        second = provider.discover(None, "x.com")

        assert first.candidates == []
        assert second.candidates == []
        assert len(transport.calls) == 1  # empty result still cached - no duplicate credit spend
    finally:
        conn.close()


def test_domain_search_failure_is_not_cached_allows_retry_next_time(tmp_path):
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(429, {"errors": [{"id": "x", "code": 429}]}, {}))
        provider = HunterDomainSearchProvider(client, _tiers(), conn)

        result = provider.discover(None, "x.com")

        assert result.status == ProviderStatus.QUOTA_EXHAUSTED
        from leadgen.storage import repository
        assert repository.get_cached(conn, "hunter_domain_search", "x.com") is None
    finally:
        conn.close()


def test_domain_search_preserves_unnamed_contacts_too_ranking_happens_downstream(tmp_path):
    """The provider no longer decides "full name required" itself - it
    preserves an anonymous/pattern-guessed contact right alongside a named
    one; leadgen/sourcing/contact_discovery.py's rank_candidates() is what
    deprioritizes the unnamed entry (see test_contact_discovery.py)."""
    conn = _db(tmp_path)
    try:
        response = {"data": {"emails": [
            {"value": "unnamed@x.com", "first_name": None, "last_name": None, "position": "Procurement Manager",
             "decision_maker": True, "confidence": 99, "verification": {"status": "valid", "date": "d"}},
            {"value": "named@x.com", "first_name": "Sam", "last_name": "Lee", "position": "Operations",
             "decision_maker": False, "confidence": 80, "verification": {"status": "valid", "date": "d"}},
        ]}}
        client, _ = _client(HttpResponse(200, response, {}))
        provider = HunterDomainSearchProvider(client, _tiers(), conn)

        result = provider.discover(None, "x.com")

        assert {c.email for c in result.candidates} == {"unnamed@x.com", "named@x.com"}
    finally:
        conn.close()


# --- HunterEmailFinderProvider -----------------------------------------


def test_email_finder_provider_returns_candidate_with_verification(tmp_path):
    conn = _db(tmp_path)
    try:
        client, _ = _client(HttpResponse(200, {"data": {
            "email": "ada@x.com", "first_name": "Ada", "last_name": "Lovelace", "position": "Buyer",
            "verification": {"status": "valid", "date": "2026-08-20"},
        }}, {}))
        provider = HunterEmailFinderProvider(client, conn)

        result = provider.find_email(first_name="Ada", last_name="Lovelace", company_domain="x.com")

        assert result.status == ProviderStatus.AVAILABLE
        assert result.candidate.email == "ada@x.com"
        assert result.candidate.email_verification_status == "verified"
    finally:
        conn.close()


def test_email_finder_provider_null_result_returns_no_candidate_not_verified_false_positive(tmp_path):
    """Mirrors the real null-result response observed in a live test:
    email null, verification.status null -> no candidate, never a
    fabricated 'verified' outcome."""
    conn = _db(tmp_path)
    try:
        client, _ = _client(HttpResponse(200, {"data": {
            "email": None, "first_name": None, "last_name": None,
            "verification": {"date": None, "status": None},
        }}, {}))
        provider = HunterEmailFinderProvider(client, conn)

        result = provider.find_email(first_name="Patrick", last_name="Collison", company_domain="stripe.com")

        assert result.status == ProviderStatus.AVAILABLE
        assert result.candidate is None
    finally:
        conn.close()


def test_email_finder_provider_caches_by_domain_and_name(tmp_path):
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(200, {"data": {
            "email": "ada@x.com", "verification": {"status": "valid", "date": "d"},
        }}, {}))
        provider = HunterEmailFinderProvider(client, conn)

        provider.find_email(first_name="Ada", last_name="Lovelace", company_domain="x.com")
        provider.find_email(first_name="Ada", last_name="Lovelace", company_domain="x.com")

        assert len(transport.calls) == 1
    finally:
        conn.close()


# --- refresh_hunter_quota_pools ------------------------------------------


def _account_cost_policy(**overrides) -> CostPolicyConfig:
    defaults = CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
    return CostPolicyConfig(providers={"hunter_account": overrides.get("hunter_account", defaults)})


def test_refresh_hunter_quota_pools_persists_every_pool_verbatim(tmp_path):
    """Shape of a REAL Free-plan GET /account response (2026-10-23):
    "available" is the plan allowance and "remaining" what is left."""
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(200, {"data": {
            "plan_name": "Free",
            "requests": {
                "searches": {"used": 3, "available": 50, "remaining": 47},
                "verifications": {"used": 6, "available": 100, "remaining": 94},
                "credits": {"used": 3.0, "available": 50.0, "remaining": 47.0},
            },
        }}, {}))

        status = refresh_hunter_quota_pools(conn, client, _account_cost_policy())

        assert status == ProviderStatus.AVAILABLE
        assert len(transport.calls) == 1
        assert transport.calls[0]["url"].endswith("/account")

        searches = repository.get_quota_pool(conn, "hunter", "searches")
        assert searches.used == 3
        assert searches.limit_value == 50  # used + remaining
        assert searches.source == "hunter_account_endpoint"

        verifications = repository.get_quota_pool(conn, "hunter", "verifications")
        assert verifications.used == 6
        assert verifications.limit_value == 100

        credits = repository.get_quota_pool(conn, "hunter", "credits")
        assert credits.used == 3
        assert credits.limit_value == 50
    finally:
        conn.close()


def test_refresh_hunter_quota_pools_fully_used_plan_is_seen_as_exhausted(tmp_path):
    """Real 2026-10-23 response: the old used + available formula stored a
    limit of 100 here, so the quota gate believed 50 searches remained."""
    from leadgen.common.quota_policy import evaluate_quota

    conn = _db(tmp_path)
    try:
        client, _ = _client(HttpResponse(200, {"data": {"plan_name": "Free", "requests": {
            "searches": {"used": 50, "available": 50, "remaining": 0},
        }}}, {}))
        refresh_hunter_quota_pools(conn, client, _account_cost_policy())
        assert repository.get_quota_pool(conn, "hunter", "searches").limit_value == 50
        assert not evaluate_quota(conn, "hunter", ["searches"]).allowed
    finally:
        conn.close()


def test_refresh_hunter_quota_pools_without_remaining_reads_available_as_the_plan_total(tmp_path):
    """No "remaining" key: the stricter reading (available = plan total)."""
    conn = _db(tmp_path)
    try:
        client, _ = _client(HttpResponse(200, {"data": {"requests": {"searches": {"used": 50, "available": 50}}}}, {}))
        refresh_hunter_quota_pools(conn, client, _account_cost_policy())
        assert repository.get_quota_pool(conn, "hunter", "searches").limit_value == 50
    finally:
        conn.close()


def test_refresh_hunter_quota_pools_blocked_by_cost_policy_persists_nothing(tmp_path):
    conn = _db(tmp_path)
    try:
        client, transport = _client(HttpResponse(200, {"data": {
            "requests": {"searches": {"used": 3, "available": 47}},
        }}, {}))
        cost_policy = _account_cost_policy(
            hunter_account=CostPolicyProvider(enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False)
        )

        status = refresh_hunter_quota_pools(conn, client, cost_policy)

        assert status == ProviderStatus.BLOCKED_BY_COST_POLICY
        assert len(transport.calls) == 0  # never even called - blocked before the request
        assert repository.get_quota_pool(conn, "hunter", "searches") is None
    finally:
        conn.close()


def test_refresh_hunter_quota_pools_incomplete_entry_not_persisted(tmp_path):
    """An entry missing used/available is never guessed at - simply
    skipped, leaving that pool's quota state exactly as unknown as before
    (the pre-call gate then fails closed, per leadgen/common/quota_policy.py)."""
    conn = _db(tmp_path)
    try:
        client, _ = _client(HttpResponse(200, {"data": {
            "requests": {
                "searches": {"used": 3, "available": 47},
                "verifications": {"used": None, "available": None},
            },
        }}, {}))

        refresh_hunter_quota_pools(conn, client, _account_cost_policy())

        assert repository.get_quota_pool(conn, "hunter", "searches").used == 3
        assert repository.get_quota_pool(conn, "hunter", "verifications") is None
    finally:
        conn.close()


def test_refresh_hunter_quota_pools_provider_failure_persists_nothing(tmp_path):
    conn = _db(tmp_path)
    try:
        client, _ = _client(HttpResponse(429, {"errors": [{"id": "too_many_requests", "code": 429}]}, {}))

        status = refresh_hunter_quota_pools(conn, client, _account_cost_policy())

        assert status == ProviderStatus.QUOTA_EXHAUSTED
        assert repository.get_quota_pool(conn, "hunter", "searches") is None
    finally:
        conn.close()
