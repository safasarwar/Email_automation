"""Real tests for leadgen/common/quota_policy.py - the pre-call QUOTA gate
that sits alongside (never replaces) leadgen/common/cost_policy.py. All
state is read from leadgen/storage/repository.py's provider_quota_pools
table; nothing here makes a network call.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.quota_policy import evaluate_provider_quota, evaluate_quota, pools_for_provider
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _seed(conn, provider_key, pool, *, used, limit_value, source="test"):
    repository.set_quota_pool(conn, provider_key, pool, used=used, limit_value=limit_value, source=source)


# --- evaluate_quota: single pool ---------------------------------------


def test_sufficient_search_quota_allows(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=3, limit_value=50)
        decision = evaluate_quota(conn, "hunter", ["searches"])
        assert decision.allowed is True
        assert decision.reason is None
        assert decision.details["searches"]["remaining"] == 47
    finally:
        conn.close()


def test_insufficient_search_quota_blocks(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=50, limit_value=50)
        decision = evaluate_quota(conn, "hunter", ["searches"])
        assert decision.allowed is False
        assert decision.reason == "quota_insufficient"
        assert decision.details["searches"]["remaining"] == 0
    finally:
        conn.close()


def test_sufficient_verification_quota_allows(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "verifications", used=6, limit_value=100)
        decision = evaluate_quota(conn, "hunter", ["verifications"])
        assert decision.allowed is True
    finally:
        conn.close()


def test_insufficient_verification_quota_blocks(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "verifications", used=100, limit_value=100)
        decision = evaluate_quota(conn, "hunter", ["verifications"])
        assert decision.allowed is False
        assert decision.reason == "quota_insufficient"
    finally:
        conn.close()


def test_unknown_quota_blocks(tmp_path):
    """No observation at all for a pool - never assumed unlimited."""
    conn = _db(tmp_path)
    try:
        decision = evaluate_quota(conn, "hunter", ["searches"])
        assert decision.allowed is False
        assert decision.reason == "quota_unknown"
    finally:
        conn.close()


def test_quota_exactly_at_exhaustion_blocks(tmp_path):
    """remaining == 0 (fully exhausted, not merely low) must stop the
    operation, never be treated as 'close enough'."""
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=50, limit_value=50)
        decision = evaluate_quota(conn, "hunter", ["searches"])
        assert decision.allowed is False
        assert decision.reason == "quota_insufficient"
        assert decision.details["searches"]["remaining"] == 0
    finally:
        conn.close()


def test_no_declared_pools_always_allowed(tmp_path):
    """An operation that draws no known quota pool (e.g. Hunter Discover)
    is unaffected by this gate entirely - no observation needed."""
    conn = _db(tmp_path)
    try:
        decision = evaluate_quota(conn, "hunter", [])
        assert decision.allowed is True
        assert decision.details == {}
    finally:
        conn.close()


# --- evaluate_quota: multiple pools -------------------------------------


def test_operation_requiring_multiple_pools_both_sufficient_allows(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=3, limit_value=50)
        _seed(conn, "hunter", "verifications", used=6, limit_value=100)
        decision = evaluate_quota(conn, "hunter", ["searches", "verifications"])
        assert decision.allowed is True
        assert set(decision.details.keys()) == {"searches", "verifications"}
    finally:
        conn.close()


def test_operation_requiring_multiple_pools_one_insufficient_blocks(tmp_path):
    """Domain Search's real shape: touches BOTH searches and
    verifications - insufficient quota in EITHER pool must block, even
    when the other pool has plenty remaining."""
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=3, limit_value=50)          # plenty left
        _seed(conn, "hunter", "verifications", used=100, limit_value=100)  # exhausted
        decision = evaluate_quota(conn, "hunter", ["searches", "verifications"])
        assert decision.allowed is False
        assert decision.reason == "quota_insufficient"
    finally:
        conn.close()


def test_operation_requiring_multiple_pools_one_unknown_blocks(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=3, limit_value=50)
        # "verifications" never observed at all.
        decision = evaluate_quota(conn, "hunter", ["searches", "verifications"])
        assert decision.allowed is False
        assert decision.reason == "quota_unknown"
    finally:
        conn.close()


# --- cached quota state / no unnecessary re-fetch -----------------------


def test_cached_quota_state_reused_across_multiple_evaluations(tmp_path):
    """One set_quota_pool observation serves any number of evaluate_quota
    calls - this module never re-fetches anything itself (it has no
    client/transport at all), so a rerun never needs another /account
    call just to keep checking quota."""
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=10, limit_value=50)
        first = evaluate_quota(conn, "hunter", ["searches"])
        second = evaluate_quota(conn, "hunter", ["searches"])
        assert first.allowed is True and second.allowed is True
        assert first.details == second.details
        # still exactly one stored observation - never duplicated
        assert repository.get_quota_pool(conn, "hunter", "searches").used == 10
    finally:
        conn.close()


def test_set_quota_pool_upsert_reflects_latest_observation(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=3, limit_value=50, source="first_check")
        _seed(conn, "hunter", "searches", used=4, limit_value=50, source="second_check")
        observation = repository.get_quota_pool(conn, "hunter", "searches")
        assert observation.used == 4
        assert observation.source == "second_check"
    finally:
        conn.close()


# --- pools_for_provider / evaluate_provider_quota (config integration) --


def test_pools_for_provider_resolves_declared_pools_and_shared_account():
    cost_policy = CostPolicyConfig(providers={
        "hunter_domain_search": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            quota_pools=["searches", "verifications"], quota_account="hunter",
        ),
    })
    account, pools = pools_for_provider("hunter_domain_search", cost_policy)
    assert account == "hunter"
    assert pools == ["searches", "verifications"]


def test_pools_for_provider_defaults_to_own_name_when_no_quota_account_set():
    cost_policy = CostPolicyConfig(providers={
        "some_provider": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            quota_pools=["widgets"],
        ),
    })
    account, pools = pools_for_provider("some_provider", cost_policy)
    assert account == "some_provider"
    assert pools == ["widgets"]


def test_pools_for_provider_unconfigured_provider_resolves_to_no_pools():
    account, pools = pools_for_provider("not_configured", CostPolicyConfig(providers={}))
    assert pools == []


def test_evaluate_provider_quota_end_to_end(tmp_path):
    conn = _db(tmp_path)
    try:
        _seed(conn, "hunter", "searches", used=49, limit_value=50)
        _seed(conn, "hunter", "verifications", used=6, limit_value=100)
        cost_policy = CostPolicyConfig(providers={
            "hunter_domain_search": CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches", "verifications"], quota_account="hunter",
            ),
        })
        decision = evaluate_provider_quota(conn, "hunter_domain_search", cost_policy)
        assert decision.allowed is True

        _seed(conn, "hunter", "searches", used=50, limit_value=50)  # now exhausted
        decision2 = evaluate_provider_quota(conn, "hunter_domain_search", cost_policy)
        assert decision2.allowed is False
        assert decision2.reason == "quota_insufficient"
    finally:
        conn.close()


def test_evaluate_provider_quota_provider_with_no_quota_pools_is_unaffected(tmp_path):
    """e.g. hunter_discover, or any non-Hunter provider - no observation
    needed at all."""
    conn = _db(tmp_path)
    try:
        cost_policy = CostPolicyConfig(providers={
            "hunter_discover": CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False, quota_pools=[],
            ),
        })
        decision = evaluate_provider_quota(conn, "hunter_discover", cost_policy)
        assert decision.allowed is True
    finally:
        conn.close()
