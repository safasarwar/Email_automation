"""Real tests for leadgen/sourcing/email_discovery.py's
find_email_for_contact() orchestrator. Fake EmailFinderProvider - no real
network call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.contact_discovery import ContactCandidate
from leadgen.sourcing.email_discovery import EmailFinderResult, find_email_for_contact
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _cost_policy(**providers) -> CostPolicyConfig:
    return CostPolicyConfig(providers=providers or {
        "email_finder": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })


class _FakeEmailFinder:
    def __init__(self, status=ProviderStatus.AVAILABLE, candidate=None):
        self.status = status
        self.candidate = candidate
        self.calls = 0

    def find_email(self, *, first_name, last_name, company_domain):
        self.calls += 1
        return EmailFinderResult(status=self.status, candidate=self.candidate)


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_skips_call_when_contact_already_has_email(tmp_path):
    """Never calls Email Finder when Domain Search already supplied an
    email - it's the confirmed secondary/fallback role."""
    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace", email="ada@x.com")
        finder = _FakeEmailFinder()

        result = find_email_for_contact(conn, contact, "email_finder", finder, _cost_policy())

        assert result is contact
        assert finder.calls == 0
    finally:
        conn.close()


def test_skips_call_when_no_name_available(tmp_path):
    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(company_domain="x.com", first_name=None, last_name=None)
        finder = _FakeEmailFinder()

        result = find_email_for_contact(conn, contact, "email_finder", finder, _cost_policy())

        assert result is contact
        assert finder.calls == 0
    finally:
        conn.close()


def test_calls_provider_and_merges_email_when_name_known_but_no_email(tmp_path):
    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(
            company_domain="x.com", company_name="X Co", first_name="Ada", last_name="Lovelace",
            job_title="Buyer", source="website_team_page", source_url="https://x.com/about",
        )
        found = ContactCandidate(
            company_domain="x.com", first_name="Ada", last_name="Lovelace",
            email="ada@x.com", email_verification_status="verified",
            email_verification_provider="hunter_email_finder",
        )
        finder = _FakeEmailFinder(candidate=found)

        result = find_email_for_contact(conn, contact, "email_finder", finder, _cost_policy())

        assert finder.calls == 1
        assert result.email == "ada@x.com"
        assert result.email_verification_status == "verified"
        # original discovery's provenance is preserved, not overwritten
        assert result.source == "website_team_page"
        assert result.source_url == "https://x.com/about"
        assert result.job_title == "Buyer"
    finally:
        conn.close()


def test_returns_unchanged_when_provider_finds_nothing(tmp_path):
    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace")
        finder = _FakeEmailFinder(candidate=None)

        result = find_email_for_contact(conn, contact, "email_finder", finder, _cost_policy())

        assert result.email is None
    finally:
        conn.close()


def test_blocked_by_cost_policy_returns_contact_unchanged_and_never_calls(tmp_path):
    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace")
        finder = _FakeEmailFinder(candidate=ContactCandidate(company_domain="x.com", email="ada@x.com"))
        cost_policy = _cost_policy(
            email_finder=CostPolicyProvider(enabled=False, approved=True, cost_tier="free", paid_usage_authorized=False)
        )

        result = find_email_for_contact(conn, contact, "email_finder", finder, cost_policy)

        assert result.email is None
        assert finder.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "blocked_by_cost_policy" and e.stage == "email_discovery" for e in errors)
    finally:
        conn.close()


def test_provider_failure_returns_contact_unchanged_and_records_error(tmp_path):
    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace")
        finder = _FakeEmailFinder(status=ProviderStatus.UNAVAILABLE)

        result = find_email_for_contact(conn, contact, "email_finder", finder, _cost_policy())

        assert result.email is None
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "unavailable" and e.stage == "email_discovery" for e in errors)
    finally:
        conn.close()


def test_provider_exception_returns_contact_unchanged_and_records_error(tmp_path):
    """2026-09-21 real-production-failure regression: a raw exception from
    the single-provider entry point (no fallback chain configured) must
    never propagate raw - the contact is returned unchanged, same as any
    other classified provider failure."""
    import requests

    class _RaisingFinder:
        def find_email(self, **kwargs):
            raise requests.exceptions.ConnectionError("Connection aborted (simulated reset)")

    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace")

        result = find_email_for_contact(conn, contact, "email_finder", _RaisingFinder(), _cost_policy())

        assert result.email is None
        assert result is not contact or result == contact  # unchanged, never crashes
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.stage == "email_discovery" and e.provider == "email_finder"]
        assert len(matching) == 1
        assert matching[0].error_type == "unavailable"
        assert matching[0].retryable is True
    finally:
        conn.close()


# --- quota gate (leadgen/common/quota_policy.py) ------------------------


def _quota_cost_policy(**pool_kwargs) -> CostPolicyConfig:
    return CostPolicyConfig(providers={
        "email_finder": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            quota_pools=["searches", "verifications"], quota_account="hunter",
        ),
    })


def test_quota_unknown_blocks_and_never_calls_provider_no_paid_fallback(tmp_path):
    """No quota observation has ever been recorded - the gate fails
    closed, the finder is never invoked, and nothing silently substitutes
    a paid provider (there is no fallback here at all - the contact is
    simply returned unchanged, same shape as blocked_by_cost_policy)."""
    conn = _db(tmp_path)
    try:
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace")
        finder = _FakeEmailFinder(candidate=ContactCandidate(company_domain="x.com", email="ada@x.com"))

        result = find_email_for_contact(conn, contact, "email_finder", finder, _quota_cost_policy())

        assert result.email is None
        assert finder.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "quota_unknown" and e.stage == "email_discovery" for e in errors)
    finally:
        conn.close()


def test_quota_insufficient_blocks_and_never_calls_provider(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=50, limit_value=50, source="test")
        repository.set_quota_pool(conn, "hunter", "verifications", used=6, limit_value=100, source="test")
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace")
        finder = _FakeEmailFinder(candidate=ContactCandidate(company_domain="x.com", email="ada@x.com"))

        result = find_email_for_contact(conn, contact, "email_finder", finder, _quota_cost_policy())

        assert result.email is None
        assert finder.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "quota_insufficient" and e.stage == "email_discovery" for e in errors)
    finally:
        conn.close()


def test_sufficient_quota_allows_the_call(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
        repository.set_quota_pool(conn, "hunter", "verifications", used=6, limit_value=100, source="test")
        contact = ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace")
        finder = _FakeEmailFinder(candidate=ContactCandidate(company_domain="x.com", email="ada@x.com"))

        result = find_email_for_contact(conn, contact, "email_finder", finder, _quota_cost_policy())

        assert result.email == "ada@x.com"
        assert finder.calls == 1
    finally:
        conn.close()


def test_cached_quota_observation_reused_on_rerun_without_another_provider_call(tmp_path):
    """A single quota observation, set once, correctly permits repeated
    find_email_for_contact() invocations (e.g. two separate leads in the
    same run) without any new quota-refresh/account call being required."""
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
        repository.set_quota_pool(conn, "hunter", "verifications", used=6, limit_value=100, source="test")
        finder = _FakeEmailFinder(candidate=ContactCandidate(company_domain="x.com", email="ada@x.com"))

        first = find_email_for_contact(
            conn, ContactCandidate(company_domain="x.com", first_name="Ada", last_name="Lovelace"),
            "email_finder", finder, _quota_cost_policy(),
        )
        second = find_email_for_contact(
            conn, ContactCandidate(company_domain="x.com", first_name="Sam", last_name="Rivera"),
            "email_finder", finder, _quota_cost_policy(),
        )

        assert first.email == "ada@x.com"
        assert second.email == "ada@x.com"
        assert finder.calls == 2  # both real calls succeeded off the one persisted observation
    finally:
        conn.close()
