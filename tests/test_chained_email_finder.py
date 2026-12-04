"""Real tests for leadgen/sourcing/chained_email_finder.py's
ChainedEmailFinderProvider (2026-09-18 "final production-completion pass"
task). Fake EmailFinderProvider sub-providers only - no real network call
anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.chained_email_finder import ChainedEmailFinderProvider
from leadgen.sourcing.contact_discovery import ContactCandidate
from leadgen.sourcing.email_discovery import EmailFinderResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


class _FakeFinder:
    def __init__(self, status=ProviderStatus.AVAILABLE, email=None):
        self.status = status
        self.email = email
        self.calls = 0

    def find_email(self, *, first_name, last_name, company_domain):
        self.calls += 1
        candidate = ContactCandidate(company_domain=company_domain, first_name=first_name, last_name=last_name, email=self.email) if self.email else None
        return EmailFinderResult(status=self.status, candidate=candidate)


class _RaisesIfCalled:
    def find_email(self, **kwargs):
        raise AssertionError("must not be called")


def _cost_policy(**overrides):
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
    providers = dict([free("hunter_email_finder"), free("minelead_email_finder")])
    providers.update(overrides)
    return CostPolicyConfig(providers=providers)


def test_first_source_success_stops_the_chain(tmp_path):
    conn = _db(tmp_path)
    try:
        hunter = _FakeFinder(email="a@x.com")
        minelead = _RaisesIfCalled()
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", hunter), ("minelead_email_finder", minelead)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.candidate.email == "a@x.com"
        assert hunter.calls == 1
    finally:
        conn.close()


def test_hunter_not_found_falls_through_to_minelead(tmp_path):
    conn = _db(tmp_path)
    try:
        hunter = _FakeFinder(email=None)
        minelead = _FakeFinder(email="b@x.com")
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", hunter), ("minelead_email_finder", minelead)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.candidate.email == "b@x.com"
    finally:
        conn.close()


def test_hunter_unavailable_falls_through_to_minelead(tmp_path):
    conn = _db(tmp_path)
    try:
        hunter = _FakeFinder(status=ProviderStatus.UNAVAILABLE)
        minelead = _FakeFinder(email="b@x.com")
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", hunter), ("minelead_email_finder", minelead)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.candidate.email == "b@x.com"
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "unavailable" and e.provider == "hunter_email_finder" for e in errors)
    finally:
        conn.close()


def test_hunter_success_means_minelead_never_called(tmp_path):
    conn = _db(tmp_path)
    try:
        hunter = _FakeFinder(email="a@x.com")
        minelead = _RaisesIfCalled()
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", hunter), ("minelead_email_finder", minelead)])

        chain.find_email(first_name="A", last_name="B", company_domain="x.com")  # would raise if violated
    finally:
        conn.close()


def test_none_source_silently_skipped(tmp_path):
    conn = _db(tmp_path)
    try:
        minelead = _FakeFinder(email="b@x.com")
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", None), ("minelead_email_finder", minelead)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.candidate.email == "b@x.com"
    finally:
        conn.close()


def test_all_sources_finding_nothing_is_a_legitimate_empty_result(tmp_path):
    conn = _db(tmp_path)
    try:
        hunter = _FakeFinder(email=None)
        minelead = _FakeFinder(email=None)
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", hunter), ("minelead_email_finder", minelead)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.status == ProviderStatus.AVAILABLE
        assert result.candidate is None
    finally:
        conn.close()


class _RaisingFinder:
    def __init__(self, exc: Exception):
        self.exc = exc
        self.calls = 0

    def find_email(self, **kwargs):
        self.calls += 1
        raise self.exc


def test_hunter_provider_exception_falls_through_to_minelead(tmp_path):
    """2026-09-21 real-production-failure regression - same fix applied to
    the email-finder fallback chain."""
    import requests

    conn = _db(tmp_path)
    try:
        hunter = _RaisingFinder(requests.exceptions.ConnectionError("Connection aborted (simulated reset)"))
        minelead = _FakeFinder(email="b@x.com")
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", hunter), ("minelead_email_finder", minelead)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.candidate.email == "b@x.com"
        assert hunter.calls == 1
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "hunter_email_finder"]
        assert len(matching) == 1
        assert matching[0].error_type == "unavailable"
        assert matching[0].retryable is True
    finally:
        conn.close()


def test_non_network_provider_exception_also_falls_through(tmp_path):
    conn = _db(tmp_path)
    try:
        broken = _RaisingFinder(ValueError("unexpected malformed response shape"))
        minelead = _FakeFinder(email="b@x.com")
        chain = ChainedEmailFinderProvider(conn, _cost_policy(), sources=[("hunter_email_finder", broken), ("minelead_email_finder", minelead)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.candidate.email == "b@x.com"
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "hunter_email_finder"]
        assert len(matching) == 1
        assert matching[0].error_type == "provider_exception"
        assert matching[0].retryable is False
    finally:
        conn.close()


def test_disabled_source_blocked_by_cost_policy(tmp_path):
    conn = _db(tmp_path)
    try:
        hunter = _RaisesIfCalled()
        cost_policy = _cost_policy(hunter_email_finder=CostPolicyProvider(enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False))
        chain = ChainedEmailFinderProvider(conn, cost_policy, sources=[("hunter_email_finder", hunter)])

        result = chain.find_email(first_name="A", last_name="B", company_domain="x.com")

        assert result.candidate is None
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "blocked_by_cost_policy" and e.provider == "hunter_email_finder" for e in errors)
    finally:
        conn.close()
