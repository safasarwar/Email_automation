"""Real tests for leadgen/sourcing/apify_client.py's ApifyClient
(2026-09-07 "resolve the two remaining provider blockers" task) — this
class had NO dedicated test file before this task, despite already being
the one real HTTP entry point every Apify call in the project goes through.

Covers the two real fixes made this task:
  - run_actor_sync_get_dataset_items() now wraps its real network call in
    the SAME bounded retry-on-transient-exception convention every other
    real transport in this project already uses (HunterClient._call(),
    PyArrowOverturePlacesTransport.fetch_rows()) - previously it had none.
  - RequestsHttpTransport's default timeout was raised from 120.0 to 310.0
    to accommodate Apify's own documented "run may take up to 300 seconds
    before a 408" behavior.

No real HTTP call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import ApifyPaidBudgetConfig, CostPolicyConfig, CostPolicyProvider, RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.retry import RetryExhausted
from leadgen.sourcing.apify_client import (
    ApifyClient,
    HttpResponse,
    RequestsHttpTransport,
    THIRD_QUOTA_ACCOUNT,
    refresh_apify_budget_pool,
    select_apify_account,
)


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
        response = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        return response


def _no_sleep_retry_config(max_attempts=2) -> RetryConfig:
    return RetryConfig(max_attempts=max_attempts, base_delay_seconds=0, max_delay_seconds=0)


def test_default_timeout_accommodates_apifys_documented_300_second_ceiling():
    """https://docs.apify.com/api/v2/act-run-sync-get-dataset-items-post :
    'If the Actor run exceeds 300 seconds, the HTTP response will return
    the 408 status code.' Our own client timeout must be >= that, or we'd
    abandon a real, legitimate, still-running actor call before Apify
    itself ever gets to answer."""
    transport = RequestsHttpTransport()
    assert transport.timeout_seconds >= 300.0


def test_successful_first_attempt_makes_exactly_one_call():
    transport = _FakeTransport(responses=[HttpResponse(status_code=201, json_body=[{"a": 1}])])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config())

    response = client.run_actor_sync_get_dataset_items("some~actor", {}, max_items=1, max_total_charge_usd=1.0)

    assert response.status_code == 201
    assert transport.calls == 1  # no retry needed - never retries a real success


def test_transient_network_exception_is_retried_then_succeeds():
    transport = _FakeTransport(raises_then_responses=[
        ConnectionError("reset"), HttpResponse(status_code=201, json_body=[]),
    ])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))

    response = client.run_actor_sync_get_dataset_items("some~actor", {}, max_items=1, max_total_charge_usd=1.0)

    assert response.status_code == 201
    assert transport.calls == 2  # one real retry, then success


def test_retry_is_bounded_never_unlimited():
    transport = _FakeTransport(raises_then_responses=[
        ConnectionError("reset"), ConnectionError("reset"), ConnectionError("reset"),
    ])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))

    import pytest

    with pytest.raises(OSError):
        client.run_actor_sync_get_dataset_items("some~actor", {}, max_items=1, max_total_charge_usd=1.0)

    assert transport.calls == 2  # exactly max_attempts - never more, never "hammered"


def test_retry_exhausted_unwraps_to_a_plain_os_error_not_the_internal_wrapper():
    """Callers up the stack (apify_company_discovery.py/apify_contact_
    discovery.py) catch `except OSError:` specifically - the internal
    RetryExhausted wrapper must never leak past this client, or every
    caller's existing exception handling would silently stop working."""
    transport = _FakeTransport(raises_then_responses=[TimeoutError("timed out"), TimeoutError("timed out")])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))

    import pytest

    with pytest.raises(OSError) as exc_info:
        client.run_actor_sync_get_dataset_items("some~actor", {}, max_items=1, max_total_charge_usd=1.0)

    assert not isinstance(exc_info.value, RetryExhausted)


def test_a_real_http_error_response_status_code_is_never_retried_only_returned():
    """Mirrors HunterClient._call()'s own convention: a real HTTP response
    (even an error status like 408/500) is NOT a transport exception, so
    it is returned as-is for the caller's OWN status classification
    (_classify_status in apify_company_discovery.py etc.) to handle -
    never retried here, never silently converted to a different status."""
    transport = _FakeTransport(responses=[HttpResponse(status_code=408, json_body=None)])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))

    response = client.run_actor_sync_get_dataset_items("some~actor", {}, max_items=1, max_total_charge_usd=1.0)

    assert response.status_code == 408
    assert transport.calls == 1  # a real response is never retried, regardless of its status code


def test_non_retryable_exception_propagates_immediately_no_retry_attempted():
    class _PermanentError(ValueError):
        pass

    transport = _FakeTransport(raises_then_responses=[_PermanentError("bad input")])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))

    import pytest

    with pytest.raises(ValueError):
        client.run_actor_sync_get_dataset_items("some~actor", {}, max_items=1, max_total_charge_usd=1.0)

    assert transport.calls == 1  # not retried - is_transient_network_error correctly says no


# --- 2026-09-29: account_limits() / refresh_apify_budget_pool() must never
# crash a caller - real production incident: a DNS outage during the
# scheduled sourcing run raised an uncaught NameResolutionError out of this
# "free, read-only" check and crashed the entire script before the keyword
# pass or location walk ever ran, even though every real caller treats this
# as safe to call with no try/except of its own.


def _db(tmp_path):
    from leadgen.storage.db import connect, init_db

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_account_limits_retries_a_transient_network_exception_then_succeeds():
    ok = HttpResponse(200, {"data": {"limits": {"maxMonthlyUsageUsd": 10}, "current": {"monthlyUsageUsd": 4}}})
    transport = _FakeTransport(raises_then_responses=[ConnectionError("dns blip"), ok])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))

    response = client.account_limits()

    assert response.status_code == 200
    assert transport.calls == 2  # one real retry, then success


def test_account_limits_exhausted_retries_raise_a_plain_os_error():
    transport = _FakeTransport(raises_then_responses=[TimeoutError("timed out"), TimeoutError("timed out")])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))

    import pytest

    with pytest.raises(OSError) as exc_info:
        client.account_limits()

    assert not isinstance(exc_info.value, RetryExhausted)


def test_refresh_apify_budget_pool_survives_a_persistent_network_outage(tmp_path):
    """The real 2026-09-29 incident, reproduced: every retry inside
    account_limits() is exhausted (a real, persistent DNS/network outage,
    not a one-off blip) - refresh_apify_budget_pool() must still return a
    clean ProviderStatus, never let the OSError escape and crash the
    caller's whole script."""
    transport = _FakeTransport(raises_then_responses=[
        ConnectionError("no network"), ConnectionError("no network"),
    ])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))
    conn = _db(tmp_path)
    try:
        status = refresh_apify_budget_pool(conn, client)
        assert status == ProviderStatus.UNAVAILABLE
    finally:
        conn.close()


def test_refresh_apify_budget_pool_leaves_the_tracked_pool_untouched_on_outage(tmp_path):
    """A stale-but-real last-known quota figure must survive an outage
    unchanged - never silently reset/cleared just because this refresh
    itself failed (CLAUDE.md §8: a provider being unreachable must not
    corrupt pipeline state)."""
    from leadgen.storage import repository

    transport = _FakeTransport(raises_then_responses=[ConnectionError("no network"), ConnectionError("no network")])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=250, limit_value=500, source="test")
        refresh_apify_budget_pool(conn, client)
        row = conn.execute(
            "SELECT used, limit_value FROM provider_quota_pools WHERE provider_key='apify' AND pool='monthly_usage_usd_x100'"
        ).fetchone()
        assert (row[0], row[1]) == (250, 500)
    finally:
        conn.close()


def test_refresh_apify_budget_pool_still_works_normally_on_a_real_success(tmp_path):
    ok = HttpResponse(200, {"data": {"limits": {"maxMonthlyUsageUsd": 10.0}, "current": {"monthlyUsageUsd": 4.5}}})
    transport = _FakeTransport(responses=[ok])
    client = ApifyClient("token", transport, retry_config=_no_sleep_retry_config(max_attempts=2))
    conn = _db(tmp_path)
    try:
        status = refresh_apify_budget_pool(conn, client)
        assert status == ProviderStatus.AVAILABLE
        row = conn.execute(
            "SELECT used, limit_value FROM provider_quota_pools WHERE provider_key='apify' AND pool='monthly_usage_usd_x100'"
        ).fetchone()
        assert (row[0], row[1]) == (450, 1000)
    finally:
        conn.close()


# =========================================================================
# select_apify_account() (2026-10-12) — "use the other Apify account until
# the first one's limit resets" (explicit, human-requested).
# =========================================================================


def _cost_policy_with_apify_entries() -> CostPolicyConfig:
    apify_provider = CostPolicyProvider(
        enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
        quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
    )
    other_provider = CostPolicyProvider(
        enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
    )
    return CostPolicyConfig(providers={
        "apify_company_discovery": apify_provider,
        "apify_contact_discovery": apify_provider,
        "apify_domain_resolution": apify_provider,
        "apify_keyword_leads_finder": apify_provider,
        "hunter_discover": other_provider,  # unrelated entry - must never be touched
    })


def test_selects_the_primary_account_when_its_pool_has_never_been_observed(tmp_path, monkeypatch):
    """Never-yet-observed is NOT the same as confirmed-exhausted - the
    existing evaluate_provider_quota() gate already fails closed on an
    unknown pool on its own; this function must not duplicate/pre-empt
    that by assuming exhaustion merely because nothing has been observed
    yet."""
    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    conn = _db(tmp_path)
    try:
        cost_policy = _cost_policy_with_apify_entries()
        selection = select_apify_account(conn, cost_policy)

        assert selection.api_token == "token_one"
        assert selection.quota_account == "apify"
        assert selection.cost_policy is cost_policy  # unchanged, no copy needed
    finally:
        conn.close()


def test_selects_the_primary_account_when_it_still_has_remaining_quota(tmp_path, monkeypatch):
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=100, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_apify_entries())

        assert selection.api_token == "token_one"
        assert selection.quota_account == "apify"
    finally:
        conn.close()


def test_falls_back_to_the_secondary_account_once_the_primary_is_confirmed_exhausted(tmp_path, monkeypatch):
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        cost_policy = _cost_policy_with_apify_entries()
        selection = select_apify_account(conn, cost_policy)

        assert selection.api_token == "token_two"
        assert selection.quota_account == "apify_2"
        for name in ("apify_company_discovery", "apify_contact_discovery", "apify_domain_resolution", "apify_keyword_leads_finder"):
            assert selection.cost_policy.providers[name].quota_account == "apify_2"
        # Unrelated entries (fields other than quota_account, and
        # unrelated providers entirely) must be byte-for-byte unchanged.
        assert selection.cost_policy.providers["apify_contact_discovery"].cost_tier == "free_budget"
        assert selection.cost_policy.providers["hunter_discover"] is cost_policy.providers["hunter_discover"]
    finally:
        conn.close()


def test_stays_on_the_primary_account_when_exhausted_by_exactly_min_remaining(tmp_path, monkeypatch):
    """remaining < min_remaining is the exhaustion test - exactly
    min_remaining left must still count as usable, not exhausted."""
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=499, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_apify_entries(), min_remaining=1)

        assert selection.api_token == "token_one"
        assert selection.quota_account == "apify"
    finally:
        conn.close()


def test_falls_back_to_the_primary_token_when_exhausted_and_no_secondary_configured(tmp_path, monkeypatch):
    """No second account to fall back to - returns the primary token
    unchanged (exactly today's behavior without this function at all);
    the real quota gate still correctly refuses every call against it."""
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: None)
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        cost_policy = _cost_policy_with_apify_entries()
        selection = select_apify_account(conn, cost_policy)

        assert selection.api_token == "token_one"
        assert selection.quota_account == "apify"
        assert selection.cost_policy is cost_policy
    finally:
        conn.close()


def test_returns_none_when_neither_token_is_configured(tmp_path, monkeypatch):
    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: None)
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: None)
    conn = _db(tmp_path)
    try:
        selection = select_apify_account(conn, _cost_policy_with_apify_entries())

        assert selection.api_token is None
    finally:
        conn.close()


def test_never_sets_paid_usage_authorized_or_touches_enabled_approved(tmp_path, monkeypatch):
    """CLAUDE.md §12B: this function must never grant any provider
    approval of its own - only ever repoints quota_account."""
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_apify_entries())

        provider = selection.cost_policy.providers["apify_contact_discovery"]
        assert provider.paid_usage_authorized is False
        assert provider.enabled is True
        assert provider.approved is True
    finally:
        conn.close()


# =========================================================================
# 2026-10-17 "cost-conscious $19/month paid Apify account" requirement -
# the THIRD fallback tier (APIFY_API_TOKEN_3), offered only once BOTH
# accounts 1 and 2 are confirmed exhausted and the account's own
# cost_policy authorization + budget definition are both present.
# =========================================================================


def _cost_policy_with_third_account(*, authorized: bool, budget_enabled: bool = True) -> CostPolicyConfig:
    cost_policy = _cost_policy_with_apify_entries()
    providers = dict(cost_policy.providers)
    providers["apify_token3_paid_discovery"] = CostPolicyProvider(
        enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=authorized,
    )
    budget = ApifyPaidBudgetConfig(
        account_label="apify_token_3", enabled=budget_enabled, period_start_date="2026-10-01",
        period_length_days=30, monthly_budget_usd=19.0, reserve_usd=4.0,
        max_spend_per_actor_run_usd=0.25, max_spend_per_workflow_run_usd=0.75,
        daily_spend_limit_usd=1.0, max_actor_runs_per_workflow=5,
    )
    return CostPolicyConfig(providers=providers, apify_paid_budgets={"token_3": budget})


def test_falls_back_to_the_third_account_once_both_others_are_confirmed_exhausted(tmp_path, monkeypatch):
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: "token_three")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        cost_policy = _cost_policy_with_third_account(authorized=True)
        selection = select_apify_account(conn, cost_policy)

        assert selection.api_token == "token_three"
        assert selection.quota_account == THIRD_QUOTA_ACCOUNT
        for name in ("apify_company_discovery", "apify_contact_discovery", "apify_domain_resolution", "apify_keyword_leads_finder"):
            assert selection.cost_policy.providers[name].quota_account == THIRD_QUOTA_ACCOUNT
    finally:
        conn.close()


def test_never_offers_the_third_account_when_paid_usage_not_authorized(tmp_path, monkeypatch):
    """CLAUDE.md §12B: a human must explicitly authorize this account
    (cost_policy.yaml paid_usage_authorized: true) - this function never
    does so itself, and must not offer the account merely because a token
    and a budget definition both exist."""
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: "token_three")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_third_account(authorized=False))

        assert selection.api_token == "token_two"  # falls through to the existing final fallback
        assert selection.quota_account == "apify_2"
    finally:
        conn.close()


def test_never_offers_the_third_account_when_its_budget_definition_is_disabled(tmp_path, monkeypatch):
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: "token_three")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_third_account(authorized=True, budget_enabled=False))

        assert selection.api_token == "token_two"
    finally:
        conn.close()


def test_never_offers_the_third_account_when_no_budget_definition_exists(tmp_path, monkeypatch):
    """A third token configured with no apify_paid_budgets entry at all
    (e.g. a human only set up the .env var, not the config yet) must never
    be offered - this is a structural "not configured" case, same as a
    missing token."""
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: "token_three")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_apify_entries())  # no apify_token3_* entry, no budget

        assert selection.api_token == "token_two"
    finally:
        conn.close()


def test_never_offers_the_third_account_while_the_secondary_still_has_room(tmp_path, monkeypatch):
    """Explicit requirement: use the third account ONLY when accounts 1
    AND 2 are both exhausted - never skip ahead of a still-usable
    account."""
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: "token_three")
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=100, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_third_account(authorized=True))

        assert selection.api_token == "token_two"
        assert selection.quota_account == "apify_2"
    finally:
        conn.close()


def test_falls_back_to_the_third_account_when_the_secondary_is_not_configured_at_all(tmp_path, monkeypatch):
    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: None)
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: "token_three")
    conn = _db(tmp_path)
    try:
        repository_module = __import__("leadgen.storage.repository", fromlist=["set_quota_pool"])
        repository_module.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_third_account(authorized=True))

        assert selection.api_token == "token_three"
        assert selection.quota_account == THIRD_QUOTA_ACCOUNT
    finally:
        conn.close()


def test_falls_back_to_secondary_when_third_token_not_configured_even_if_authorized(tmp_path, monkeypatch):
    """Authorization alone is not enough - APIFY_API_TOKEN_3 must actually
    be configured (this task: "if the token is missing or invalid, stop
    and report the issue without attempting paid actor runs" - here that
    means simply never selecting it, exactly like a missing token 2)."""
    from leadgen.storage import repository

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "token_one")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "token_two")
    monkeypatch.setattr("leadgen.config.apify_api_token_3", lambda: None)
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        repository.set_quota_pool(conn, "apify_2", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        selection = select_apify_account(conn, _cost_policy_with_third_account(authorized=True))

        assert selection.api_token == "token_two"  # final fallback - the real quota gate still refuses it
    finally:
        conn.close()


# =========================================================================
# 2026-10-12 real production bug fix: scripts/run_location_sourcing_cycle.py's
# _run_deficit_mode()/_run_broad_mode() each called select_apify_account()
# and reassigned cost_policy only WITHIN other helper functions' own local
# scope (_build_location_source_adapter_factory / _run_keyword_leads_
# finder_pass) - that swap never propagated to the SAME function's own
# `cost_policy` variable, which is what actually gets threaded into
# run_campaign_deficit_driven_sourcing_cycle()/run_bounded_location_
# sourcing_cycle() -> run_pipeline() -> contact_discovery.py's
# evaluate_provider_quota() for "apify_contact_discovery". Real symptom:
# company discovery correctly switched to the fallback account while
# contact discovery kept failing with quota_insufficient against the
# PRIMARY account's stale, already-exhausted figures. Fixed by resolving
# the swap ONCE, early, in both _run_deficit_mode() and _run_broad_mode()
# themselves.
# =========================================================================


def _minimal_campaign(campaign_id="camp-05"):
    from leadgen.campaigns.schema import ICPRules, TemplateIds
    from leadgen.campaigns.schema import Campaign

    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain="example.com",
        google_sheet_id="sheet-1", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@example.com"], icp_rules=ICPRules(), minimum_score=60, exclusions=[],
        template_ids=TemplateIds(),
    )


def _load_script_module(filename: str):
    import importlib.util
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    path = repo_root / "scripts" / filename
    spec = importlib.util.spec_from_file_location(f"_{filename}_apify_propagation_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_deficit_mode_propagates_the_apify_account_swap_to_the_sourcing_cycle_call(tmp_path, monkeypatch):
    from argparse import Namespace

    from leadgen.storage import repository
    from leadgen.storage.db import connect, init_db

    monkeypatch.setattr("leadgen.config.apify_api_token_1", lambda: "primary-token")
    monkeypatch.setattr("leadgen.config.apify_api_token_2", lambda: "secondary-token")

    module = _load_script_module("run_location_sourcing_cycle.py")

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_minimal_campaign("camp-05")]
        repository.sync_campaigns(conn, campaigns)
        # Primary account confirmed exhausted - the exact real-world condition.
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")

        cost_policy = _cost_policy_with_apify_entries()

        # Short-circuit everything downstream of the propagation point we
        # are actually testing - this test is about WHICH cost_policy
        # reaches run_campaign_deficit_driven_sourcing_cycle(), not about
        # exercising the real sourcing/verification/export machinery.
        captured = {}

        def _fake_keyword_pass(*args, **kwargs):
            return None

        def _fake_factory_builder(*args, **kwargs):
            return lambda location: None

        class _FakeResult:
            status = "bounded_stop"
            locations_visited = []
            units = []
            run_ids = []

        def _fake_cycle(*args, **kwargs):
            captured["cost_policy"] = kwargs.get("cost_policy")
            return _FakeResult()

        def _fake_verification_provider(conn, cost_policy, verification_mode="provider_chain", budget_workflow_run_id=None):
            return "no_real_verification_provider_configured", None, {}

        monkeypatch.setattr(module, "_run_keyword_leads_finder_pass", _fake_keyword_pass)
        monkeypatch.setattr(module, "_build_location_source_adapter_factory", _fake_factory_builder)
        monkeypatch.setattr(module, "run_campaign_deficit_driven_sourcing_cycle", _fake_cycle)
        monkeypatch.setattr(module, "_build_verification_provider", _fake_verification_provider)
        monkeypatch.setattr(module, "GoogleSheetsWriter", lambda *a, **k: object())
        monkeypatch.setattr(
            module.target_tracking, "compute_all_campaign_replenishment_statuses", lambda *a, **k: {}
        )

        args = Namespace(
            dry_run=False, live=True, mode="deficit", max_units_total=1, max_locations=1,
            campaigns="camp-05", max_industries=None, confirm_location=None, max_companies_per_industry=None,
        )

        from leadgen.campaigns.schema import PipelineConfig, RetryConfig, MailboxDistributionEntry

        pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
            dry_run_default=False,
        )

        from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig

        location_config = LocationCoverageConfig(
            country="United States", starting_state="CA", states=[StateCoverageConfig(state="CA", cities=["Los Angeles"])],
        )

        module._run_deficit_mode(
            args, conn, campaigns, pipeline_config, cost_policy, None, location_config,
            {}, {}, {}, {}, None, None,
        )

        assert "cost_policy" in captured, "run_campaign_deficit_driven_sourcing_cycle was never called"
        propagated = captured["cost_policy"]
        assert propagated.providers["apify_contact_discovery"].quota_account == "apify_2"
        assert propagated.providers["apify_company_discovery"].quota_account == "apify_2"
    finally:
        conn.close()
