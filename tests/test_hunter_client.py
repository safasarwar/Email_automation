"""Real tests for leadgen/sourcing/hunter_client.py. All HTTP is a fake
HttpTransport — no real network call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.hunter_client import HttpResponse, HunterClient, classify_http_status


class _FakeTransport:
    def __init__(self, responses: list[HttpResponse] | HttpResponse):
        self.responses = responses if isinstance(responses, list) else [responses]
        self.calls: list[dict] = []

    def request(self, method, url, *, params=None, json_body=None, headers=None):
        self.calls.append({"method": method, "url": url, "params": params, "json_body": json_body, "headers": headers})
        if len(self.responses) == 1:
            return self.responses[0]
        return self.responses[min(len(self.calls) - 1, len(self.responses) - 1)]


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0)


# --- classify_http_status ----------------------------------------------


def test_classify_success_codes():
    for code in (200, 201, 202, 204):
        assert classify_http_status(code) == ProviderStatus.AVAILABLE


def test_classify_401_unauthorized():
    assert classify_http_status(401) == ProviderStatus.UNAUTHORIZED


def test_classify_403_rate_limited():
    assert classify_http_status(403) == ProviderStatus.RATE_LIMITED


def test_classify_429_quota_exhausted():
    assert classify_http_status(429) == ProviderStatus.QUOTA_EXHAUSTED


def test_classify_400_404_422_451_invalid_request():
    for code in (400, 404, 422, 451):
        assert classify_http_status(code) == ProviderStatus.INVALID_REQUEST


def test_classify_5xx_unavailable():
    assert classify_http_status(503) == ProviderStatus.UNAVAILABLE


# --- HunterClient: auth --------------------------------------------------


def test_auth_health_sends_x_api_key_header():
    transport = _FakeTransport(HttpResponse(200, {"data": {"healthy": True, "is_logged_in": True}}, {}))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    result = client.auth_health()

    assert result.status == ProviderStatus.AVAILABLE
    assert result.data == {"healthy": True, "is_logged_in": True}
    assert transport.calls[0]["headers"]["X-API-KEY"] == "secret-key"
    assert transport.calls[0]["url"].endswith("/auth/health")


def test_account_sends_x_api_key_header_and_hits_account_path():
    transport = _FakeTransport(HttpResponse(200, {"data": {
        "plan_name": "Free",
        "requests": {"searches": {"used": 3, "available": 47}, "verifications": {"used": 6, "available": 94}},
    }}, {}))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    result = client.account()

    assert result.status == ProviderStatus.AVAILABLE
    assert result.data["requests"]["searches"] == {"used": 3, "available": 47}
    assert transport.calls[0]["headers"]["X-API-KEY"] == "secret-key"
    assert transport.calls[0]["url"].endswith("/account")


# --- HunterClient: discover ------------------------------------------------


def test_discover_sends_api_key_as_query_param_and_body():
    transport = _FakeTransport(HttpResponse(200, {"data": [{"domain": "x.com", "organization": "X Co"}], "meta": {"results": 1}}, {}))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    result = client.discover({"headquarters_location": {"include": [{"country": "US"}]}})

    assert result.status == ProviderStatus.AVAILABLE
    assert result.data == [{"domain": "x.com", "organization": "X Co"}]
    call = transport.calls[0]
    assert call["params"] == {"api_key": "secret-key"}
    assert call["json_body"] == {"headquarters_location": {"include": [{"country": "US"}]}}
    assert call["method"] == "POST"


def test_discover_free_plan_limit_rejection_classified_correctly():
    """Regression: this is the exact real error observed empirically -
    Free plan rejects a custom `limit`, unlike what generic docs implied."""
    transport = _FakeTransport(HttpResponse(
        400, {"errors": [{"id": "pagination_error", "code": 400, "details": "The search results are limited to 100 results on your current plan."}]}, {}
    ))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    result = client.discover({"limit": 1})

    assert result.status == ProviderStatus.INVALID_REQUEST
    assert result.error_id == "pagination_error"


# --- HunterClient: domain_search --------------------------------------------


def test_domain_search_builds_expected_request():
    transport = _FakeTransport(HttpResponse(200, {"data": {"domain": "x.com", "emails": []}}, {}))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    client.domain_search("x.com", job_titles="Procurement,Packaging", limit=10)

    call = transport.calls[0]
    assert call["method"] == "GET"
    assert call["url"].endswith("/domain-search")
    assert call["params"] == {"domain": "x.com", "limit": 10, "job_titles": "Procurement,Packaging"}
    assert call["headers"]["X-API-KEY"] == "secret-key"


def test_domain_search_omits_job_titles_when_not_given():
    transport = _FakeTransport(HttpResponse(200, {"data": {"domain": "x.com", "emails": []}}, {}))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    client.domain_search("x.com")

    assert "job_titles" not in transport.calls[0]["params"]


# --- HunterClient: email_finder ---------------------------------------------


def test_email_finder_builds_expected_request():
    transport = _FakeTransport(HttpResponse(200, {"data": {"email": None}}, {}))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    client.email_finder(domain="x.com", first_name="Ada", last_name="Lovelace")

    call = transport.calls[0]
    assert call["params"] == {"domain": "x.com", "first_name": "Ada", "last_name": "Lovelace"}


# --- retry/error behavior ---------------------------------------------------


def test_transport_exception_retries_then_succeeds():
    calls = {"n": 0}

    class FlakyTransport:
        def request(self, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("simulated")
            return HttpResponse(200, {"data": {"ok": True}}, {})

    client = HunterClient("secret-key", FlakyTransport(), retry_config=_retry_config())
    result = client.auth_health()

    assert result.status == ProviderStatus.AVAILABLE
    assert calls["n"] == 2


def test_transport_exception_exhausted_returns_unavailable():
    class AlwaysFailsTransport:
        def request(self, *a, **k):
            raise ConnectionError("always fails")

    client = HunterClient("secret-key", AlwaysFailsTransport(), retry_config=_retry_config())
    result = client.auth_health()

    assert result.status == ProviderStatus.UNAVAILABLE


def test_real_requests_connection_error_retries_then_succeeds():
    """2026-09-21 regression: the two tests above use the BUILTIN
    ConnectionError, which the OLD (buggy) is_retryable check also
    happened to match - that is exactly why this real gap went undetected
    until a real Hunter Domain Search call raised the REAL
    requests.exceptions.ConnectionError in production and was not
    retried. This test uses the real requests exception class."""
    import requests

    calls = {"n": 0}

    class FlakyTransport:
        def request(self, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.exceptions.ConnectionError("Connection aborted (simulated)")
            return HttpResponse(200, {"data": {"ok": True}}, {})

    client = HunterClient("secret-key", FlakyTransport(), retry_config=_retry_config())
    result = client.auth_health()

    assert result.status == ProviderStatus.AVAILABLE
    assert calls["n"] == 2


def test_real_requests_timeout_retries_then_succeeds():
    import requests

    calls = {"n": 0}

    class FlakyTransport:
        def request(self, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.exceptions.Timeout("read timed out (simulated)")
            return HttpResponse(200, {"data": {"ok": True}}, {})

    client = HunterClient("secret-key", FlakyTransport(), retry_config=_retry_config())
    result = client.auth_health()

    assert result.status == ProviderStatus.AVAILABLE
    assert calls["n"] == 2


def test_real_requests_connection_error_exhausted_returns_unavailable_not_raised():
    """The exact real-production scenario: every attempt fails with the
    real requests.exceptions.ConnectionError. The client must classify
    this into a structured HunterResult(status=UNAVAILABLE) - never let
    the raw exception escape to the caller (leadgen/sourcing/providers.py's
    HunterDomainSearchProvider, and beyond it leadgen/sourcing/
    contact_discovery.py's discover_contact())."""
    import requests

    class AlwaysFailsTransport:
        def request(self, *a, **k):
            raise requests.exceptions.ConnectionError("Connection aborted - reset by peer (simulated)")

    client = HunterClient("secret-key", AlwaysFailsTransport(), retry_config=_retry_config())
    result = client.domain_search("example.com")

    assert result.status == ProviderStatus.UNAVAILABLE


def test_429_is_not_retried_by_the_client_itself():
    """quota_exhausted is terminal - the client must not spend extra
    attempts hammering a quota-exceeded endpoint."""
    transport = _FakeTransport(HttpResponse(429, {"errors": [{"id": "too_many_requests", "code": 429}]}, {}))
    client = HunterClient("secret-key", transport, retry_config=_retry_config())

    result = client.domain_search("x.com")

    assert result.status == ProviderStatus.QUOTA_EXHAUSTED
    assert len(transport.calls) == 1  # exactly one attempt, no retry
