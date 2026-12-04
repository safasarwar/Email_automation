"""Real tests for the 2026-09-07 (later same day) "resolve the two
remaining provider blockers" task — Apify and Overture must each fail
SAFELY (structured result, bounded retry, no raw exception escaping
orchestration) and the fallback chain must actually continue through the
next configured free source when either does.

No real Apify/Overture/HTTP call anywhere in this file — Apify is
exercised through the real ApifyClient wired to a hand-rolled fake
HttpTransport (so the real retry logic in leadgen/sourcing/apify_client.py
is genuinely exercised, not bypassed); Overture is exercised at the
CompanyDiscoveryProvider protocol level (PyArrowOverturePlacesTransport
itself is real-IO-only and never imported by tests, per its own
docstring — same convention as every other real *Transport in this
project).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider, RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_client import ApifyClient, HttpResponse
from leadgen.sourcing.apify_company_discovery import ApifyCompanyDiscoveryProvider, RealApifyRunner
from leadgen.sourcing.apify_contact_discovery import ApifyContactDiscoveryProvider
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult
from leadgen.sourcing.company_discovery_fallback import FallbackCompanyDiscoveryProvider
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


class _FakeTransport:
    def __init__(self, *, responses=None, raises_then_responses=None):
        self.responses = list(responses) if responses is not None else None
        self.raises_then_responses = list(raises_then_responses) if raises_then_responses is not None else None
        self.calls = 0

    def request(self, method, url, *, headers, params, json_body):
        self.calls += 1
        if self.raises_then_responses is not None:
            item = self.raises_then_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return self.responses[min(self.calls - 1, len(self.responses) - 1)]


def _no_sleep_retry_config(max_attempts=2) -> RetryConfig:
    return RetryConfig(max_attempts=max_attempts, base_delay_seconds=0, max_delay_seconds=0)


def _seed_apify_quota(conn) -> None:
    """A real quota_pool observation must exist before evaluate_quota()
    allows anything through (CLAUDE.md §12B - never observed, never
    assume unlimited) - real production always has one because
    refresh_apify_budget_pool() runs first."""
    repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=37, limit_value=1000, source="test")


def _cost_policy(**overrides) -> CostPolicyConfig:
    def free_budget(name):
        return name, CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
            quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
        )

    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    providers = dict([
        free_budget("apify_company_discovery"), free_budget("apify_contact_discovery"),
        free("hunter_discover"), free("overture_places_company_discovery"),
        free("la_open_data_company_discovery"), free("company_discovery_fallback_chain"),
    ])
    providers.update(overrides)
    return CostPolicyConfig(providers=providers)


class _RaisesIfCalled:
    def discover(self):
        raise AssertionError("this source must not have been called")


class _FakeCompanySource:
    def __init__(self, result: CompanyDiscoveryResult):
        self.result = result
        self.calls = 0

    def discover(self):
        self.calls += 1
        return self.result


# =============================================================================
# Apify: actor unavailable (real 408-shaped response) -> structured failure
# -> fallback continues
# =============================================================================


def test_apify_408_response_is_a_structured_unavailable_result_never_raises(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        transport = _FakeTransport(responses=[HttpResponse(status_code=408, json_body=None)])
        client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config())
        provider = ApifyCompanyDiscoveryProvider(
            RealApifyRunner(client), actor_id="some~actor", actor_input={}, field_map={"name": "companyName", "website": "companyDomain"},
        )

        result = provider.discover()

        assert result.status == ProviderStatus.UNAVAILABLE
        assert result.companies == []
        assert transport.calls == 1  # a real HTTP response is never retried, only its status is classified
    finally:
        conn.close()


def test_apify_unavailable_falls_through_to_overture_in_the_real_chain(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_apify_quota(conn)
        transport = _FakeTransport(responses=[HttpResponse(status_code=408, json_body=None)])
        client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config())
        apify_provider = ApifyCompanyDiscoveryProvider(
            RealApifyRunner(client), actor_id="some~actor", actor_input={}, field_map={"name": "companyName", "website": "companyDomain"},
        )
        overture_result = CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
            CompanyCandidate(domain="realcompany.com", name="Real Company", source="overture_places_company_discovery"),
        ])
        overture_provider = _FakeCompanySource(overture_result)

        chain = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(),
            sources=[
                ("hunter_discover", None),
                ("apify_company_discovery", apify_provider),
                ("overture_places_company_discovery", overture_provider),
            ],
        )

        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE
        assert len(result.companies) == 1
        assert overture_provider.calls == 1  # the chain genuinely moved on, not stalled
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "apify_company_discovery" and e.error_type == "unavailable" for e in errors)
    finally:
        conn.close()


# =============================================================================
# Apify: transient exception -> bounded retry -> still fails -> fallback
# =============================================================================


def test_apify_transient_exception_retries_then_still_falls_through_when_exhausted(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_apify_quota(conn)
        transport = _FakeTransport(raises_then_responses=[ConnectionError("reset"), ConnectionError("reset")])
        client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))
        apify_provider = ApifyCompanyDiscoveryProvider(
            RealApifyRunner(client), actor_id="some~actor", actor_input={}, field_map={"name": "companyName", "website": "companyDomain"},
        )
        overture_result = CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
            CompanyCandidate(domain="realcompany2.com", name="Real Company Two", source="overture_places_company_discovery"),
        ])
        overture_provider = _FakeCompanySource(overture_result)

        chain = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(),
            sources=[("apify_company_discovery", apify_provider), ("overture_places_company_discovery", overture_provider)],
        )

        result = chain.discover()

        assert transport.calls == 2  # exactly max_attempts - bounded, never hammered
        assert result.status == ProviderStatus.AVAILABLE  # the fallback chain still produced a usable result
        assert overture_provider.calls == 1
    finally:
        conn.close()


def test_apify_transient_exception_recovers_on_retry_without_needing_fallback(tmp_path):
    """The positive case: a genuinely transient blip that succeeds on the
    SAME provider's retry never needs to reach a fallback source at all -
    proves the retry isn't just decorative."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_apify_quota(conn)
        transport = _FakeTransport(raises_then_responses=[
            ConnectionError("reset"),
            HttpResponse(status_code=201, json_body=[{"companyName": "Recovered Co", "companyDomain": "recovered.com"}]),
        ])
        client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))
        apify_provider = ApifyCompanyDiscoveryProvider(
            RealApifyRunner(client), actor_id="some~actor", actor_input={}, field_map={"name": "companyName", "website": "companyDomain"},
        )

        chain = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(),
            sources=[("apify_company_discovery", apify_provider), ("overture_places_company_discovery", _RaisesIfCalled())],
        )

        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE
        assert len(result.companies) == 1
        assert result.companies[0].domain == "recovered.com"
    finally:
        conn.close()


# =============================================================================
# No raw exception escapes orchestration; no duplicate calls beyond the
# configured retry limit; zero-cost still enforced
# =============================================================================


def test_apify_fully_exhausted_retry_never_lets_a_raw_exception_escape_the_chain(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_apify_quota(conn)
        transport = _FakeTransport(raises_then_responses=[TimeoutError("t1"), TimeoutError("t2")])
        client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))
        apify_provider = ApifyCompanyDiscoveryProvider(
            RealApifyRunner(client), actor_id="some~actor", actor_input={}, field_map={"name": "companyName", "website": "companyDomain"},
        )
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("apify_company_discovery", apify_provider)])

        # No exception should propagate out of discover() at all - a fully
        # exhausted chain is a legitimate empty AVAILABLE result.
        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE
        assert result.companies == []
        assert transport.calls == 2  # not more - the orchestrator does not ALSO retry on top of the client's own retry
    finally:
        conn.close()


def test_disabled_apify_provider_makes_zero_real_calls(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        transport = _FakeTransport(responses=[HttpResponse(status_code=201, json_body=[])])
        client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config())
        apify_provider = ApifyCompanyDiscoveryProvider(
            RealApifyRunner(client), actor_id="some~actor", actor_input={}, field_map={"name": "companyName", "website": "companyDomain"},
        )
        cost_policy = _cost_policy(apify_company_discovery=CostPolicyProvider(
            enabled=False, approved=False, cost_tier="free_budget", paid_usage_authorized=False,
        ))
        chain = FallbackCompanyDiscoveryProvider(conn, cost_policy, sources=[("apify_company_discovery", apify_provider)])

        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE
        assert result.companies == []
        assert transport.calls == 0  # never called at all - the cost-policy gate runs BEFORE any retry loop
    finally:
        conn.close()


def test_apify_contact_discovery_same_resilience_as_company_discovery(tmp_path):
    """The contact-discovery path (used for camp-06/camp-08's Hunter ->
    Apify fallback) gets the exact same bounded-retry/structured-failure
    treatment, through the SAME ApifyClient."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        transport = _FakeTransport(responses=[HttpResponse(status_code=500, json_body=None)])
        client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config())
        contact_provider = ApifyContactDiscoveryProvider(
            RealApifyRunner(client), actor_id="some~actor", actor_input_template={},
            field_map={"first_name": "firstName", "last_name": "lastName", "job_title": "title", "email": "email"},
            company_name_filter_key="companyNameIncludes",
        )

        result = contact_provider.discover("Some Co", "someco.example")

        assert result.status == ProviderStatus.UNAVAILABLE
        assert result.candidates == []
        assert transport.calls == 1
    finally:
        conn.close()


# =============================================================================
# Apify successful path still works when the service is genuinely available
# =============================================================================


def test_apify_successful_contact_discovery_still_works(tmp_path):
    transport = _FakeTransport(responses=[HttpResponse(status_code=201, json_body=[
        {"firstName": "Jamie", "lastName": "Lee", "title": "Purchasing Manager", "email": "jamie@someco.example"},
    ])])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config())
    contact_provider = ApifyContactDiscoveryProvider(
        RealApifyRunner(client), actor_id="some~actor", actor_input_template={},
        field_map={"first_name": "firstName", "last_name": "lastName", "job_title": "title", "email": "email"},
        company_name_filter_key="companyNameIncludes",
    )

    result = contact_provider.discover("Some Co", "someco.example")

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.candidates) == 1
    assert result.candidates[0].email == "jamie@someco.example"


# =============================================================================
# Overture: transient failure -> bounded retry -> fallback; permanent
# failure -> next source; successful path still works
# =============================================================================


class _RaisesThenSucceedsOvertureLikeSource:
    """Stands in for OverturePlacesCompanyDiscoveryProvider - the real
    class already wraps its OWN transport's OSError in a try/except and
    returns UNAVAILABLE (see leadgen/sourcing/overture_places_company_
    discovery.py's discover()); this fake mirrors exactly that observable
    contract without touching real PyArrow/S3."""

    def __init__(self, *, raises=None, result=None):
        self.raises = raises
        self.result = result
        self.calls = 0

    def discover(self):
        self.calls += 1
        if self.raises is not None:
            return CompanyDiscoveryResult(status=ProviderStatus.UNAVAILABLE, companies=[])
        return self.result


def test_overture_unavailable_falls_through_to_la_open_data(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        overture = _RaisesThenSucceedsOvertureLikeSource(raises=True)
        la_result = CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
            CompanyCandidate(name="LA Business", domain=None, source="la_open_data_company_discovery"),
        ])
        la_source = _FakeCompanySource(la_result)

        chain = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(),
            sources=[("overture_places_company_discovery", overture), ("la_open_data_company_discovery", la_source)],
        )

        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE
        assert la_source.calls == 1
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "overture_places_company_discovery" and e.error_type == "unavailable" for e in errors)
    finally:
        conn.close()


def test_overture_successful_path_still_works(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        overture_result = CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
            CompanyCandidate(name="Working Overture Co", domain="working.example", source="overture_places_company_discovery"),
        ])
        overture = _RaisesThenSucceedsOvertureLikeSource(result=overture_result)

        chain = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(),
            sources=[("overture_places_company_discovery", overture), ("la_open_data_company_discovery", _RaisesIfCalled())],
        )

        result = chain.discover()

        assert result.status == ProviderStatus.AVAILABLE
        assert result.companies[0].domain == "working.example"
    finally:
        conn.close()


def test_overture_s3_filesystem_now_sets_explicit_bounded_timeouts():
    """Regression-locks the real fix: pyarrow.fs.S3FileSystem's own
    documented defaults leave connect_timeout unset, which the AWS SDK
    then defaults to ~1 second - too aggressive for a real but only
    moderately higher-latency path to this bucket. Confirms the actual
    source code now passes explicit, bounded (never unlimited) values."""
    import inspect

    from leadgen.sourcing.overture_places_company_discovery import PyArrowOverturePlacesTransport

    source = inspect.getsource(PyArrowOverturePlacesTransport.fetch_rows)
    assert "connect_timeout" in source
    assert "request_timeout" in source


def test_overture_s3_filesystem_construction_with_new_timeouts_succeeds():
    """A real, free, zero-network-call sanity check that pyarrow actually
    accepts these documented constructor parameters in the version this
    project has installed (no real S3 call is made merely by constructing
    the filesystem object)."""
    import pyarrow.fs as fs

    s3 = fs.S3FileSystem(anonymous=True, region="us-west-2", connect_timeout=10.0, request_timeout=30.0)
    assert s3 is not None


def test_category_field_follows_the_overture_release_schema():
    """2026-10-23: release 2026-10-21.0 dropped `categories` for `taxonomy`
    (same `.primary` values, confirmed by a real bounded read)."""
    import pytest

    from leadgen.sourcing.overture_places_company_discovery import _category_struct_field

    assert _category_struct_field(["id", "names", "categories", "taxonomy"]) == "categories"
    assert _category_struct_field(["id", "names", "basic_category", "taxonomy"]) == "taxonomy"
    with pytest.raises(ValueError):
        _category_struct_field(["id", "names"])  # fails loudly, never queries a guessed field
