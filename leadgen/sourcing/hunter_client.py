# Low-level Hunter.io HTTP client (CLAUDE.md §8: provider-specific code
# isolated behind its own adapter). Base URL, auth, request construction,
# response parsing, and HTTP-status classification live here; the
# higher-level provider classes in leadgen/sourcing/providers.py hold the
# Discover/Domain-Search/Email-Finder-specific field mapping and business
# behavior (caching, title-tier selection, etc.).
#
# HTTP transport is injected (HttpTransport protocol) — this module makes
# no real network call on its own. RequestsHttpTransport is the one
# concrete implementation that does, used only by real integration code,
# never by tests (which supply a fake transport — "mocks/synthetic data").
#
# Status classification is empirical, not invented — derived from a real
# session testing this account (auth/health, Discover, Domain Search,
# Email Finder all confirmed working; a deliberate malformed-params call
# confirmed the documented 400 error shape). See
# leadgen/common/provider_status.py for why INVALID_REQUEST exists.
#
# CLAUDE.md §12B: this client itself enforces nothing about whether it's
# *permitted* to be called — that's leadgen/common/cost_policy.py's job,
# applied by the caller before ever constructing a request here. This
# client never reads api keys from the environment itself either; the
# caller is responsible for sourcing HUNTER_API_KEY from .env and passing
# it in, keeping this class fully testable without any real credential.

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from leadgen.campaigns.schema import RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.retry import RetryExhausted, call_with_retry, is_transient_network_error

BASE_URL = "https://api.hunter.io/v2"


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: dict | list | None
    headers: dict


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        headers: dict | None = None,
    ) -> HttpResponse: ...


class RequestsHttpTransport:
    """The one real implementation — makes an actual HTTP call via
    `requests`. Used only by real integration/wiring code, never imported
    by tests."""

    def __init__(self, timeout_seconds: float = 20.0):
        self.timeout_seconds = timeout_seconds

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        headers: dict | None = None,
    ) -> HttpResponse:
        import requests  # local import: keeps this the ONLY place in the

        # module that actually needs the real HTTP library.
        resp = requests.request(
            method, url, params=params, json=json_body, headers=headers, timeout=self.timeout_seconds
        )
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body, headers=dict(resp.headers))


def classify_http_status(status_code: int) -> ProviderStatus:
    """Empirically derived (see module docstring), not assumed from docs
    alone — docs said Free-plan `limit` values are "ignored"; the real
    behavior was a 400 rejection, which is exactly the INVALID_REQUEST
    case this function must classify correctly rather than silently
    treating as a generic failure."""
    if status_code in (200, 201, 202, 204):
        return ProviderStatus.AVAILABLE
    if status_code == 401:
        return ProviderStatus.UNAUTHORIZED
    if status_code == 403:
        return ProviderStatus.RATE_LIMITED
    if status_code == 429:
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code in (400, 404, 422, 451):
        return ProviderStatus.INVALID_REQUEST
    if 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE  # unrecognized -> conservative, retryable default


@dataclass(frozen=True)
class HunterResult:
    status: ProviderStatus
    data: dict | list | None = None
    error_id: str | None = None
    error_detail: str | None = None


class HunterClient:
    def __init__(
        self,
        api_key: str,
        transport: HttpTransport,
        retry_config: RetryConfig | None = None,
    ):
        self.api_key = api_key
        self.transport = transport
        self.retry_config = retry_config or RetryConfig(max_attempts=2, base_delay_seconds=1, max_delay_seconds=5)

    def _headers(self) -> dict:
        return {"X-API-KEY": self.api_key, "Content-Type": "application/json"}

    def _call(self, method: str, path: str, *, params: dict | None = None, json_body: dict | None = None) -> HunterResult:
        url = f"{BASE_URL}{path}"
        try:
            response = call_with_retry(
                lambda: self.transport.request(method, url, params=params, json_body=json_body, headers=self._headers()),
                retry_config=self.retry_config,
                is_retryable=is_transient_network_error,
            )
        except (RetryExhausted, OSError):
            return HunterResult(status=ProviderStatus.UNAVAILABLE)

        status = classify_http_status(response.status_code)
        if status != ProviderStatus.AVAILABLE:
            error_id, error_detail = None, None
            if isinstance(response.json_body, dict):
                errors = response.json_body.get("errors")
                if errors:
                    error_id = errors[0].get("id")
                    error_detail = errors[0].get("details")
            return HunterResult(status=status, error_id=error_id, error_detail=error_detail)

        data = response.json_body.get("data") if isinstance(response.json_body, dict) else None
        return HunterResult(status=ProviderStatus.AVAILABLE, data=data)

    def auth_health(self) -> HunterResult:
        """Zero-credit — GET /auth/health. Not otherwise used by the
        providers below (they call cost_policy first instead), kept here
        for completeness/future diagnostics."""
        return self._call("GET", "/auth/health")

    def account(self) -> HunterResult:
        """Zero-credit — GET /account. Returns the real account's current
        usage per resource pool (data.requests.{searches,verifications,...}
        .{used,available}), consulted only by a deliberate quota refresh
        (leadgen/sourcing/providers.py's refresh_hunter_quota_pools), never
        automatically or on a schedule."""
        return self._call("GET", "/account")

    def discover(self, body: dict) -> HunterResult:
        return self._call("POST", "/discover", params={"api_key": self.api_key}, json_body=body)

    def domain_search(self, domain: str, *, job_titles: str | None = None, limit: int = 10) -> HunterResult:
        params = {"domain": domain, "limit": limit}
        if job_titles:
            params["job_titles"] = job_titles
        return self._call("GET", "/domain-search", params=params)

    def email_finder(self, *, domain: str, first_name: str, last_name: str) -> HunterResult:
        return self._call(
            "GET", "/email-finder",
            params={"domain": domain, "first_name": first_name, "last_name": last_name},
        )

    def email_verifier(self, email: str) -> HunterResult:
        """GET /email-verifier — Hunter's standalone verification endpoint
        (2026-09-06 fallback-verification investigation). Distinct from the
        inline verification bundled into domain_search()/email_finder()
        responses; params={"api_key": ..., "email": ...} per Hunter's own
        documented shape, same as the other GET endpoints above."""
        return self._call("GET", "/email-verifier", params={"email": email})
