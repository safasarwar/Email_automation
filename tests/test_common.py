"""Real tests for leadgen/common/{cost_policy,retry,errors}.py."""

from __future__ import annotations

import sqlite3

import pytest

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider, RetryConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.retry import RetryExhausted, call_with_retry, is_transient_network_error
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

# --- cost_policy ---------------------------------------------------------


def _policy(**providers: CostPolicyProvider) -> CostPolicyConfig:
    return CostPolicyConfig(providers=providers)


def test_disabled_provider_is_blocked():
    policy = _policy(p=CostPolicyProvider(enabled=False, approved=True, cost_tier="free", paid_usage_authorized=False))
    decision = evaluate_provider("p", policy)
    assert decision.allowed is False
    assert decision.reason == "disabled"


def test_unapproved_provider_is_blocked():
    policy = _policy(p=CostPolicyProvider(enabled=True, approved=False, cost_tier="free", paid_usage_authorized=False))
    assert evaluate_provider("p", policy).allowed is False


def test_free_enabled_approved_provider_is_allowed():
    policy = _policy(p=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False))
    decision = evaluate_provider("p", policy)
    assert decision.allowed is True
    assert decision.reason == "ok_free"


def test_paid_provider_without_authorization_is_blocked():
    policy = _policy(p=CostPolicyProvider(enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=False))
    decision = evaluate_provider("p", policy)
    assert decision.allowed is False
    assert decision.reason == "paid_not_authorized"


def test_paid_provider_with_authorization_is_allowed():
    policy = _policy(p=CostPolicyProvider(enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=True))
    decision = evaluate_provider("p", policy)
    assert decision.allowed is True


def test_unknown_cost_tier_is_treated_as_paid_and_blocked():
    policy = _policy(p=CostPolicyProvider(enabled=True, approved=True, cost_tier="unknown", paid_usage_authorized=True))
    decision = evaluate_provider("p", policy)
    assert decision.allowed is False
    assert decision.reason == "unknown_cost_tier_treated_as_paid"


def test_paid_usage_authorization_does_not_leak_across_providers():
    policy = _policy(
        authorized_paid=CostPolicyProvider(enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=True),
        other_paid=CostPolicyProvider(enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=False),
    )
    assert evaluate_provider("authorized_paid", policy).allowed is True
    assert evaluate_provider("other_paid", policy).allowed is False


def test_unconfigured_provider_is_blocked():
    policy = _policy()
    decision = evaluate_provider("nonexistent", policy)
    assert decision.allowed is False
    assert decision.reason == "provider_not_configured"


# --- cost_tier == "free_budget" (2026-09-20, "Apify free usage must work
# automatically in production") ------------------------------------------


def test_free_budget_provider_with_no_paid_authorization_is_allowed():
    """The whole point of this tier: automatic consumption of a tracked
    free allowance requires NO paid_usage_authorized flip, unlike the plain
    'paid' tier."""
    policy = _policy(p=CostPolicyProvider(enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False))
    decision = evaluate_provider("p", policy)
    assert decision.allowed is True
    assert decision.reason == "ok_free_budget"


def test_free_budget_provider_disabled_is_still_blocked():
    """free_budget is not a bypass of enabled/approved - checklist items 1-2
    still apply exactly as for any other tier."""
    policy = _policy(p=CostPolicyProvider(enabled=False, approved=True, cost_tier="free_budget", paid_usage_authorized=False))
    assert evaluate_provider("p", policy).allowed is False


def test_free_budget_provider_with_paid_authorization_is_blocked():
    """A free_budget-tier provider must NEVER also carry standing paid
    authorization - that combination is a contradiction this project
    refuses at call time (leadgen/campaigns/validate.py refuses it again,
    louder, at startup)."""
    policy = _policy(p=CostPolicyProvider(enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=True))
    decision = evaluate_provider("p", policy)
    assert decision.allowed is False
    assert decision.reason == "free_budget_tier_cannot_also_authorize_paid_usage"


# --- retry -----------------------------------------------------------------


def test_call_with_retry_returns_on_first_success():
    calls = []

    def op():
        calls.append(1)
        return "ok"

    result = call_with_retry(
        op, retry_config=RetryConfig(max_attempts=3, base_delay_seconds=1, max_delay_seconds=10),
        sleep=lambda s: None,
    )
    assert result == "ok"
    assert len(calls) == 1


def test_call_with_retry_retries_transient_then_succeeds():
    calls = []

    def op():
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("transient")
        return "ok"

    result = call_with_retry(
        op,
        retry_config=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=10),
        sleep=lambda s: None,
    )
    assert result == "ok"
    assert len(calls) == 3


def test_call_with_retry_gives_up_after_max_attempts():
    def op():
        raise ConnectionError("always fails")

    with pytest.raises(RetryExhausted) as exc_info:
        call_with_retry(
            op,
            retry_config=RetryConfig(max_attempts=3, base_delay_seconds=1, max_delay_seconds=10),
            sleep=lambda s: None,
        )
    assert exc_info.value.attempts == 3


def test_call_with_retry_does_not_retry_permanent_error():
    calls = []

    def op():
        calls.append(1)
        raise ValueError("permanent, e.g. invalid credentials")

    with pytest.raises(ValueError):
        call_with_retry(
            op,
            retry_config=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=10),
            is_retryable=lambda exc: isinstance(exc, ConnectionError),
            sleep=lambda s: None,
        )
    assert len(calls) == 1


def test_call_with_retry_backs_off_with_bounded_delay():
    delays = []

    def op():
        if len(delays) < 2:
            raise ConnectionError("transient")
        return "ok"

    call_with_retry(
        op,
        retry_config=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=2),
        sleep=lambda s: delays.append(s),
        jitter=lambda: 0.5,  # deterministic midpoint
    )
    assert all(0 <= d <= 2 for d in delays)


# --- is_transient_network_error (2026-09-21 real-production-failure fix) ---
#
# A real Hunter Domain Search call raised requests.exceptions.ConnectionError
# during the first live bounded geographic-sourcing run; the OLD check
# (isinstance(exc, (ConnectionError, TimeoutError)) - the BUILTIN classes)
# never matched it, since requests' exceptions inherit from
# requests.exceptions.RequestException -> IOError/OSError, not from the
# builtin ConnectionError/TimeoutError. These tests use the REAL `requests`
# exception classes (already an installed dependency) - not a stand-in -
# to prove the fix actually recognizes what `requests` actually raises.


def test_is_transient_network_error_recognizes_real_requests_connection_error():
    import requests

    assert is_transient_network_error(requests.exceptions.ConnectionError("connection reset")) is True


def test_is_transient_network_error_recognizes_real_requests_timeout():
    import requests

    assert is_transient_network_error(requests.exceptions.Timeout("read timed out")) is True
    assert is_transient_network_error(requests.exceptions.ConnectTimeout("connect timed out")) is True
    assert is_transient_network_error(requests.exceptions.ReadTimeout("read timed out")) is True


def test_is_transient_network_error_recognizes_builtin_exceptions_too():
    """Backward compatible with every existing test/caller that already
    passes a plain builtin ConnectionError/TimeoutError/OSError."""
    assert is_transient_network_error(ConnectionError("refused")) is True
    assert is_transient_network_error(TimeoutError("timed out")) is True
    assert is_transient_network_error(OSError("generic os error")) is True


def test_is_transient_network_error_rejects_non_network_exceptions():
    """A genuine bug (bad input, a KeyError, a permanent ValueError) must
    NOT be classified as a retryable transient network error."""
    assert is_transient_network_error(ValueError("bad input")) is False
    assert is_transient_network_error(KeyError("missing")) is False
    assert is_transient_network_error(AssertionError("bug")) is False


def test_call_with_retry_using_is_transient_network_error_retries_real_requests_exception():
    """End-to-end proof at the call_with_retry level: a real
    requests.exceptions.ConnectionError, using the real shared predicate
    (not a hand-rolled isinstance check), is retried and can still
    succeed - this is the exact fix for the real production failure."""
    import requests

    calls = []

    def op():
        calls.append(1)
        if len(calls) < 3:
            raise requests.exceptions.ConnectionError("connection reset by peer")
        return "ok"

    result = call_with_retry(
        op,
        retry_config=RetryConfig(max_attempts=5, base_delay_seconds=1, max_delay_seconds=10),
        is_retryable=is_transient_network_error,
        sleep=lambda s: None,
    )
    assert result == "ok"
    assert len(calls) == 3


def test_call_with_retry_using_is_transient_network_error_gives_up_after_max_attempts():
    import requests

    def op():
        raise requests.exceptions.ConnectionError("connection reset by peer")

    with pytest.raises(RetryExhausted) as exc_info:
        call_with_retry(
            op,
            retry_config=RetryConfig(max_attempts=3, base_delay_seconds=1, max_delay_seconds=10),
            is_retryable=is_transient_network_error,
            sleep=lambda s: None,
        )
    assert exc_info.value.attempts == 3
    assert isinstance(exc_info.value.last_exception, Exception)


# --- errors ------------------------------------------------------------------


def test_record_error_persists_processing_error(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        errors_module.record_error(
            conn,
            stage="enrichment",
            error_type="blocked_by_cost_policy",
            lead_id="lead-1",
            provider="example_provider",
            retryable=False,
        )
        errors = repository.list_processing_errors(conn, lead_id="lead-1")
        assert len(errors) == 1
        assert errors[0].stage == "enrichment"
        assert errors[0].error_type == "blocked_by_cost_policy"
    finally:
        conn.close()
