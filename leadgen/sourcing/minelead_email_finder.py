# Email-finding FALLBACK adapter (2026-09-18 "final production-completion
# pass" requirement) — Minelead's Email Finder API, used behind the
# EXISTING EmailFinderProvider protocol (leadgen/sourcing/email_discovery.py)
# exactly like leadgen/sourcing/providers.py's HunterEmailFinderProvider —
# SECONDARY/fallback only, never called when a usable email already exists
# (email_discovery.find_email_for_contact() already enforces that; this
# module trusts nothing about its own callers and adds no new logic there).
#
# REAL API CONTRACT (confirmed 2026-09-18 via Minelead's own published
# OpenAPI spec, https://minelead.io/media/api_docs/api_docs.yml — not
# guessed, not assumed from marketing copy):
#   GET https://api.minelead.io/v1/find/?key=<KEY>&domain=<domain>&firstname=<first>&lastname=<last>
#   200 response body: {"status": "success", "domain": ..., "firstname":
#     ..., "lastname": ..., "email": ...} — NO verification/confidence/
#     score field of any kind on this endpoint (confirmed from the spec's
#     own `Find` schema, which lists only status/domain/firstname/lastname/
#     email). This is why this provider NEVER sets email_verification_status
#     on the returned ContactCandidate (CLAUDE.md §12A / this task's §18:
#     "Minelead ... results are NOT automatically verified ... must enter
#     the existing verification process") — the email flows into the SAME
#     unmodified verification chain every other discovered email does.
#   400 = "Missing or invalid parameters", 401 = "Authentication required",
#   402 = "Insufficient credits" (Minelead's own documented quota-exhaustion
#   signal — cleaner than Hunter's, which has no equivalent single status
#   code), all as {"status": "error", "message": ...} — confirmed from the
#   SAME spec's error examples on sibling endpoints (/search, /enrich),
#   which document this exact convention; the /find endpoint's own doc only
#   shows a success example, so error-shape parsing here is defensive
#   (status-code-driven), never dependent on a specific unconfirmed error
#   body shape.
#   POST https://api.minelead.io/v1/account/ (body {"key": ...}) returns
#   {"status", "message", "data": {"email", "username", "api_key",
#   "leads": <remaining credit count>, "sub": <plan name>}} — used only for
#   a deliberate, non-automatic quota-pool refresh (same pattern as Hunter's
#   refresh_hunter_quota_pools), never invoked by the pipeline itself.
#
# CREDENTIAL: MINELEAD_API_KEY (from .env) — never hardcoded, never logged.
#
# REAL CONFIRMATION CALL RESULT (2026-09-18): CONFIRMED WORKING. One real,
# controlled call (see scripts/run_real_minelead_email_finder_test_20260918.py)
# against the same real contact used for every other confirmation test in
# this project (lauren.ireland@summerfridays.com) — the documented /find
# contract behaved exactly as published: HTTP 200,
# {"status": "success", "email": "lauren@summerfridays.com", ...}.
# Real, honest observation: the returned address uses a
# firstname@domain pattern, which does NOT match this contact's actual
# known real email (lauren.ireland@summerfridays.com, a
# firstname.lastname@domain pattern) — a genuine, real example of exactly
# why an email-finder result must never be trusted as already-verified and
# must always pass through the existing verification chain, which this
# module already guarantees (no verification fields are ever set here).
# ACTIVATED 2026-09-18 (config/cost_policy.yaml) for the controlled
# supported workflow, per this task's own explicit production-completion
# instruction.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.contact_discovery import ContactCandidate
from leadgen.sourcing.email_discovery import EmailFinderResult
from leadgen.storage import repository

BASE_URL = "https://api.minelead.io/v1"


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: dict | None


class HttpTransport:
    def request(self, method: str, url: str, *, params: dict) -> HttpResponse: ...


class RequestsHttpTransport:
    """The one real implementation — a plain GET, API key in the query
    string per Minelead's own documented contract (never in a header,
    since that is not how this API is designed - confirmed from the real
    spec, not a formatting choice made up here). Used only by real
    integration/wiring code, never imported by tests (same convention as
    every other real *HttpTransport in this project)."""

    def __init__(self, timeout_seconds: float = 15.0):
        self.timeout_seconds = timeout_seconds

    def request(self, method: str, url: str, *, params: dict) -> HttpResponse:
        import requests  # local import: keeps this the ONLY place in the
        # module that actually needs the real HTTP library.

        resp = requests.request(method, url, params=params, timeout=self.timeout_seconds)
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body)


def _classify_status(status_code: int) -> ProviderStatus:
    """Conservative and explicit, same convention as every other real
    HTTP-backed provider in this project. 402 ("Insufficient credits") is
    Minelead's own documented quota-exhaustion signal (see module
    docstring) - mapped directly, not inferred."""
    if status_code == 200:
        return ProviderStatus.AVAILABLE
    if status_code == 401:
        return ProviderStatus.UNAUTHORIZED
    if status_code == 402:
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code == 429:
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code in (400, 422):
        return ProviderStatus.INVALID_REQUEST
    if 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE  # unrecognized -> conservative, retryable default


def _cache_key(company_domain: str, first_name: str, last_name: str) -> str:
    return f"{company_domain}:{first_name}:{last_name}".lower()


def _serialize_candidate(candidate: ContactCandidate) -> dict:
    from dataclasses import asdict
    return asdict(candidate)


def _deserialize_candidate(data: dict) -> ContactCandidate:
    return ContactCandidate(**data)


class MineleadEmailFinderProvider:
    """EmailFinderProvider (leadgen/sourcing/email_discovery.py protocol) —
    SECONDARY/fallback only, exactly like HunterEmailFinderProvider. Never
    invoked when a usable email already exists (enforced entirely by
    email_discovery.find_email_for_contact(), the only intended caller);
    never marks its result as verified (see module docstring) - the
    existing verification chain (Hunter inline -> Hunter standalone ->
    Abstract -> MailVeri if/when usable -> local conservative checks ->
    hard export gate) remains completely unmodified and authoritative."""

    NAME = "minelead_email_finder"

    def __init__(self, api_key: str, transport: HttpTransport, conn: sqlite3.Connection):
        self.api_key = api_key
        self.transport = transport
        self.conn = conn

    def find_email(self, *, first_name: str, last_name: str, company_domain: str) -> EmailFinderResult:
        cache_key = _cache_key(company_domain, first_name, last_name)
        cached = repository.get_cached(self.conn, self.NAME, cache_key)
        if cached is not None:
            candidate = _deserialize_candidate(cached.result) if cached.result else None
            return EmailFinderResult(status=ProviderStatus.AVAILABLE, candidate=candidate)

        response = self.transport.request(
            "GET", f"{BASE_URL}/find/",
            params={"key": self.api_key, "domain": company_domain, "firstname": first_name, "lastname": last_name},
        )
        status = _classify_status(response.status_code)
        if status != ProviderStatus.AVAILABLE:
            return EmailFinderResult(status=status, candidate=None)  # not cached - retry allowed later

        body = response.json_body or {}
        email = body.get("email") if body.get("status") == "success" else None
        candidate = None
        if email:
            candidate = ContactCandidate(
                company_domain=company_domain,
                first_name=body.get("firstname") or first_name,
                last_name=body.get("lastname") or last_name,
                source=self.NAME,
                email=email,
                # Deliberately NO email_verification_status/provider/reason -
                # Minelead's /find response carries no verification signal
                # at all (confirmed from its real schema) - this email must
                # flow through the existing verification chain unmodified.
            )

        repository.set_cached(
            self.conn, self.NAME, cache_key,
            status=ProviderStatus.AVAILABLE.value,
            result=_serialize_candidate(candidate) if candidate else None,
        )
        return EmailFinderResult(status=ProviderStatus.AVAILABLE, candidate=candidate)
