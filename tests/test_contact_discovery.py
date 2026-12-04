"""Real tests for leadgen/sourcing/contact_discovery.py — the
provider-independent contact-discovery framework. All providers here are
fakes/synthetic; no real network call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.contact_discovery import (
    ContactCandidate,
    ContactDiscoveryResult,
    TitleTierLists,
    contact_candidate_to_raw_lead,
    discover_contact,
    rank_candidates,
    select_best_candidate,
    select_candidate_for_pipeline,
)
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db


def _tiers() -> TitleTierLists:
    return TitleTierLists(
        primary=["Purchasing Manager", "Buyer"],
        secondary=["Supply Chain Manager"],
        executive=["Founder", "CEO"],
    )


class _FakeProvider:
    def __init__(self, status=ProviderStatus.AVAILABLE, candidates=None):
        self.status = status
        self.candidates = candidates or []
        self.calls = 0

    def discover(self, company_name, company_domain):
        self.calls += 1
        return ContactDiscoveryResult(status=self.status, candidates=self.candidates)


def _cost_policy(**providers) -> CostPolicyConfig:
    return CostPolicyConfig(providers=providers or {
        "fake_provider": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


# --- select_best_candidate --------------------------------------------------


def test_select_best_candidate_prefers_primary_over_secondary_and_executive():
    candidates = [
        ContactCandidate(company_domain="x.com", job_title="Founder", first_name="A"),
        ContactCandidate(company_domain="x.com", job_title="Supply Chain Manager", first_name="B"),
        ContactCandidate(company_domain="x.com", job_title="Purchasing Manager", first_name="C"),
    ]
    best = select_best_candidate(candidates, _tiers())
    assert best.first_name == "C"


def test_select_best_candidate_prefers_matched_tier_over_unmatched_title():
    candidates = [
        ContactCandidate(company_domain="x.com", job_title="Marketing Coordinator", first_name="A"),
        ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="B"),
    ]
    assert select_best_candidate(candidates, _tiers()).first_name == "B"


def test_select_best_candidate_prefers_any_title_over_no_title():
    candidates = [
        ContactCandidate(company_domain="x.com", job_title=None, first_name="A"),
        ContactCandidate(company_domain="x.com", job_title="Office Coordinator", first_name="B"),
    ]
    assert select_best_candidate(candidates, _tiers()).first_name == "B"


def test_select_best_candidate_empty_list_returns_none():
    assert select_best_candidate([], _tiers()) is None


def test_select_best_candidate_word_boundary_no_false_positive():
    """Regression: same false-positive class as scoring/icp.py - "IT" must
    not match inside "Digital"."""
    tiers = TitleTierLists(primary=["IT"])
    candidates = [ContactCandidate(company_domain="x.com", job_title="Digital Marketing Director", first_name="A")]
    result = select_best_candidate(candidates, tiers)
    assert _rank_of(result, tiers) != 0  # not matched as primary


def _rank_of(candidate, tiers):
    from leadgen.sourcing.contact_discovery import tier_rank
    return tier_rank(candidate.job_title, tiers)


def test_select_best_candidate_full_name_beats_higher_tier_without_a_name():
    """Design correction regression: a provider (e.g. Hunter Domain Search)
    now preserves an anonymous/pattern-guessed entry alongside a named one
    instead of discarding it itself - ranking must still deprioritize it
    below any fully-named contact, even when its title would otherwise
    outrank the named one (mirrors the real malinandgoetz.com-shaped case:
    an unnamed Procurement Manager entry losing to a named Operations
    contact)."""
    candidates = [
        ContactCandidate(company_domain="x.com", job_title="Purchasing Manager", first_name=None, last_name=None),
        ContactCandidate(company_domain="x.com", job_title="Supply Chain Manager", first_name="Sam", last_name="Lee"),
    ]
    assert select_best_candidate(candidates, _tiers()).first_name == "Sam"


def test_rank_candidates_full_ranking_order():
    """Real Malin+Goetz-shaped scenario: a decision-maker Owner
    (executive tier) and a non-decision-maker Packaging Engineer (primary
    tier, matched via a "Packaging" keyword against a longer free-text
    title) - primary tier wins even though the executive is the flagged
    decision-maker."""
    tiers = TitleTierLists(primary=["Packaging"], executive=["Owner"])
    owner = ContactCandidate(company_domain="x.com", first_name="Andrew", last_name="Gotz", job_title="Owner", decision_maker=True, confidence=99)
    packaging = ContactCandidate(company_domain="x.com", first_name="Shantaija", last_name="Rice", job_title="Senior Packaging Engineer, Global Innovation", decision_maker=False, confidence=98)

    ranked = rank_candidates([owner, packaging], tiers)

    assert [c.first_name for c in ranked] == ["Shantaija", "Andrew"]


# --- select_candidate_for_pipeline (credit-efficient email preference) -----


def test_select_candidate_for_pipeline_prefers_already_revealed_email_over_higher_tier():
    """Cost-efficiency rule: among candidates a single provider call ALREADY
    returned (no extra credit either way), prefer one that already has a
    usable email over a higher-tier one that doesn't - "do not spend Hunter
    credits on secondary contacts unless the primary candidate cannot
    produce a usable email"."""
    tiers = _tiers()
    no_email = ContactCandidate(company_domain="x.com", first_name="A", last_name="Smith", job_title="Purchasing Manager")
    has_email = ContactCandidate(company_domain="x.com", first_name="B", last_name="Jones", job_title="Supply Chain Manager", email="b@x.com")

    result = select_candidate_for_pipeline([no_email, has_email], tiers)

    assert result.first_name == "B"


def test_select_candidate_for_pipeline_falls_back_to_top_ranked_when_nobody_has_email():
    tiers = _tiers()
    candidates = [
        ContactCandidate(company_domain="x.com", first_name="A", last_name="Smith", job_title="Founder"),
        ContactCandidate(company_domain="x.com", first_name="B", last_name="Jones", job_title="Purchasing Manager"),
    ]
    result = select_candidate_for_pipeline(candidates, tiers)
    assert result.first_name == "B"  # top identity-ranked, even with no email - email fallback owned by the caller


def test_select_candidate_for_pipeline_empty_list_returns_none():
    assert select_candidate_for_pipeline([], _tiers()) is None


# --- discover_contact orchestration -----------------------------------------


def test_discover_contact_selects_single_strongest_candidate_from_multi_candidate_provider(tmp_path):
    """End-to-end proof that discover_contact() never returns more than one
    candidate even when the winning provider returned several - "do not
    reveal multiple emails merely because multiple contacts exist"."""
    conn = _db(tmp_path)
    try:
        provider = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Owner", first_name="Andrew", last_name="Gotz",
                              decision_maker=True, confidence=99, email="owner@x.com", source="fake_provider"),
            ContactCandidate(company_domain="x.com", job_title="Senior Packaging Engineer, Global Innovation",
                              first_name="Shantaija", last_name="Rice", decision_maker=False, confidence=98,
                              email="s.rice@x.com", source="fake_provider"),
        ])
        tiers = TitleTierLists(primary=["Packaging"], executive=["Owner"])
        result = discover_contact(
            conn, "Example Co", "x.com", [("fake_provider", provider)], tiers, _cost_policy(),
        )
        assert result.first_name == "Shantaija"  # primary tier wins over executive
        assert result.email == "s.rice@x.com"
    finally:
        conn.close()


def test_discover_contact_returns_best_from_first_successful_provider(tmp_path):
    conn = _db(tmp_path)
    try:
        provider = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Ada", source="fake_provider"),
        ])
        result = discover_contact(
            conn, "Example Co", "x.com", [("fake_provider", provider)], _tiers(), _cost_policy(),
        )
        assert result.first_name == "Ada"
        assert provider.calls == 1
    finally:
        conn.close()


def test_discover_contact_falls_through_to_next_provider_when_first_finds_nothing(tmp_path):
    conn = _db(tmp_path)
    try:
        empty_provider = _FakeProvider(candidates=[])
        good_provider = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Founder", first_name="Sam", source="good"),
        ])
        cost_policy = _cost_policy(
            empty=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            good=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        )
        result = discover_contact(
            conn, "Example Co", "x.com",
            [("empty", empty_provider), ("good", good_provider)],
            _tiers(), cost_policy,
        )
        assert result.first_name == "Sam"
        assert empty_provider.calls == 1
        assert good_provider.calls == 1
    finally:
        conn.close()


def test_discover_contact_skips_provider_blocked_by_cost_policy(tmp_path):
    conn = _db(tmp_path)
    try:
        blocked_provider = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Blocked", source="blocked"),
        ])
        cost_policy = _cost_policy(
            blocked=CostPolicyProvider(enabled=False, approved=True, cost_tier="free", paid_usage_authorized=False),
        )
        result = discover_contact(
            conn, "Example Co", "x.com", [("blocked", blocked_provider)], _tiers(), cost_policy,
        )
        assert result is None
        assert blocked_provider.calls == 0  # never invoked - blocked before the call
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "blocked_by_cost_policy" and e.stage == "contact_discovery" for e in errors)
    finally:
        conn.close()


def test_discover_contact_records_provider_error_and_continues(tmp_path):
    conn = _db(tmp_path)
    try:
        failing = _FakeProvider(status=ProviderStatus.UNAVAILABLE)
        good = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Founder", first_name="Sam", source="good"),
        ])
        cost_policy = _cost_policy(
            failing=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            good=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        )
        result = discover_contact(
            conn, "Example Co", "x.com", [("failing", failing), ("good", good)], _tiers(), cost_policy,
        )
        assert result.first_name == "Sam"
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "unavailable" and e.provider == "failing" for e in errors)
    finally:
        conn.close()


class _RaisingProvider:
    """Simulates a provider whose HTTP client let a raw exception escape
    (2026-09-21 real production failure - a real Hunter Domain Search call
    raised requests.exceptions.ConnectionError past classify_http_status()
    entirely). discover_contact() must catch this itself, never let it
    abort the whole fallback chain."""

    def __init__(self, exc: Exception):
        self.exc = exc
        self.calls = 0

    def discover(self, company_name, company_domain):
        self.calls += 1
        raise self.exc


def test_discover_contact_provider_exception_falls_through_to_next_provider(tmp_path):
    """The exact real production scenario: Hunter Domain Search raises a
    real requests.exceptions.ConnectionError - the chain must still reach
    Apify (or whichever provider is next) instead of crashing."""
    import requests

    conn = _db(tmp_path)
    try:
        hunter = _RaisingProvider(requests.exceptions.ConnectionError("Connection aborted (simulated reset)"))
        apify = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Founder", first_name="Sam", last_name="Rivera", source="apify"),
        ])
        cost_policy = _cost_policy(
            hunter_domain_search=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            apify_contact_discovery=CostPolicyProvider(enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False),
        )

        result = discover_contact(
            conn, "Example Co", "x.com",
            [("hunter_domain_search", hunter), ("apify_contact_discovery", apify)],
            _tiers(), cost_policy,
        )

        assert result is not None
        assert result.first_name == "Sam"
        assert hunter.calls == 1
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "hunter_domain_search"]
        assert len(matching) == 1
        assert matching[0].error_type == "unavailable"  # classified, not left as a raw exception
        assert matching[0].retryable is True
        assert "Connection aborted" in (matching[0].message or "")
    finally:
        conn.close()


def test_discover_contact_non_network_provider_exception_also_falls_through(tmp_path):
    """A non-network, unexpected exception (e.g. a real bug in a provider
    adapter) must ALSO never abort the whole chain - it is recorded as a
    distinct, non-retryable 'provider_exception' rather than misclassified
    as a transient network failure, and the chain still continues."""
    conn = _db(tmp_path)
    try:
        broken = _RaisingProvider(ValueError("unexpected malformed response shape"))
        good = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="CEO", first_name="Ada", source="good"),
        ])
        cost_policy = _cost_policy(
            broken=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            good=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        )

        result = discover_contact(
            conn, "Example Co", "x.com", [("broken", broken), ("good", good)], _tiers(), cost_policy,
        )

        assert result is not None
        assert result.first_name == "Ada"
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.provider == "broken"]
        assert len(matching) == 1
        assert matching[0].error_type == "provider_exception"
        assert matching[0].retryable is False
    finally:
        conn.close()


def test_discover_contact_provider_exception_does_not_bypass_quota_for_next_provider(tmp_path):
    """Full fallback chain must still respect quota/cost policy after a
    provider exception - the NEXT provider is independently gated exactly
    as if the first provider had returned a classified failure, never
    silently allowed through because the first one raised."""
    conn = _db(tmp_path)
    try:
        hunter = _RaisingProvider(ConnectionError("refused"))
        quota_gated = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Should", last_name="NotBeUsed", source="quota_gated"),
        ])
        cost_policy = _cost_policy(
            hunter_domain_search=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            quota_gated=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches"], quota_account="hunter",
            ),
        )
        # No quota observation exists for "hunter" account -> quota_unknown, fail closed.

        result = discover_contact(
            conn, "Example Co", "x.com",
            [("hunter_domain_search", hunter), ("quota_gated", quota_gated)],
            _tiers(), cost_policy,
        )

        assert result is None  # quota_gated correctly never called despite hunter's exception
        assert quota_gated.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "quota_gated" and e.error_type == "quota_unknown" for e in errors)
    finally:
        conn.close()


def test_discover_contact_returns_none_when_all_providers_exhausted(tmp_path):
    conn = _db(tmp_path)
    try:
        empty1 = _FakeProvider(candidates=[])
        empty2 = _FakeProvider(candidates=[])
        cost_policy = _cost_policy(
            p1=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            p2=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        )
        result = discover_contact(
            conn, "Example Co", "x.com", [("p1", empty1), ("p2", empty2)], _tiers(), cost_policy,
        )
        assert result is None
    finally:
        conn.close()


def test_discover_contact_never_calls_a_provider_not_in_cost_policy_at_all(tmp_path):
    """Unconfigured providers fail closed - same 'unknown = paid, blocked'
    principle as every other provider gate in this project."""
    conn = _db(tmp_path)
    try:
        unconfigured = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="X", source="unconfigured"),
        ])
        result = discover_contact(
            conn, "Example Co", "x.com", [("unconfigured", unconfigured)], _tiers(),
            CostPolicyConfig(providers={}),
        )
        assert result is None
        assert unconfigured.calls == 0
    finally:
        conn.close()


# --- contact_candidate_to_raw_lead -----------------------------------------


def test_contact_candidate_to_raw_lead_leaves_email_none():
    candidate = ContactCandidate(
        company_domain="x.com", company_name="Example Co",
        first_name="Ada", last_name="Lovelace", job_title="Buyer",
        source="website_team_page", source_url="https://x.com/team",
    )
    raw_lead = contact_candidate_to_raw_lead(candidate, source_record_id="rec-1")

    assert raw_lead.email is None
    assert raw_lead.first_name == "Ada"
    assert raw_lead.last_name == "Lovelace"
    assert raw_lead.job_title == "Buyer"
    assert raw_lead.company_domain == "x.com"
    assert raw_lead.company_name == "Example Co"
    assert raw_lead.source == "website_team_page"
    assert raw_lead.source_record_id == "rec-1"
    assert raw_lead.raw_payload == {"source_url": "https://x.com/team"}


def test_contact_candidate_to_raw_lead_no_source_url_gives_empty_payload():
    candidate = ContactCandidate(company_domain="x.com", source="p")
    raw_lead = contact_candidate_to_raw_lead(candidate)
    assert raw_lead.raw_payload == {}


# --- quota gate (leadgen/common/quota_policy.py) ------------------------


def test_discover_contact_quota_unknown_blocks_and_falls_through_no_paid_fallback(tmp_path):
    """A Hunter-shaped provider with declared quota pools but no observed
    quota yet is blocked (quota_unknown) and never called; the orchestrator
    falls through to the next CONFIGURED FREE provider only - never
    silently to a paid one (there isn't one here at all)."""
    conn = _db(tmp_path)
    try:
        hunter_like = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Should", last_name="NotBeUsed", source="hunter_like"),
        ])
        fallback = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Founder", first_name="Sam", last_name="Rivera", source="fallback"),
        ])
        cost_policy = _cost_policy(
            hunter_like=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches", "verifications"], quota_account="hunter",
            ),
            fallback=CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        )

        result = discover_contact(
            conn, "Example Co", "x.com", [("hunter_like", hunter_like), ("fallback", fallback)], _tiers(), cost_policy,
        )

        assert hunter_like.calls == 0  # blocked before ever being invoked
        assert fallback.calls == 1
        assert result.first_name == "Sam"
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "quota_unknown" and e.provider == "hunter_like" for e in errors)
    finally:
        conn.close()


def test_discover_contact_quota_insufficient_blocks_provider(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=50, limit_value=50, source="test")
        hunter_like = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="X", source="hunter_like"),
        ])
        cost_policy = _cost_policy(
            hunter_like=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches"], quota_account="hunter",
            ),
        )

        result = discover_contact(conn, "Example Co", "x.com", [("hunter_like", hunter_like)], _tiers(), cost_policy)

        assert result is None
        assert hunter_like.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "quota_insufficient" for e in errors)
    finally:
        conn.close()


def test_discover_contact_sufficient_quota_allows_call(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
        hunter_like = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Ada", source="hunter_like"),
        ])
        cost_policy = _cost_policy(
            hunter_like=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches"], quota_account="hunter",
            ),
        )

        result = discover_contact(conn, "Example Co", "x.com", [("hunter_like", hunter_like)], _tiers(), cost_policy)

        assert result.first_name == "Ada"
        assert hunter_like.calls == 1
    finally:
        conn.close()


class _FakeBudgetedProvider(_FakeProvider):
    """Mirrors ApifyContactDiscoveryProvider's real required_quota_units
    attribute (2026-09-20) - see test_company_discovery_fallback.py's
    identical fixture."""

    def __init__(self, *, required_quota_units, **kwargs):
        super().__init__(**kwargs)
        self.required_quota_units = required_quota_units


def test_discover_contact_free_budget_call_allowed_when_enough_remains(tmp_path):
    """cost_tier: free_budget (2026-09-20) - allowed with NO
    paid_usage_authorized flip, same as cost_tier: free, but the quota
    check uses the provider's own required_quota_units (its actual bounded
    cost) instead of the generic default."""
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=28, limit_value=1000, source="test")
        apify_like = _FakeBudgetedProvider(required_quota_units=5, candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Ada", email="ada@x.com", source="apify_like"),
        ])
        cost_policy = _cost_policy(
            apify_like=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
                quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
            ),
        )

        result = discover_contact(conn, "Example Co", "x.com", [("apify_like", apify_like)], _tiers(), cost_policy)

        assert result.first_name == "Ada"
        assert apify_like.calls == 1
    finally:
        conn.close()


def test_discover_contact_free_budget_call_blocked_when_bounded_cost_exceeds_remaining(tmp_path):
    """The bounded cost of THIS call (required_quota_units) must fit in
    what remains of the tracked allowance - not just "some balance
    exists"."""
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=998, limit_value=1000, source="test")
        apify_like = _FakeBudgetedProvider(required_quota_units=5, candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Ada", email="ada@x.com", source="apify_like"),
        ])
        cost_policy = _cost_policy(
            apify_like=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
                quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
            ),
        )

        result = discover_contact(conn, "Example Co", "x.com", [("apify_like", apify_like)], _tiers(), cost_policy)

        assert result is None
        assert apify_like.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "quota_insufficient" and e.provider == "apify_like" for e in errors)
    finally:
        conn.close()


def test_discover_contact_rerun_reuses_cached_quota_observation(tmp_path):
    """Two separate discover_contact() calls (e.g. two different
    companies in the same run) both succeed off the ONE quota observation
    persisted earlier - no additional quota-refresh call is implied or
    required."""
    conn = _db(tmp_path)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
        provider = _FakeProvider(candidates=[
            ContactCandidate(company_domain="x.com", job_title="Buyer", first_name="Ada", source="hunter_like"),
        ])
        cost_policy = _cost_policy(
            hunter_like=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                quota_pools=["searches"], quota_account="hunter",
            ),
        )

        first = discover_contact(conn, "Company A", "a.com", [("hunter_like", provider)], _tiers(), cost_policy)
        second = discover_contact(conn, "Company B", "b.com", [("hunter_like", provider)], _tiers(), cost_policy)

        assert first is not None and second is not None
        assert provider.calls == 2
    finally:
        conn.close()
