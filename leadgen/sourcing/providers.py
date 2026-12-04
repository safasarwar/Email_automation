# Adapters for lead data provider APIs (Apollo, Hunter.io, Clearbit, etc.).
# Each provider is isolated behind its own adapter (CLAUDE.md §8) so
# swapping/adding a provider never requires touching pipeline logic. Every
# call goes through leadgen/common/cost_policy.py's gate first (CLAUDE.md
# §12B) — a provider not enabled/approved/free-tier in
# config/cost_policy.yaml is never called, full stop, regardless of what it
# could return. Uses leadgen/common/retry.py for bounded backoff and reports
# status via leadgen/common/provider_status.py, including quota_exhausted —
# a provider running out of credits must not corrupt the pipeline, just get
# skipped in favor of other configured sources (CLAUDE.md §27), and never
# triggers an automatic switch to a paid provider.
#
# Hunter.io's three confirmed roles, built on leadgen/sourcing/
# hunter_client.py's HTTP layer:
#   - HunterDiscoverProvider   -> CompanyDiscoveryProvider (free company
#                                 discovery, leadgen/sourcing/company_discovery.py)
#   - HunterDomainSearchProvider -> ContactDiscoveryProvider (PRIMARY:
#                                 returns EVERY relevant contact + email +
#                                 verification found in one call, undiscarded
#                                 - ranking/selecting the strongest one
#                                 happens centrally in
#                                 leadgen/sourcing/contact_discovery.py's
#                                 discover_contact(), not inside this adapter)
#   - HunterEmailFinderProvider  -> EmailFinderProvider (SECONDARY/
#                                 fallback: email only, given an
#                                 already-known name + domain,
#                                 leadgen/sourcing/email_discovery.py)
# No Hunter enrichment for unrelated fields (phone numbers, etc.) is
# implemented — not requested, not needed by any confirmed campaign field.
#
# Verification mapping is explicit, not inferred from HTTP 200: Hunter's
# raw `verification.status` string is the ONLY thing that determines the
# normalized leadgen.verification.status.VerificationStatus — a 200
# response with no/null verification data maps to NOT_VERIFIED, never
# VERIFIED. See HUNTER_VERIFICATION_STATUS_MAPPING and
# _map_hunter_verification below; covered by tests/test_hunter_providers.py.
#
# Caching (leadgen/storage/repository.py get_cached/set_cached) only ever
# stores a SUCCESSFUL (ProviderStatus.AVAILABLE) outcome — a transient
# failure/quota-exhaustion is never cached, so it's naturally retried on a
# later run once the underlying condition may have changed. This is what
# "avoid duplicate reveals" / "check whether already processed" resolve to
# concretely: once Domain Search has found (or definitively found nothing
# for) a given domain, a rerun reuses that answer instead of spending
# another credit.

from __future__ import annotations

import sqlite3
from dataclasses import asdict

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.provider_status import RETRYABLE_STATUSES, ProviderStatus
from leadgen.sourcing.contact_discovery import ContactCandidate, ContactDiscoveryResult, TitleTierLists
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult
from leadgen.sourcing.email_discovery import EmailFinderResult
from leadgen.sourcing.hunter_client import HunterClient
from leadgen.storage import repository
from leadgen.verification.status import map_provider_status

# CLAUDE.md §12A: "If a provider uses a different positive status such as
# `valid`, that status must be explicitly mapped and approved... before it
# can pass the export gate." This IS that mapping, explicit and tested.
# Hunter's own documented raw values: valid | accept_all | unknown | invalid
# (Domain Search / Email Finder's embedded verification; the standalone
# Email Verifier endpoint has a couple more, e.g. disposable/webmail — not
# reachable through this mapping since that endpoint isn't called here).
HUNTER_VERIFICATION_STATUS_MAPPING = {
    "valid": "verified",
    "accept_all": "risky",  # server accepts anything - can't confirm this specific mailbox; non-exportable
    "unknown": "unknown",
    "invalid": "invalid",
}


def _map_hunter_verification(verification: dict | None, provider_name: str) -> dict:
    """Never defaults to verified. A missing/null status (HTTP 200, no
    real verification data) is NOT_VERIFIED — CLAUDE.md §12A: "Do not map
    a positive Hunter result merely from HTTP 200. The actual email
    verification status must be inspected." """
    raw_status = (verification or {}).get("status")
    if not raw_status:
        return {
            "email_verification_status": "not_verified",
            "email_verification_provider": provider_name,
            "email_verified_at": None,
            "email_verification_reason": "no_verification_data_returned",
        }
    normalized = map_provider_status(raw_status, HUNTER_VERIFICATION_STATUS_MAPPING)
    return {
        "email_verification_status": normalized.value,
        "email_verification_provider": provider_name,
        "email_verified_at": (verification or {}).get("date"),
        "email_verification_reason": f"hunter_status={raw_status}",
    }


def _serialize_candidate(candidate: ContactCandidate) -> dict:
    return asdict(candidate)


def _deserialize_candidate(data: dict) -> ContactCandidate:
    return ContactCandidate(**data)


# Curated, short keywords rather than the confirmed hierarchy's verbatim
# phrases — empirically validated in a real Hunter Domain Search test call
# (found "Senior Packaging Engineer, Global Innovation" via the "Packaging"
# keyword; the verbatim phrase "Packaging Engineer" would not have matched
# that free-text position string as a substring). Represents the SAME
# confirmed tiers, just in the form that actually matches Hunter's stored
# position text.
_HUNTER_JOB_TITLES_QUERY = (
    "Procurement,Purchasing,Sourcing,Packaging,Supply Chain,Operations,Founder,Owner,CEO,President,COO"
)


class HunterDiscoverProvider:
    """CompanyDiscoveryProvider. Free (confirmed both by Hunter's docs and
    a real test call) — not cached, since Discover is meant to be
    re-queried with different filters across runs, and there's no
    per-call cost reason to prevent that."""

    NAME = "hunter_discover"

    def __init__(
        self, client: HunterClient, filters: dict, *,
        known_country: str | None = None, known_industry: str | None = None,
    ):
        self.client = client
        self.filters = filters
        # See CompanyCandidate.country's docstring: Discover's response
        # doesn't echo location per result, so the caller states the
        # country this particular filtered search was scoped to (e.g.
        # "United States" when filters includes headquarters_location=US)
        # and every result is stamped with it.
        self.known_country = known_country
        # See CompanyCandidate.industry's docstring: same reasoning, using
        # OUR canonical config/campaigns.yaml industry_in label (never
        # Hunter's own industry filter taxonomy) - this is what lets
        # icp.py's industry_in scoring dimension actually match without an
        # extra enrichment call.
        self.known_industry = known_industry

    def discover(self) -> CompanyDiscoveryResult:
        result = self.client.discover(self.filters)
        if result.status != ProviderStatus.AVAILABLE:
            return CompanyDiscoveryResult(status=result.status, companies=[])

        items = result.data if isinstance(result.data, list) else []
        companies = [
            CompanyCandidate(
                domain=item["domain"], name=item.get("organization"),
                source=self.NAME, country=self.known_country, industry=self.known_industry,
            )
            for item in items
            if item.get("domain")
        ]
        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=companies)


class HunterDomainSearchProvider:
    """ContactDiscoveryProvider — PRIMARY method. Returns EVERY relevant
    contact Hunter's domain-search response contains (already server-side
    filtered to our confirmed title-hierarchy keywords via job_titles) as
    full ContactCandidate objects — first/last name, title, seniority,
    decision_maker flag, confidence, email + verification, provenance.
    Ranking/selection among them (title hierarchy, full-name preference,
    "reveal only the strongest candidate") is deliberately NOT done here —
    it happens once, centrally, in
    leadgen/sourcing/contact_discovery.py's discover_contact() via
    select_candidate_for_pipeline(), so this adapter never discards a
    candidate the pipeline's ranking logic might have picked differently.
    This is a single Domain Search call regardless of how many contacts it
    returns — preserving the full list costs no additional Hunter credit."""

    NAME = "hunter_domain_search"

    def __init__(self, client: HunterClient, tiers: TitleTierLists, conn: sqlite3.Connection, *, limit: int = 10):
        self.client = client
        self.tiers = tiers  # kept for interface stability; no longer used to rank here (see class docstring)
        self.conn = conn
        self.limit = limit

    def discover(self, company_name: str | None, company_domain: str) -> ContactDiscoveryResult:
        cached = repository.get_cached(self.conn, self.NAME, company_domain)
        if cached is not None:
            candidates = [_deserialize_candidate(c) for c in cached.result] if cached.result else []
            return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=candidates)

        result = self.client.domain_search(company_domain, job_titles=_HUNTER_JOB_TITLES_QUERY, limit=self.limit)
        if result.status != ProviderStatus.AVAILABLE:
            return ContactDiscoveryResult(status=result.status, candidates=[])  # not cached - retry allowed later

        emails = (result.data or {}).get("emails", []) if isinstance(result.data, dict) else []

        candidates: list[ContactCandidate] = []
        for entry in emails:
            sources = entry.get("sources") or []
            candidates.append(
                ContactCandidate(
                    company_domain=company_domain,
                    company_name=company_name,
                    first_name=entry.get("first_name"),
                    last_name=entry.get("last_name"),
                    job_title=entry.get("position"),
                    seniority=entry.get("seniority"),
                    decision_maker=entry.get("decision_maker"),
                    confidence=entry.get("confidence"),
                    source=self.NAME,
                    source_url=sources[0].get("uri") if sources else None,
                    email=entry.get("value"),
                    **_map_hunter_verification(entry.get("verification"), self.NAME),
                )
            )

        repository.set_cached(
            self.conn, self.NAME, company_domain,
            status=ProviderStatus.AVAILABLE.value,
            result=[_serialize_candidate(c) for c in candidates] if candidates else None,
        )
        return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=candidates)


class HunterEmailFinderProvider:
    """EmailFinderProvider — SECONDARY/fallback only (see
    leadgen/sourcing/email_discovery.py's find_email_for_contact(), which
    is the only intended caller: it never invokes this when an email is
    already known)."""

    NAME = "hunter_email_finder"

    def __init__(self, client: HunterClient, conn: sqlite3.Connection):
        self.client = client
        self.conn = conn

    def find_email(self, *, first_name: str, last_name: str, company_domain: str) -> EmailFinderResult:
        cache_key = f"{company_domain}:{first_name}:{last_name}".lower()
        cached = repository.get_cached(self.conn, self.NAME, cache_key)
        if cached is not None:
            candidate = _deserialize_candidate(cached.result) if cached.result else None
            return EmailFinderResult(status=ProviderStatus.AVAILABLE, candidate=candidate)

        result = self.client.email_finder(domain=company_domain, first_name=first_name, last_name=last_name)
        if result.status != ProviderStatus.AVAILABLE:
            return EmailFinderResult(status=result.status, candidate=None)  # not cached - retry allowed later

        data = result.data or {}
        email = data.get("email")
        candidate = None
        if email:
            candidate = ContactCandidate(
                company_domain=company_domain,
                first_name=data.get("first_name") or first_name,
                last_name=data.get("last_name") or last_name,
                job_title=data.get("position"),
                source=self.NAME,
                email=email,
                **_map_hunter_verification(data.get("verification"), self.NAME),
            )

        repository.set_cached(
            self.conn, self.NAME, cache_key,
            status=ProviderStatus.AVAILABLE.value,
            result=_serialize_candidate(candidate) if candidate else None,
        )
        return EmailFinderResult(status=ProviderStatus.AVAILABLE, candidate=candidate)


def refresh_hunter_quota_pools(
    conn: sqlite3.Connection,
    client: HunterClient,
    cost_policy: CostPolicyConfig,
    *,
    account_provider_name: str = "hunter_account",
    quota_account: str = "hunter",
    run_id: str | None = None,
) -> ProviderStatus:
    """The ONLY function in this codebase that calls Hunter's real
    GET /account and persists what it returns into
    leadgen/storage/repository.py's provider_quota_pools table
    (leadgen/common/quota_policy.py's pre-call gate is the reader). Never
    invoked automatically by the pipeline or on any schedule - a human/
    script performs this deliberately (e.g. before enabling
    hunter_domain_search/hunter_email_finder for a real run) per CLAUDE.md
    §31 "do not poll unnecessarily".

    Persists every pool name Hunter's own response actually contains,
    verbatim (e.g. "searches", "verifications", "credits") - never a
    hardcoded subset and never a guessed value for an incomplete entry -
    so this stays correct even if Hunter's account shape changes without a
    code update here. limit_value is derived as used + available exactly
    as Hunter's own response encodes it (a real plan total), not invented."""
    decision = evaluate_provider(account_provider_name, cost_policy)
    if not decision.allowed:
        errors_module.record_error(
            conn, stage="quota_refresh", error_type="blocked_by_cost_policy",
            provider=account_provider_name, message=decision.reason, retryable=False, run_id=run_id,
        )
        return ProviderStatus.BLOCKED_BY_COST_POLICY

    result = client.account()
    if result.status != ProviderStatus.AVAILABLE:
        errors_module.record_error(
            conn, stage="quota_refresh", error_type=result.status.value,
            provider=account_provider_name, retryable=result.status in RETRYABLE_STATUSES, run_id=run_id,
        )
        return result.status

    requests_data = (result.data or {}).get("requests") if isinstance(result.data, dict) else None
    for pool, info in (requests_data or {}).items():
        if not isinstance(info, dict):
            continue
        used, available = info.get("used"), info.get("available")
        if used is None or available is None:
            continue  # incomplete data for this pool - never persist a guess
        # 2026-10-23 real-response fix: Hunter's "available" is the PLAN
        # ALLOWANCE, not what is left - a real Free-plan response was
        # {"used": 50, "available": 50, "remaining": 0}. The old
        # used + available stored a 100 limit, so the quota gate saw 50
        # searches left and let 3,451 calls through for Hunter to refuse.
        # Prefer the explicit "remaining" when Hunter sends it.
        remaining = info.get("remaining")
        limit_value = int(used) + int(remaining) if remaining is not None else int(available)
        repository.set_quota_pool(
            conn, quota_account, pool,
            used=int(used), limit_value=limit_value, source="hunter_account_endpoint",
        )
    return ProviderStatus.AVAILABLE
