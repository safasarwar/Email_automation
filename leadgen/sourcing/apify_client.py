# Shared real Apify REST client (2026-09-18 "final production-completion
# pass" requirement). Confirmed real API contract via Apify's own published
# OpenAPI spec (https://docs.apify.com/api/openapi.json), not guessed:
#
#   POST https://api.apify.com/v2/acts/{actorId}/run-sync-get-dataset-items
#     ?maxItems=<N>&maxTotalChargeUsd=<usd>
#   Authorization: Bearer <APIFY_API_TOKEN>
#   Body: the Actor's own JSON input object.
#   Response: the run's dataset items directly, as a JSON array — no
#   separate poll-for-completion step needed (confirmed from the spec's own
#   description: "Runs a specific Actor and returns its dataset items").
#
# `actorId` uses Apify's own "username~actor-name" format for named public
# Actors (confirmed from the spec's own securitySchemes documentation).
#
# maxTotalChargeUsd IS THIS PROJECT'S PER-CALL HARD BUDGET GUARD (CLAUDE.md
# §12B / this task's §9): Apify's own server enforces this cap — the run is
# stopped/billing-limited server-side if it would exceed it, not merely a
# client-side estimate. Every real call this project ever makes MUST pass
# one; there is no code path that omits it (see run_actor_sync_get_dataset_items
# below — the parameter has no default, callers must supply a real, human-
# reviewed number).
#
# APPLICATION-LEVEL CUMULATIVE BUDGET (2026-09-19, this task's §9 "also
# enforce application-level protection so the system does not
# unintentionally spend the entire balance on one oversized run"):
# refresh_apify_budget_pool() below is the ONLY function that calls
# Apify's real GET /v2/users/me/limits (confirmed real response shape via
# an actual account check this session — free, read-only, not a paid
# Actor run) and persists the account's REAL monthly budget/usage into
# leadgen/storage/repository.py's existing provider_quota_pools table —
# the exact same mechanism (leadgen/common/quota_policy.py) already gates
# every Hunter call in this project, reused here rather than inventing a
# parallel system. Stored in whole US-cents (the existing quota_policy
# machinery uses integer used/limit values) as pool "monthly_usage_usd_x100"
# under account "apify". Never invoked automatically or on a schedule - a
# human/script performs this deliberately, exactly like
# leadgen/sourcing/providers.py's refresh_hunter_quota_pools.

from __future__ import annotations

import dataclasses
import sqlite3
from dataclasses import dataclass
from typing import Protocol

from leadgen import config as leadgen_config
from leadgen.campaigns.schema import CostPolicyConfig, RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.retry import RetryExhausted, call_with_retry, is_transient_network_error
from leadgen.storage import repository

BASE_URL = "https://api.apify.com/v2"

# config/cost_policy.yaml's complete, real set of provider_name entries
# that share the primary "apify" quota_account (2026-10-12 "use the other
# Apify account until the first one's limit resets"). If a new Apify-backed
# provider is ever added there, it must be added here too, or a fallback
# to the second account would leave that one provider still gated against
# the FIRST (exhausted) account's pool.
_APIFY_QUOTA_SHARING_PROVIDERS = (
    "apify_company_discovery",
    "apify_contact_discovery",
    "apify_domain_resolution",
    "apify_keyword_leads_finder",
)

PRIMARY_QUOTA_ACCOUNT = "apify"
FALLBACK_QUOTA_ACCOUNT = "apify_2"
# 2026-10-17 "cost-conscious $19/month paid Apify account" requirement -
# a THIRD, genuinely PAID account, offered only once BOTH of the above are
# confirmed exhausted and the account's own leadgen/common/
# apify_paid_budget.py circuit breaker / cost_policy authorization allow
# it. This string is a non-secret label only (CLAUDE.md §22) - it is never
# the actual account identity, which is config/cost_policy.yaml's
# apify_paid_budgets["token_3"].account_label (kept independently
# configurable so the two never need to be the same string).
THIRD_QUOTA_ACCOUNT = "apify_3"

# config/apify_actors.yaml's real, configured per-call budget cap for the
# two Actor calls that dominate real Apify spend here (company discovery,
# contact discovery) is max_total_charge_usd: 1.0 - i.e. a single real call
# can need up to 100 cents. quota_policy.DEFAULT_MIN_REMAINING (1 cent) is
# the GENERIC fallback used by evaluate_quota() when a caller doesn't know
# its own real per-call cost - using that same tiny default here would
# judge the primary account "not exhausted" whenever even 1 cent remains,
# even though every real call needing up to 100 cents would still be
# refused by the (unaffected, unchanged) real per-call quota gate. This
# selector's OWN threshold is deliberately the realistic $1.00/call figure,
# not the generic default, so "should we switch accounts" tracks "can the
# primary account still realistically serve a normal call" - confirmed
# against the real 2026-10-12 audit finding (apify_contact_discovery:
# quota_insufficient while the pool still showed single-digit dollars/cents
# remaining).
_TYPICAL_CALL_COST_CENTS = 100


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: list[dict] | dict | None


class HttpTransport(Protocol):
    def request(self, method: str, url: str, *, headers: dict, params: dict, json_body: dict) -> HttpResponse: ...


class RequestsHttpTransport:
    """The one real implementation. Used only by real integration/wiring
    code, never imported by tests (same convention as every other real
    *HttpTransport in this project).

    2026-09-07 fix ("resolve the two remaining provider blockers" task):
    Apify's OWN documented behavior for run-sync-get-dataset-items
    (https://docs.apify.com/api/v2/act-run-sync-get-dataset-items-post) is
    "If the Actor run exceeds 300 seconds, the HTTP response will return
    the 408 status code" — i.e. Apify itself may legitimately hold the
    connection open for up to 300s before answering. The previous default
    here (120.0) was LESS than that documented ceiling, so a real,
    perfectly legitimate (if slow) actor run could be abandoned by OUR
    OWN client with a local timeout exception before Apify ever got the
    chance to return its real 408 (or a real success). 310.0 is Apify's
    documented 300s ceiling plus a small margin for network/response
    overhead — still a real, bounded timeout, never unlimited."""

    def __init__(self, timeout_seconds: float = 310.0):
        self.timeout_seconds = timeout_seconds

    def request(self, method: str, url: str, *, headers: dict, params: dict, json_body: dict) -> HttpResponse:
        import requests  # local import: keeps this the ONLY place in the
        # module that actually needs the real HTTP library.

        resp = requests.request(
            method, url, headers=headers, params=params, json=json_body, timeout=self.timeout_seconds,
        )
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body)


class ApifyClient:
    """Thin wrapper — one method, one real endpoint. Never invents a
    polling/async flow (run-sync-get-dataset-items is a single synchronous
    call per Apify's own documented contract).

    2026-09-07 fix ("resolve the two remaining provider blockers" task):
    every OTHER real HTTP-backed provider in this project (HunterClient.
    _call(), Overture's PyArrowOverturePlacesTransport) already wraps its
    real network call in a bounded retry for genuinely transient network
    exceptions before giving up - this class previously did not, so a
    single connection reset/timeout during Apify's real (documented, up to
    ~300s) actor run would fail the call outright with no retry at all.
    `retry_config` mirrors HunterClient's own default (2 attempts) - bounded,
    never indefinite, and only retries a raw transport EXCEPTION
    (is_transient_network_error), never a real HTTP status code Apify
    itself returned (that classification, e.g. 408/5xx -> UNAVAILABLE,
    happens one layer up in apify_company_discovery.py/
    apify_contact_discovery.py/apify_domain_resolution.py, unretried here,
    exactly like Hunter's own classify_http_status step)."""

    def __init__(self, api_token: str, transport: HttpTransport, retry_config: RetryConfig | None = None):
        self.api_token = api_token
        self.transport = transport
        self.retry_config = retry_config or RetryConfig(max_attempts=2, base_delay_seconds=2, max_delay_seconds=10)

    def run_actor_sync_get_dataset_items(
        self, actor_id: str, actor_input: dict, *, max_items: int, max_total_charge_usd: float,
    ) -> HttpResponse:
        url = f"{BASE_URL}/acts/{actor_id}/run-sync-get-dataset-items"
        try:
            return call_with_retry(
                lambda: self.transport.request(
                    "POST", url,
                    headers={"Authorization": f"Bearer {self.api_token}", "Content-Type": "application/json"},
                    params={"maxItems": max_items, "maxTotalChargeUsd": max_total_charge_usd},
                    json_body=actor_input,
                ),
                retry_config=self.retry_config,
                is_retryable=is_transient_network_error,
            )
        except RetryExhausted as exc:
            raise exc.last_exception from exc

    def list_actor_runs(self, *, offset: int = 0, limit: int = 100) -> HttpResponse:
        """GET /v2/actor-runs (newest first) - free, read-only list of THIS
        account's runs. Each item carries its own real usageTotalUsd
        (confirmed by a real read 2026-10-26), which is what
        leadgen/common/apify_cost_reconciliation.py records as a ledger
        row's actual cost."""
        try:
            return call_with_retry(
                lambda: self.transport.request(
                    "GET", f"{BASE_URL}/actor-runs",
                    headers={"Authorization": f"Bearer {self.api_token}"},
                    params={"desc": 1, "offset": int(offset), "limit": int(limit)}, json_body=None,
                ),
                retry_config=self.retry_config,
                is_retryable=is_transient_network_error,
            )
        except RetryExhausted as exc:
            raise exc.last_exception from exc

    def get_actor_run(self, run_id: str) -> HttpResponse:
        """GET /v2/actor-runs/<id> - free, read-only. Unlike the list, the
        detail carries finishedAt plus chargedEventCounts and
        accountedChargedEventCounts (confirmed by a real read 2026-10-28),
        which leadgen/common/apify_cost_reconciliation.py uses to tell a
        settled cost from one read too early."""
        try:
            return call_with_retry(
                lambda: self.transport.request(
                    "GET", f"{BASE_URL}/actor-runs/{run_id}",
                    headers={"Authorization": f"Bearer {self.api_token}"}, params={}, json_body=None,
                ),
                retry_config=self.retry_config,
                is_retryable=is_transient_network_error,
            )
        except RetryExhausted as exc:
            raise exc.last_exception from exc

    def account_limits(self) -> HttpResponse:
        """GET /v2/users/me/limits - free, read-only account usage/limits
        check (confirmed real response shape via an actual account check
        this session: {"data": {"limits": {"maxMonthlyUsageUsd": ...},
        "current": {"monthlyUsageUsd": ...}, ...}}).

        2026-09-29 real production fix: this used to call the transport
        directly with no retry and no exception handling at all - unlike
        run_actor_sync_get_dataset_items() above, which already retries a
        transient transport failure. A real DNS outage during the scheduled
        08:00 run (machine waking with no network yet - the same class of
        incident fixed 2026-09-21 for the Sheets exporter and the
        verification chain) raised an uncaught NameResolutionError here and
        crashed the ENTIRE sourcing script before it ever reached the
        keyword pass or the location walk - a much larger blast radius than
        the one free budget check this call is (CLAUDE.md §8: a transient
        network failure must never crash the whole run). Now retried with
        the same bounded backoff as every other real call in this project."""
        try:
            return call_with_retry(
                lambda: self.transport.request(
                    "GET", f"{BASE_URL}/users/me/limits",
                    headers={"Authorization": f"Bearer {self.api_token}"}, params={}, json_body=None,
                ),
                retry_config=self.retry_config,
                is_retryable=is_transient_network_error,
            )
        except RetryExhausted as exc:
            raise exc.last_exception from exc


def refresh_apify_budget_pool(
    conn: sqlite3.Connection, client: ApifyClient, *, quota_account: str = "apify", quota_pool: str = "monthly_usage_usd_x100",
) -> ProviderStatus:
    """The ONLY function in this codebase that calls Apify's real account
    usage endpoint and persists it - see module docstring. Never invoked
    automatically by the pipeline or on any schedule.

    2026-09-29 real production fix: a persistent outage (all of
    account_limits()'s own retries exhausted) used to propagate an uncaught
    OSError out of this "free, read-only" check and crash every caller's
    entire script - every real call site in this project treats this
    function as safe to call without its own try/except. Same outcome as an
    already-handled non-200 response (ProviderStatus.UNAVAILABLE, the
    tracked quota pool simply stays at its last-known value) - never a
    crash, per CLAUDE.md §8 "a provider running out of credits/being
    unreachable must NOT corrupt the pipeline"."""
    try:
        response = client.account_limits()
    except OSError:
        return ProviderStatus.UNAVAILABLE
    if response.status_code != 200:
        return ProviderStatus.UNAVAILABLE

    body = response.json_body if isinstance(response.json_body, dict) else {}
    data = body.get("data") or {}
    limits = data.get("limits") or {}
    current = data.get("current") or {}
    max_usd = limits.get("maxMonthlyUsageUsd")
    used_usd = current.get("monthlyUsageUsd")
    if max_usd is None or used_usd is None:
        return ProviderStatus.UNAVAILABLE  # incomplete data - never persist a guess

    repository.set_quota_pool(
        conn, quota_account, quota_pool,
        used=round(used_usd * 100), limit_value=round(max_usd * 100), source="apify_account_endpoint",
    )
    return ProviderStatus.AVAILABLE


@dataclass(frozen=True)
class ApifyAccountSelection:
    """api_token is the real token to build a real ApifyClient from (None
    means nothing usable is configured — every real caller already treats
    that exactly like "Apify not configured" today, no new handling
    needed). quota_account is which leadgen/storage/repository.py
    provider_quota_pools account this call's usage must be read/recorded
    against — it is ALWAYS PRIMARY_QUOTA_ACCOUNT ("apify") unless the
    secondary account (api_token_2) was actually selected, in which case it
    is FALLBACK_QUOTA_ACCOUNT ("apify_2") — never conflated with the
    primary account's separate real dollar budget. cost_policy is the
    caller's own CostPolicyConfig, returned UNCHANGED when using the
    primary account, or with every entry in _APIFY_QUOTA_SHARING_PROVIDERS
    pointed at FALLBACK_QUOTA_ACCOUNT when using the secondary one — so the
    EXISTING, unmodified evaluate_provider_quota() call every Apify adapter
    already makes automatically checks the correct account's real quota,
    with no change needed in any adapter."""

    api_token: str | None
    quota_account: str
    cost_policy: CostPolicyConfig


def _with_quota_account(cost_policy: CostPolicyConfig, quota_account: str) -> CostPolicyConfig:
    providers = dict(cost_policy.providers)
    for name in _APIFY_QUOTA_SHARING_PROVIDERS:
        provider = providers.get(name)
        if provider is not None:
            providers[name] = dataclasses.replace(provider, quota_account=quota_account)
    return dataclasses.replace(cost_policy, providers=providers)


def _confirmed_exhausted(conn: sqlite3.Connection, quota_account: str, min_remaining: int) -> bool:
    observation = repository.get_quota_pool(conn, quota_account, "monthly_usage_usd_x100")
    return observation is not None and (observation.limit_value - observation.used) < min_remaining


def _third_account_usable(conn: sqlite3.Connection, cost_policy: CostPolicyConfig, apify_paid_budget_key: str) -> bool:
    """2026-10-17: a LIGHTWEIGHT "is it even worth offering this account at
    all" check — never the full per-call circuit breaker (leadgen/common/
    apify_paid_budget.py authorize_and_reserve(), which must still run,
    with the SPECIFIC call's real estimated cost, immediately before the
    actual paid Apify call — this function has no such figure to check).
    Requires the account's own synthetic cost_policy gate to be explicitly
    human-authorized (paid_usage_authorized: true — never set by this or
    any other code path, CLAUDE.md §12B) AND its budget definition to be
    present and enabled. Imported locally to avoid a module-level
    dependency cycle (leadgen/common/apify_paid_budget.py itself imports
    from leadgen/sourcing/apify_company_discovery.py)."""
    from leadgen.common.cost_policy import evaluate_provider

    budget = cost_policy.apify_paid_budgets.get(apify_paid_budget_key)
    if budget is None or not budget.enabled:
        return False
    decision = evaluate_provider("apify_token3_paid_discovery", cost_policy)
    return decision.allowed


def select_apify_account(
    conn: sqlite3.Connection, cost_policy: CostPolicyConfig, *, min_remaining: int = _TYPICAL_CALL_COST_CENTS,
    apify_paid_budget_key: str = "token_3",
) -> ApifyAccountSelection:
    """2026-10-12 "use the other Apify account until the first one's limit
    resets" (explicit, human-requested), extended 2026-10-17 to a THIRD,
    genuinely PAID account. Prefers APIFY_API_TOKEN_1 (the primary
    account) for as long as its tracked real quota pool
    (provider_quota_pools, account "apify") is not CONFIRMED exhausted —
    "confirmed" meaning an actual prior real observation
    (refresh_apify_budget_pool()) showed fewer than `min_remaining` cents
    left; a never-yet-observed pool is NOT treated as exhausted here (the
    existing evaluate_provider_quota() gate already fails closed on an
    unknown pool on its own, at the real call site — this function's job
    is only choosing which CREDENTIAL to hand to the client, never
    duplicating that gate's own decision).

    Falls back to APIFY_API_TOKEN_2 (a genuinely separate Apify account,
    its own real monthly budget) once the primary is confirmed exhausted —
    and only if a second token is actually configured AND that second
    account is not ALSO confirmed exhausted (2026-10-17 fix: previously
    this account was returned unconditionally once the primary was
    exhausted, with no check of its own state — harmless when there were
    only two accounts, since the real per-call quota gate still refused
    every call against it regardless, but it would have incorrectly
    skipped the third account below even once the second was also
    genuinely exhausted).

    Falls back further to APIFY_API_TOKEN_3 (2026-10-17, a genuinely PAID
    account - see leadgen/common/apify_paid_budget.py) only once BOTH
    accounts 1 and 2 are confirmed exhausted (or account 2 is not
    configured at all), a third token is actually configured, AND that
    account's own cost_policy authorization + budget definition are both
    present (_third_account_usable()) — this function never authorizes
    paid usage itself; it only recognizes that a human already has.
    Selecting this account does NOT by itself permit any real call — the
    caller MUST still pass every real Apify call through
    apify_paid_budget.authorize_and_reserve() (e.g. via
    BudgetGuardedApifyRunner) immediately before spending anything; that
    is the actual circuit breaker, checked with the SPECIFIC call's real
    cost, which this function cannot know.

    Never silently invents or authorizes any fallback account beyond what
    is actually configured, never raises paid_usage_authorized, never
    touches config/cost_policy.yaml on disk — the returned cost_policy is
    an in-memory copy, scoped to the one caller that uses it.

    If every fallback is exhausted/unusable, still returns the primary
    token/account unchanged (exactly today's existing behavior without
    this function at all) — the real quota gate correctly refuses every
    call against it; this function never returns None merely because a
    pool looks low, only when truly nothing is configured."""
    token_1 = leadgen_config.apify_api_token_1()
    token_2 = leadgen_config.apify_api_token_2()
    token_3 = leadgen_config.apify_api_token_3()

    primary_confirmed_exhausted = _confirmed_exhausted(conn, PRIMARY_QUOTA_ACCOUNT, min_remaining)

    if token_1 and not primary_confirmed_exhausted:
        return ApifyAccountSelection(api_token=token_1, quota_account=PRIMARY_QUOTA_ACCOUNT, cost_policy=cost_policy)

    secondary_confirmed_exhausted = _confirmed_exhausted(conn, FALLBACK_QUOTA_ACCOUNT, min_remaining)

    if token_2 and not secondary_confirmed_exhausted:
        return ApifyAccountSelection(
            api_token=token_2, quota_account=FALLBACK_QUOTA_ACCOUNT,
            cost_policy=_with_quota_account(cost_policy, FALLBACK_QUOTA_ACCOUNT),
        )

    if token_3 and _third_account_usable(conn, cost_policy, apify_paid_budget_key):
        return ApifyAccountSelection(
            api_token=token_3, quota_account=THIRD_QUOTA_ACCOUNT,
            cost_policy=_with_quota_account(cost_policy, THIRD_QUOTA_ACCOUNT),
        )

    if token_2:
        return ApifyAccountSelection(
            api_token=token_2, quota_account=FALLBACK_QUOTA_ACCOUNT,
            cost_policy=_with_quota_account(cost_policy, FALLBACK_QUOTA_ACCOUNT),
        )

    return ApifyAccountSelection(api_token=token_1, quota_account=PRIMARY_QUOTA_ACCOUNT, cost_policy=cost_policy)
