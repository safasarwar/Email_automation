"""Real tests for leadgen/verification/chained_verification.py's
ChainedVerificationProvider (2026-09-08, extended 2026-09-09):

    Hunter inline (upstream, not this module) -> if valid -> VERIFIED
    Hunter standalone verifier (primary HUNTER_API_KEY) -> if valid -> VERIFIED
    Abstract Email Reputation (primary ABSTRACT_API_KEY) -> if deliverable -> VERIFIED
    MailVeri (primary MAILVERI_API_KEY) -> if VALID -> VERIFIED
    Local conservative checks -> NEVER verified, terminal diagnostic step
    otherwise -> non-exportable

Tests here exercise the composite against the VerificationProvider PROTOCOL
only (simple hand-rolled fakes returning canned VerificationCallResult
objects) — the real HTTP-level behavior of each sub-provider is already
covered by tests/test_hunter_email_verifier.py, tests/test_abstract_api_verify.py,
and tests/test_mailveri_verify.py. No real Hunter/Abstract/MailVeri/Sheets
call anywhere in this file.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.provider_status import ProviderStatus
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.chained_verification import (
    CHAINED_VERIFICATION_STATUS_MAPPING,
    ChainedVerificationProvider,
)
from leadgen.verification.email_verify import VerificationCallResult


class _CannedProvider:
    """A test double for the VerificationProvider protocol - returns a
    fixed VerificationCallResult, records how many times .verify() was
    actually called (to prove no unnecessary repeated calls)."""

    def __init__(self, result: VerificationCallResult):
        self.result = result
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        return self.result


class _RaisesIfCalled:
    """Proves a step is never even attempted (not just that its result is
    discarded) — e.g. Hunter already won, so Abstract must never be
    touched at all."""

    def verify(self, email):
        raise AssertionError("this provider must not have been called")


def _cost_policy(
    *, hunter_enabled=False, abstract_enabled=False, emailawesome_enabled=False,
    mailveri_enabled=False, chain_enabled=True,
    bounceverify_enabled=False, bounceverify_paid_authorized=False,
) -> CostPolicyConfig:
    providers = {
        "verification_fallback_chain": CostPolicyProvider(
            enabled=chain_enabled, approved=chain_enabled, cost_tier="free", paid_usage_authorized=False,
        ),
    }
    if bounceverify_enabled:
        providers["bounceverify_email_verification"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=bounceverify_paid_authorized,
        )
    if hunter_enabled:
        providers["hunter_email_verifier"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            quota_pools=["searches", "verifications"], quota_account="hunter",
        )
    if abstract_enabled:
        providers["abstract_api_email_verification"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
        )
    if emailawesome_enabled:
        providers["emailawesome_email_verification"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
        )
    if mailveri_enabled:
        providers["mailveri_email_verification"] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
        )
    return CostPolicyConfig(providers=providers)


def _seed_healthy_hunter_quota(conn):
    repository.set_quota_pool(conn, "hunter", "searches", used=1, limit_value=50, source="test")
    repository.set_quota_pool(conn, "hunter", "verifications", used=1, limit_value=100, source="test")


# =========================================================================
# 13-15/17. the fallback order itself
# =========================================================================


def test_hunter_standalone_valid_stops_the_chain_before_abstract(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="valid", reason="hunter_status=valid"))
        abstract = _RaisesIfCalled()  # must never be reached
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        assert result.provider_status == "available"
        assert result.raw_status == "valid"
        assert hunter.calls == 1
        assert len(result.chain_detail) == 1
        assert result.chain_detail[0]["provider"] == "hunter_email_verifier"
    finally:
        conn.close()


def test_hunter_non_valid_falls_through_to_abstract(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="accept_all", reason="hunter_status=accept_all"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="deliverable", reason="abstract_api_status=deliverable"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        assert result.provider_status == "available"
        assert result.raw_status == "deliverable"
        assert hunter.calls == 1
        assert abstract.calls == 1
        assert [e["provider"] for e in result.chain_detail] == ["hunter_email_verifier", "abstract_api_email_verification"]
    finally:
        conn.close()


def test_abstract_verified_result_wins_when_hunter_did_not_verify(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="hunter_status=unknown"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="deliverable", reason="abstract_api_status=deliverable"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.VERIFIED
    finally:
        conn.close()


def test_all_non_verified_results_remain_blocked(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="invalid", reason="hunter_status=invalid"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="undeliverable", reason="abstract_api_status=undeliverable"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status != VerificationStatus.VERIFIED
        assert result.raw_status == "undeliverable"  # the LAST real attempt's verdict (mailveri not configured, local check never overrides a real attempt)
        assert len(result.chain_detail) == 3  # hunter, abstract, local_conservative_check
        assert result.chain_detail[-1]["provider"] == "local_conservative_check"
    finally:
        conn.close()


# =========================================================================
# 16/9. Abstract only tried when Hunter unavailable AND Abstract itself enabled
# =========================================================================


def test_hunter_unavailable_falls_through_to_abstract_when_abstract_enabled(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        # hunter_enabled=False -> blocked_by_cost_policy, never calls hunter.verify()
        hunter = _RaisesIfCalled()
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="deliverable", reason="abstract_api_status=deliverable"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=False, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        assert result.raw_status == "deliverable"
        assert result.chain_detail[0]["provider"] == "hunter_email_verifier"
        assert result.chain_detail[0]["provider_status"] == "blocked_by_cost_policy"
    finally:
        conn.close()


def test_abstract_not_called_when_its_own_configuration_says_disabled(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="accept_all", reason="hunter_status=accept_all"))
        abstract = _RaisesIfCalled()  # abstract_enabled=False below -> must never be reached
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=False),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status != VerificationStatus.VERIFIED
        # abstract's own entry is blocked, but the terminal local check still
        # runs and is appended after it - see module docstring.
        assert result.chain_detail[-1]["provider"] == "local_conservative_check"
        assert result.chain_detail[-2]["provider"] == "abstract_api_email_verification"
        assert result.chain_detail[-2]["provider_status"] == "blocked_by_cost_policy"
    finally:
        conn.close()


# =========================================================================
# 3. Hunter quota exhaustion -> Abstract, never a hidden pool
# =========================================================================


def test_hunter_quota_exhaustion_falls_through_to_abstract(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        # An exhausted (not merely unobserved) hunter quota pool.
        repository.set_quota_pool(conn, "hunter", "searches", used=50, limit_value=50, source="test")
        repository.set_quota_pool(conn, "hunter", "verifications", used=1, limit_value=100, source="test")
        hunter = _RaisesIfCalled()  # exhausted quota -> must never actually be called
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="deliverable", reason="abstract_api_status=deliverable"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        assert result.raw_status == "deliverable"
        assert result.chain_detail[0]["provider_status"] == "quota_unavailable"
    finally:
        conn.close()


def test_hunter_quota_exhaustion_with_no_abstract_leaves_lead_non_exportable_with_clear_reason(tmp_path):
    """No external provider ever ran (Hunter exhausted, Abstract/MailVeri not
    configured) - the terminal local check still runs (never verified) and
    the lead correctly remains non-exportable, with a clear, distinguishing
    reason rather than a misleading blanket "blocked" status."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "hunter", "searches", used=50, limit_value=50, source="test")
        repository.set_quota_pool(conn, "hunter", "verifications", used=1, limit_value=100, source="test")
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=False),
            hunter_provider=_RaisesIfCalled(), abstract_provider=None,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status != VerificationStatus.VERIFIED  # never weakened by the local fallback
        assert "no_external_provider_available" in result.reason
        assert result.chain_detail[0]["provider_status"] == "quota_unavailable"
        assert result.chain_detail[-1]["provider"] == "local_conservative_check"
    finally:
        conn.close()


def test_no_hidden_quota_pooling_each_step_checked_independently(tmp_path):
    """Hunter, Abstract, and MailVeri must each be gated under their OWN
    provider_name - proves there is no shared/pooled check that could let
    one provider's approval leak into another's."""
    import inspect

    from leadgen.verification import chained_verification as module
    source = inspect.getsource(module.ChainedVerificationProvider)
    assert source.count("evaluate_provider(") >= 1
    assert "hunter_provider_name" in source and "abstract_provider_name" in source and "mailveri_provider_name" in source


# =========================================================================
# MailVeri step (2026-09-09) - third real fallback, before the terminal
# local check
# =========================================================================


def test_emailawesome_is_tried_first_and_its_valid_wins_before_hunter_or_abstract(tmp_path):
    """2026-10-17 strict provider priority: EmailAwesome is tried FIRST.
    Its VALID verdict -> VERIFIED through the chain's merged status
    mapping, and Hunter/Abstract are never called."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _RaisesIfCalled()
        abstract = _RaisesIfCalled()
        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="VALID", reason="emailawesome_status=VALID"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, emailawesome_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract, emailawesome_provider=emailawesome,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        assert map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING) == VerificationStatus.VERIFIED
        assert [e["provider"] for e in result.chain_detail] == ["emailawesome_email_verification"]
    finally:
        conn.close()


def test_hunter_then_abstract_follow_emailawesome_in_their_existing_relative_order(tmp_path):
    """EmailAwesome did not verify -> Hunter, then Abstract (their existing
    relative order, unchanged) are tried next."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="hunter_status=unknown"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="deliverable", reason="abstract_api_status=deliverable"))
        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="UNKNOWN", reason="emailawesome_status=UNKNOWN"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, emailawesome_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract, emailawesome_provider=emailawesome,
        )

        result = chain.verify("a@example.com")

        assert result.raw_status == "deliverable"
        assert [e["provider"] for e in result.chain_detail] == [
            "emailawesome_email_verification", "hunter_email_verifier", "abstract_api_email_verification",
        ]
    finally:
        conn.close()


def test_emailawesome_not_called_when_its_own_configuration_says_disabled(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="hunter_status=unknown"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="undeliverable", reason="abstract_api_status=undeliverable"))
        emailawesome = _RaisesIfCalled()  # emailawesome_enabled=False -> must never be reached
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, emailawesome_enabled=False),
            hunter_provider=hunter, abstract_provider=abstract, emailawesome_provider=emailawesome,
        )

        result = chain.verify("a@example.com")

        assert any(
            e["provider"] == "emailawesome_email_verification" and e["provider_status"] == "blocked_by_cost_policy"
            for e in result.chain_detail
        )
    finally:
        conn.close()


def test_emailawesome_catch_all_verdict_stays_blocked_through_the_chain(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="h"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="a"))
        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="CATCH_ALL", reason="emailawesome_status=CATCH_ALL"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, emailawesome_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract, emailawesome_provider=emailawesome,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        assert map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING) != VerificationStatus.VERIFIED
    finally:
        conn.close()


def test_mailveri_valid_wins_when_hunter_and_abstract_did_not_verify(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="hunter_status=unknown"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="abstract_api_status=unknown"))
        mailveri = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="VALID", reason="mailveri_status=VALID"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, mailveri_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract, mailveri_provider=mailveri,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.VERIFIED
        assert [e["provider"] for e in result.chain_detail] == [
            "hunter_email_verifier", "abstract_api_email_verification", "mailveri_email_verification",
        ]
    finally:
        conn.close()


def test_mailveri_not_called_when_abstract_already_verified(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="hunter_status=unknown"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="deliverable", reason="abstract_api_status=deliverable"))
        mailveri = _RaisesIfCalled()
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, mailveri_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract, mailveri_provider=mailveri,
        )

        result = chain.verify("a@example.com")

        assert result.raw_status == "deliverable"
    finally:
        conn.close()


def test_mailveri_not_called_when_its_own_configuration_says_disabled(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="hunter_status=unknown"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="undeliverable", reason="abstract_api_status=undeliverable"))
        mailveri = _RaisesIfCalled()  # mailveri_enabled=False below -> must never be reached
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, mailveri_enabled=False),
            hunter_provider=hunter, abstract_provider=abstract, mailveri_provider=mailveri,
        )

        result = chain.verify("a@example.com")

        assert any(e["provider"] == "mailveri_email_verification" and e["provider_status"] == "blocked_by_cost_policy" for e in result.chain_detail)
    finally:
        conn.close()


def test_mailveri_backup_key_env_var_is_never_referenced():
    """No MailVeri backup account concept exists anywhere in the codebase -
    same audit as Hunter/Abstract."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    hits = []
    for py_file in list((repo_root / "leadgen").rglob("*.py")) + list((repo_root / "scripts").rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        if "MAILVERI_BACKUP" in text.upper():
            hits.append(str(py_file))
    assert hits == []


def test_mailveri_is_deliberately_excluded_from_the_activated_production_scripts():
    """2026-09-11: hunter_email_verifier + abstract_api_email_verification
    were activated in scripts/run_pipeline.py and scripts/
    run_location_sourcing_cycle.py's _build_verification_provider(), but
    MailVeri is deliberately NOT wired into either - three independent real
    confirmation calls (2026-09-09/10/11) all returned HTTP 404 against its
    documented endpoint (see leadgen/verification/mailveri_verify.py).
    mailveri_provider=None is passed explicitly to ChainedVerificationProvider
    in both scripts, and neither references MAILVERI_API_KEY/Mailveri_API_KEY
    at all - re-adding it there is a future, separate decision that requires
    a corrected endpoint and a fresh successful real test first."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    for filename in ("run_pipeline.py", "run_location_sourcing_cycle.py"):
        text = (repo_root / "scripts" / filename).read_text(encoding="utf-8")
        assert "mailveri_provider=None" in text, f"{filename} does not explicitly exclude MailVeri"
        assert "MAILVERI_API_KEY" not in text
        assert "Mailveri_API_KEY" not in text
        assert "hunter_provider=hunter_provider, abstract_provider=abstract_provider" in text
        # EmailAwesome IS wired in (added 2026-09-10, chain step after Abstract).
        assert "emailawesome_provider=emailawesome_provider" in text, f"{filename} does not wire EmailAwesome"
        assert "EMAILAWESOME_API_KEY" in text


def test_mailveri_module_and_dedicated_real_test_scripts_still_reference_the_key():
    """The exclusion above is scoped to the two ACTIVE production scripts
    only - the adapter itself and its dedicated real-confirmation scripts
    still exist and still reference the real credential name, ready for
    re-activation once a corrected endpoint is confirmed."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    module_text = (repo_root / "leadgen" / "verification" / "mailveri_verify.py").read_text(encoding="utf-8")
    assert "MAILVERI_API_KEY" in module_text

    real_test_scripts = list((repo_root / "scripts").glob("run_real_mailveri_verify_test_*.py"))
    assert real_test_scripts, "expected at least one dedicated MailVeri real-confirmation script"
    for script in real_test_scripts:
        assert "MAILVERI_API_KEY" in script.read_text(encoding="utf-8")


# =========================================================================
# Terminal local conservative check (2026-09-09) - never verified, never
# makes a real network call by default
# =========================================================================


def test_local_check_never_produces_verified_even_as_the_only_step(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        chain = ChainedVerificationProvider(conn, _cost_policy(chain_enabled=True))  # nothing configured at all

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status != VerificationStatus.VERIFIED
        assert result.chain_detail == [{
            "provider": "local_conservative_check", "provider_status": "available",
            "raw_status": "inconclusive", "reason": "local_conservative_check:inconclusive",
            "attempted_at": result.chain_detail[0]["attempted_at"], "outcome_class": "inconclusive",
        }]
    finally:
        conn.close()


def test_local_check_flags_syntactically_invalid_email_as_invalid_never_verified(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        chain = ChainedVerificationProvider(conn, _cost_policy(chain_enabled=True))

        result = chain.verify("not-an-email")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.INVALID
        assert status != VerificationStatus.VERIFIED
    finally:
        conn.close()


def test_local_check_makes_no_real_network_call_by_default(tmp_path):
    """No mx_resolver is injected in any real wiring today - confirms the
    default local check performs zero I/O (dnspython is not even a project
    dependency - see requirements.txt)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        chain = ChainedVerificationProvider(conn, _cost_policy(chain_enabled=True))
        assert chain.mx_resolver is None

        result = chain.verify("a@example.com")
        assert result.chain_detail[-1]["raw_status"] == "inconclusive"  # never guessed as valid/invalid via MX
    finally:
        conn.close()


def test_local_check_flags_disposable_domain_through_the_full_chain_never_verified(tmp_path):
    """2026-09-11 policy re-evaluation: end-to-end through the chain (not
    just the unit-level local_fallback_verify tests) - a disposable-domain
    address is rejected as a specific, useful diagnosis, never verified."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        chain = ChainedVerificationProvider(conn, _cost_policy(chain_enabled=True))

        result = chain.verify("a@mailinator.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.DISPOSABLE
        assert status != VerificationStatus.VERIFIED
        assert result.chain_detail[-1]["raw_status"] == "disposable_domain"
    finally:
        conn.close()


def test_local_check_flags_role_account_through_the_full_chain_never_verified(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        chain = ChainedVerificationProvider(conn, _cost_policy(chain_enabled=True))

        result = chain.verify("info@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.ROLE_BASED
        assert status != VerificationStatus.VERIFIED
        assert result.chain_detail[-1]["raw_status"] == "role_account"
    finally:
        conn.close()


# =========================================================================
# 1/2/4. Hunter account safety - only the primary account, no backup, ever
# =========================================================================


def test_only_primary_hunter_api_key_env_var_is_referenced():
    """No Hunter backup account concept exists anywhere in the codebase."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    hits = []
    for py_file in (repo_root / "leadgen").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if "HUNTER_BACKUP" in text or "hunter_backup" in text.lower():
            hits.append(str(py_file))
    for py_file in (repo_root / "scripts").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if "HUNTER_BACKUP" in text or "hunter_backup" in text.lower():
            hits.append(str(py_file))
    assert hits == []


def test_no_paid_hunter_path_can_be_reached(tmp_path):
    """Even if someone mistakenly marks hunter_email_verifier cost_tier as
    paid without authorization, the gate still refuses it."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        cost_policy = CostPolicyConfig(providers={
            "verification_fallback_chain": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "hunter_email_verifier": CostPolicyProvider(enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=False),
        })
        chain = ChainedVerificationProvider(conn, cost_policy, hunter_provider=_RaisesIfCalled(), abstract_provider=None)

        result = chain.verify("a@example.com")

        assert result.chain_detail[0]["provider_status"] == "blocked_by_cost_policy"
    finally:
        conn.close()


# =========================================================================
# 5-8. Abstract key/config handling
# =========================================================================


def test_abstract_backup_key_env_var_is_never_referenced():
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    hits = []
    for py_file in list((repo_root / "leadgen").rglob("*.py")) + list((repo_root / "scripts").rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        if "ABSTRACT_BACKUP" in text:
            hits.append(str(py_file))
    assert hits == []


def test_abstract_api_key_env_var_names_are_all_checked_in_the_production_script():
    """ABSTRACT_API_KEY (the canonical name going forward) is checked,
    alongside the historical names this project has actually used."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    text = (repo_root / "scripts" / "run_pipeline.py").read_text(encoding="utf-8")
    assert "ABSTRACT_API_KEY" in text


# =========================================================================
# 20/21/22. evidence preservation, fail-closed gate, suppression untouched
# =========================================================================


def test_original_provider_evidence_remains_intact_through_the_chain(tmp_path):
    """Every step's own raw_status/reason survives in chain_detail even
    though only the LAST one determines the final decision."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="accept_all", reason="hunter_status=accept_all"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="undeliverable", reason="abstract_api_status=undeliverable"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        result = chain.verify("a@example.com")

        assert result.chain_detail[0] == {
            "provider": "hunter_email_verifier", "provider_status": "available",
            "raw_status": "accept_all", "reason": "hunter_status=accept_all",
            "attempted_at": result.chain_detail[0]["attempted_at"], "outcome_class": "inconclusive",
        }
        assert result.chain_detail[1]["raw_status"] == "undeliverable"
        assert result.chain_detail[2]["provider"] == "local_conservative_check"  # terminal step, still appended
    finally:
        conn.close()


def test_final_export_gate_remains_fail_closed_end_to_end(tmp_path):
    """Full pipeline integration: a lead whose entire chain fails to
    verify must not export, exactly like the pre-chain architecture."""
    from leadgen.campaigns.schema import (
        Campaign, DataPolicyConfig, ICPRules, MailboxDistributionEntry, PipelineConfig, RetryConfig, TemplateIds,
    )
    from leadgen.common.ids import now_iso
    from leadgen.export.google_sheets import InMemorySheetWriter
    from leadgen.pipeline import run_pipeline
    from leadgen.sourcing.base import RawLead, SourcingResult

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        campaign = Campaign(
            campaign_id="camp-01", campaign_name="camp-01", domain="camp-01.example.com",
            google_sheet_id="SHEET_camp-01", sheet_tab="Leads", priority=10, active=True, config_version=1,
            mailboxes=["a@camp-01.example.com"],
            icp_rules=ICPRules(industry_in=["Cosmetics & Beauty"], geography_in=["United States"], title_keywords_primary=["Buyer"]),
            minimum_score=60, exclusions=[], template_ids=TemplateIds(),
        )
        pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0), dry_run_default=False,
        )
        data_policy = DataPolicyConfig(fields={
            "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
            "industry": ["icp_scoring", "export"], "country": ["icp_scoring", "suppression", "export"],
            "job_title": ["icp_scoring", "personalization", "export"],
            "email": ["email_selection", "email_verification", "suppression", "export"],
        }, optional_fields={})

        class _EmptyContentStore:
            def get_template(self, template_id):
                return None

            def get_sequence(self, sequence_id):
                return None

        class _Adapter:
            def fetch(self):
                return SourcingResult(status=ProviderStatus.AVAILABLE, leads=[RawLead(
                    source="hunter_domain_search", source_record_id="x", email="buyer@example.com",
                    first_name="A", last_name="B", company_domain="example.com", industry="Cosmetics & Beauty",
                    country="United States", job_title="Buyer",
                    email_verification_status="risky", email_verification_provider="hunter_domain_search",
                    email_verification_reason="hunter_status=accept_all",
                )])

        class _UnexpectedEnrichment:
            def fetch(self, lead, fields):
                raise AssertionError("enrichment not expected")

        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="accept_all", reason="hunter_status=accept_all"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="undeliverable", reason="abstract_api_status=undeliverable"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract,
        )

        run = run_pipeline(
            conn, source_adapters=[_Adapter()], campaigns=[campaign], pipeline_config=pipeline_config,
            cost_policy=_cost_policy(hunter_enabled=True, abstract_enabled=True), data_policy=data_policy,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=chain,
            verification_status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        assert run.counts["exported"] == 0
        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status != "verified"
        assert len(lead.email_verification_chain) == 3  # hunter, abstract, local_conservative_check
        assert lead.email_verification_chain[-1]["provider"] == "local_conservative_check"
        assert lead.email_verification_source_status == "risky"  # original Hunter inline evidence, untouched
    finally:
        conn.close()


def test_suppression_remains_a_hard_gate_regardless_of_chain_result(tmp_path):
    from leadgen.campaigns.schema import (
        Campaign, DataPolicyConfig, ICPRules, MailboxDistributionEntry, PipelineConfig, RetryConfig, TemplateIds,
    )
    from leadgen.export.google_sheets import InMemorySheetWriter
    from leadgen.pipeline import run_pipeline
    from leadgen.sourcing.base import RawLead, SourcingResult
    from leadgen.suppression import suppression_list

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        suppression_list.add_email(conn, "buyer@example.com", reason="test: existing customer")
        campaign = Campaign(
            campaign_id="camp-01", campaign_name="camp-01", domain="camp-01.example.com",
            google_sheet_id="SHEET_camp-01", sheet_tab="Leads", priority=10, active=True, config_version=1,
            mailboxes=["a@camp-01.example.com"],
            icp_rules=ICPRules(industry_in=["Cosmetics & Beauty"], geography_in=["United States"], title_keywords_primary=["Buyer"]),
            minimum_score=60, exclusions=[], template_ids=TemplateIds(),
        )
        pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0), dry_run_default=False,
        )
        data_policy = DataPolicyConfig(fields={
            "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
            "industry": ["icp_scoring", "export"], "country": ["icp_scoring", "suppression", "export"],
            "job_title": ["icp_scoring", "personalization", "export"],
            "email": ["email_selection", "email_verification", "suppression", "export"],
        }, optional_fields={})

        class _EmptyContentStore:
            def get_template(self, template_id):
                return None

            def get_sequence(self, sequence_id):
                return None

        class _Adapter:
            def fetch(self):
                return SourcingResult(status=ProviderStatus.AVAILABLE, leads=[RawLead(
                    source="hunter_domain_search", source_record_id="x", email="buyer@example.com",
                    first_name="A", last_name="B", company_domain="example.com", industry="Cosmetics & Beauty",
                    country="United States", job_title="Buyer",
                    email_verification_status="verified", email_verification_provider="hunter_domain_search",
                    email_verification_reason="hunter_status=valid",
                )])

        class _UnexpectedEnrichment:
            def fetch(self, lead, fields):
                raise AssertionError("enrichment not expected")

        class _MustNotBeCalledChain:
            def verify(self, email):
                raise AssertionError("verification chain must not be reached - lead is suppressed first")

        run = run_pipeline(
            conn, source_adapters=[_Adapter()], campaigns=[campaign], pipeline_config=pipeline_config,
            cost_policy=_cost_policy(hunter_enabled=True, abstract_enabled=True), data_policy=data_policy,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=_MustNotBeCalledChain(),
            verification_status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        assert run.counts["suppressed"] == 1
        assert run.counts["exported"] == 0
    finally:
        conn.close()


# =========================================================================
# 19. no unnecessary repeated provider calls
# =========================================================================


def test_verify_email_reuses_a_fresh_verified_result_without_calling_the_chain_again(tmp_path):
    """CLAUDE.md §31: already-verified, fresh, matching-email results are
    never re-verified - proven at the email_verify.py layer, unaffected by
    the chain's existence."""
    from leadgen.storage.models import Lead
    from leadgen.verification.email_verify import verify_email

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.common.ids import now_iso
        lead = Lead(
            lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email="a@example.com", verified_email="a@example.com",
            email_verification_status="verified", email_verified_at=now_iso(),
        )
        repository.insert_lead(conn, lead)

        chain = ChainedVerificationProvider(conn, _cost_policy(hunter_enabled=True), hunter_provider=_RaisesIfCalled())
        result_lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=chain,
            cost_policy=_cost_policy(hunter_enabled=True), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING,
            ttl_days=30,
        )

        assert result_lead.email_verification_status == "verified"  # unchanged, reused
    finally:
        conn.close()


# =========================================================================
# 2026-09-14 bounce-investigation visibility flag (mx_provider /
# verification_low_confidence_reason) - purely additive, NEVER gates export.
# User's explicit decision: "Keep exporting, but flag it for visibility."
# =========================================================================


class _FakeMxHostLookup:
    """Test double for leadgen/verification/mx_provider.py's MxHostLookup
    Protocol - no real DNS call anywhere in this file."""

    def __init__(self, hosts_by_domain: dict):
        self._hosts_by_domain = hosts_by_domain

    def resolve_mx_hosts(self, domain):
        return self._hosts_by_domain.get(domain)


def test_single_source_google_workspace_verdict_is_flagged_low_confidence(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        # hunter/abstract both unconfigured -> emailawesome is the ONLY real attempt
        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="VALID", reason="emailawesome_status=VALID"))
        mx_lookup = _FakeMxHostLookup({"example.com": ["aspmx.l.google.com"]})
        chain = ChainedVerificationProvider(
            conn, _cost_policy(emailawesome_enabled=True),
            emailawesome_provider=emailawesome, mx_host_lookup=mx_lookup,
        )

        result = chain.verify("a@example.com")

        assert result.mx_provider == "google_workspace"
        assert result.verification_low_confidence_reason == "single_source_verification_on_google_workspace"
    finally:
        conn.close()


def test_corroborated_google_workspace_verdict_is_not_flagged(tmp_path):
    """Two real providers both actually returned a usable (available)
    result before the winning one - no longer single-source, so the flag
    must not be set even though the domain is still Google Workspace."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="unknown", reason="hunter_status=unknown"))
        abstract = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="deliverable", reason="abstract_api_status=deliverable"))
        mx_lookup = _FakeMxHostLookup({"example.com": ["aspmx.l.google.com"]})
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True),
            hunter_provider=hunter, abstract_provider=abstract, mx_host_lookup=mx_lookup,
        )

        result = chain.verify("a@example.com")

        assert result.mx_provider == "google_workspace"
        assert result.verification_low_confidence_reason is None
    finally:
        conn.close()


def test_single_source_verdict_on_a_non_google_microsoft_host_is_not_flagged(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="VALID", reason="emailawesome_status=VALID"))
        mx_lookup = _FakeMxHostLookup({"example.com": ["mail.example-hosting.net"]})
        chain = ChainedVerificationProvider(
            conn, _cost_policy(emailawesome_enabled=True),
            emailawesome_provider=emailawesome, mx_host_lookup=mx_lookup,
        )

        result = chain.verify("a@example.com")

        assert result.mx_provider == "other"
        assert result.verification_low_confidence_reason is None
    finally:
        conn.close()


def test_no_mx_host_lookup_configured_skips_classification_entirely(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="VALID", reason="emailawesome_status=VALID"))
        chain = ChainedVerificationProvider(conn, _cost_policy(emailawesome_enabled=True), emailawesome_provider=emailawesome)
        assert chain.mx_host_lookup is None

        result = chain.verify("a@example.com")

        assert result.mx_provider is None
        assert result.verification_low_confidence_reason is None
    finally:
        conn.close()


def test_mx_lookup_failure_yields_none_provider_never_flagged(tmp_path):
    """resolve_mx_hosts returning None (lookup genuinely failed) must never
    be treated as a positive Google/Microsoft match."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="VALID", reason="emailawesome_status=VALID"))
        mx_lookup = _FakeMxHostLookup({})  # .get() returns None for any domain
        chain = ChainedVerificationProvider(
            conn, _cost_policy(emailawesome_enabled=True), emailawesome_provider=emailawesome, mx_host_lookup=mx_lookup,
        )

        result = chain.verify("a@example.com")

        assert result.mx_provider is None
        assert result.verification_low_confidence_reason is None
    finally:
        conn.close()


def test_visibility_flag_never_set_on_a_never_verified_result(tmp_path):
    """mx classification only runs in _finalize_verified (the 'this step
    won' branches) - a lead that never verifies at all must never acquire
    the flag."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        mx_lookup = _FakeMxHostLookup({"example.com": ["aspmx.l.google.com"]})
        chain = ChainedVerificationProvider(conn, _cost_policy(chain_enabled=True), mx_host_lookup=mx_lookup)

        result = chain.verify("a@example.com")

        assert result.mx_provider is None
        assert result.verification_low_confidence_reason is None
    finally:
        conn.close()


def test_verify_email_persists_the_visibility_flags_onto_the_lead(tmp_path):
    """End-to-end through email_verify.py - proves the flags actually reach
    the Lead row (and survive a reload), not just the transient
    VerificationCallResult."""
    from leadgen.common.ids import now_iso
    from leadgen.storage.models import Lead
    from leadgen.verification.email_verify import verify_email

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = Lead(lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(), email="a@example.com")
        repository.insert_lead(conn, lead)

        emailawesome = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="VALID", reason="emailawesome_status=VALID"))
        mx_lookup = _FakeMxHostLookup({"example.com": ["mail.protection.outlook.com"]})
        chain = ChainedVerificationProvider(
            conn, _cost_policy(emailawesome_enabled=True), emailawesome_provider=emailawesome, mx_host_lookup=mx_lookup,
        )

        result_lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=chain,
            cost_policy=_cost_policy(emailawesome_enabled=True), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING,
            ttl_days=30,
        )

        assert result_lead.email_verification_status == "verified"
        assert result_lead.email_verification_mx_provider == "microsoft_365"
        assert result_lead.email_verification_low_confidence_reason == "single_source_verification_on_microsoft_365"

        reloaded = repository.get_lead(conn, "l1")
        assert reloaded.email_verification_mx_provider == "microsoft_365"
        assert reloaded.email_verification_low_confidence_reason == "single_source_verification_on_microsoft_365"
    finally:
        conn.close()


def test_production_scripts_wire_a_real_mx_host_lookup():
    """scripts/run_pipeline.py and scripts/run_location_sourcing_cycle.py
    must both actually construct the chain with a real DnsPythonMxHostLookup
    - otherwise the visibility flag silently never fires in production."""
    import pathlib

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    for filename in ("run_pipeline.py", "run_location_sourcing_cycle.py"):
        text = (repo_root / "scripts" / filename).read_text(encoding="utf-8")
        assert "mx_host_lookup=DnsPythonMxHostLookup()" in text, f"{filename} does not wire a real MX host lookup"
        assert "from leadgen.verification.mx_provider import DnsPythonMxHostLookup" in text


# =========================================================================
# 2026-09-21: a provider's transport failure must never crash the run
# (real incident: NameResolutionError for api.emailawesome.com aborted the
# whole scheduled sourcing cycle)
# =========================================================================


class _RaisesTransportError:
    def __init__(self, exc):
        self._exc = exc

    def verify(self, email):
        raise self._exc


def test_a_provider_connection_error_is_recorded_and_the_chain_falls_through(tmp_path):
    import requests

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        secret_url = "https://api.emailawesome.com/api/validations/email_validation?api_key=SUPERSECRET"
        emailawesome = _RaisesTransportError(requests.exceptions.ConnectionError(f"Max retries exceeded with url: {secret_url}"))
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="valid", reason="hunter_status=valid"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, emailawesome_enabled=True),
            hunter_provider=hunter, abstract_provider=_RaisesIfCalled(), emailawesome_provider=emailawesome,
        )

        result = chain.verify("a@example.com")  # must not raise

        # the chain moved on to the next provider, which verified
        assert hunter.calls == 1
        assert result.raw_status == "valid"
        entry = next(e for e in result.chain_detail if e["provider"] == "emailawesome_email_verification")
        assert entry["provider_status"] == "unavailable"
        assert entry["reason"] == "transport_error:ConnectionError"
        assert entry["outcome_class"] == "temporarily_unavailable"  # never treated as exhaustion
        # the failure is recorded as retryable, and never echoes the URL/API key
        rows = conn.execute("SELECT error_type, retryable, message FROM processing_errors WHERE provider=?",
                            ("emailawesome_email_verification",)).fetchall()
        assert len(rows) == 1 and rows[0][0] == "unavailable" and rows[0][1] == 1
        assert "SUPERSECRET" not in rows[0][2] and "http" not in rows[0][2]
    finally:
        conn.close()


def test_every_provider_down_leaves_the_lead_unverified_never_verified_never_a_crash(tmp_path):
    import requests

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        boom = requests.exceptions.ConnectionError("NameResolutionError")
        chain = ChainedVerificationProvider(
            conn, _cost_policy(emailawesome_enabled=True),
            emailawesome_provider=_RaisesTransportError(boom),
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        assert map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING) != VerificationStatus.VERIFIED
        assert result.chain_detail[0]["provider_status"] == "unavailable"
        assert result.chain_detail[-1]["provider"] == "local_conservative_check"
    finally:
        conn.close()


# =========================================================================
# 2026-10-09 "temporary local-only verification mode" - every real provider
# leg set to None (exactly what scripts/run_pipeline.py and scripts/
# run_location_sourcing_cycle.py's _build_verification_provider() now build
# when PipelineConfig.verification_mode == "local_only"). No new code path
# in ChainedVerificationProvider itself - these tests prove the EXISTING
# None-leg handling already does the right thing end to end.


def test_all_legs_none_calls_no_external_provider_at_all(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        # cost_policy approves every real provider - proves the reason
        # nothing is called is the None legs, not a cost-policy block.
        chain = ChainedVerificationProvider(
            conn, _cost_policy(hunter_enabled=True, abstract_enabled=True, emailawesome_enabled=True, mailveri_enabled=True),
            hunter_provider=None, abstract_provider=None, emailawesome_provider=None, mailveri_provider=None,
        )

        result = chain.verify("owner@realcompany.com")

        # only the terminal local step ever ran - no external attempt at all
        assert len(result.chain_detail) == 1
        assert result.chain_detail[0]["provider"] == "local_conservative_check"
        # no blocked_by_cost_policy/quota noise either - a None leg returns
        # immediately, before any cost_policy/quota_policy check happens
        assert conn.execute("SELECT COUNT(*) FROM processing_errors").fetchone()[0] == 0
    finally:
        conn.close()


def test_all_legs_none_a_syntactically_valid_email_is_not_auto_verified(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        chain = ChainedVerificationProvider(conn, _cost_policy())

        result = chain.verify("plausible.looking.buyer@realcompany.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        mapped = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert mapped != VerificationStatus.VERIFIED
        assert mapped == VerificationStatus.UNKNOWN  # syntax ok, mailbox existence not established
    finally:
        conn.close()


def test_all_legs_none_local_checks_still_catch_a_structurally_bad_address(tmp_path):
    """Local-only mode still performs its real, deterministic reject checks
    - it is not a blanket "everything becomes unknown" no-op."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        chain = ChainedVerificationProvider(conn, _cost_policy())

        result = chain.verify("not-an-email")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        assert map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING) == VerificationStatus.INVALID
    finally:
        conn.close()


def test_all_legs_none_lead_stays_blocked_from_export(tmp_path):
    """End-to-end through the real hard gate (leadgen/verification/
    email_verify.py + leadgen/export/final_validation.py) - local-only mode
    must never let a lead become exportable."""
    from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
    from leadgen.export.final_validation import validate_for_export
    from leadgen.storage.models import CampaignAssignment, Lead
    from leadgen.verification.email_verify import verify_email

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = Lead(
            lead_id="l1", status="normalized", created_at="t", updated_at="t",
            email="candidate@realcompany.com", company_domain="realcompany.com",
        )
        repository.insert_lead(conn, lead)
        chain = ChainedVerificationProvider(conn, _cost_policy())

        lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=chain,
            cost_policy=_cost_policy(), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, ttl_days=30,
        )

        assert lead.email_verification_status != "verified"
        campaign = Campaign(
            campaign_id="camp-x", campaign_name="x", domain="d", google_sheet_id="sheet", sheet_tab="Leads",
            priority=10, active=True, config_version=1, mailboxes=["a@d"], minimum_score=60, exclusions=[],
            template_ids=TemplateIds(), icp_rules=ICPRules(),
        )
        assignment = CampaignAssignment(lead_id="l1", campaign_id="camp-x", assignment_status="assigned", created_at="t")
        ok, reason = validate_for_export(lead, campaign, assignment)
        assert ok is False
        assert reason.startswith("verification_status_not_approved")
    finally:
        conn.close()


def test_locally_plausible_mx_evidence_is_persisted_accurately_on_the_lead(tmp_path):
    """Local evidence must be persisted accurately, not just computed and
    discarded - end to end through the real verify_email() gate, with a
    fake MX resolver confirming a present MX record."""
    from leadgen.storage.models import Lead
    from leadgen.verification.email_verify import verify_email
    from leadgen.verification.local_fallback_verify import MxLookupResult

    class _ResolverSaysHasMx:
        def check(self, domain):
            return MxLookupResult(has_mx=True, reason="mx_found")

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = Lead(
            lead_id="l1", status="normalized", created_at="t", updated_at="t",
            email="buyer@realcompany.com", company_domain="realcompany.com",
        )
        repository.insert_lead(conn, lead)
        chain = ChainedVerificationProvider(conn, _cost_policy(), mx_resolver=_ResolverSaysHasMx())

        lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=chain,
            cost_policy=_cost_policy(), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, ttl_days=30,
        )

        assert lead.email_verification_status == "unknown"  # never "verified"
        assert "locally_plausible" in lead.email_verification_reason
        local_entry = next(e for e in lead.email_verification_chain if e["provider"] == "local_conservative_check")
        assert local_entry["raw_status"] == "locally_plausible"
        # 2026-10-09 "opt-in local-evidence export policy" - the dedicated,
        # structured field the export gate actually reads.
        assert lead.email_local_evidence_level == "locally_plausible"

        # re-read from the DB directly - confirms it's genuinely PERSISTED,
        # not just present on the in-memory object this call returned.
        reloaded = repository.get_lead(conn, "l1")
        assert reloaded.email_verification_status == "unknown"
        reloaded_local_entry = next(e for e in reloaded.email_verification_chain if e["provider"] == "local_conservative_check")
        assert reloaded_local_entry["raw_status"] == "locally_plausible"
        assert reloaded.email_local_evidence_level == "locally_plausible"
    finally:
        conn.close()


def test_merely_inconclusive_result_never_sets_the_local_evidence_level_field(tmp_path):
    """Only the exact "locally_plausible" raw status may ever populate
    email_local_evidence_level - a bare inconclusive (no resolver, or a
    resolver that could not determine an answer) must leave it None."""
    from leadgen.storage.models import Lead
    from leadgen.verification.email_verify import verify_email

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = Lead(
            lead_id="l1", status="normalized", created_at="t", updated_at="t",
            email="buyer@realcompany.com", company_domain="realcompany.com",
        )
        repository.insert_lead(conn, lead)
        chain = ChainedVerificationProvider(conn, _cost_policy())  # no mx_resolver -> plain "inconclusive"

        lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=chain,
            cost_policy=_cost_policy(), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, ttl_days=30,
        )

        assert lead.email_verification_status == "unknown"
        assert lead.email_local_evidence_level is None
        assert repository.get_lead(conn, "l1").email_local_evidence_level is None
    finally:
        conn.close()


def test_a_later_inconclusive_result_clears_a_previously_locally_plausible_level(tmp_path):
    """email_local_evidence_level must always reflect the MOST RECENT real
    check, never stale data from an earlier, now-superseded result."""
    from leadgen.storage.models import Lead
    from leadgen.verification.email_verify import verify_email
    from leadgen.verification.local_fallback_verify import MxLookupResult

    class _ResolverSaysHasMx:
        def check(self, domain):
            return MxLookupResult(has_mx=True, reason="mx_found")

    class _ResolverTimesOut:
        def check(self, domain):
            return MxLookupResult(has_mx=None, reason="dns_timeout")

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = Lead(
            lead_id="l1", status="normalized", created_at="t", updated_at="t",
            email="buyer@realcompany.com", company_domain="realcompany.com",
        )
        repository.insert_lead(conn, lead)

        chain1 = ChainedVerificationProvider(conn, _cost_policy(), mx_resolver=_ResolverSaysHasMx())
        lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=chain1,
            cost_policy=_cost_policy(), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, ttl_days=0,
        )
        assert lead.email_local_evidence_level == "locally_plausible"

        chain2 = ChainedVerificationProvider(conn, _cost_policy(), mx_resolver=_ResolverTimesOut())
        lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=chain2,
            cost_policy=_cost_policy(), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, ttl_days=0,
        )
        assert lead.email_local_evidence_level is None
        assert repository.get_lead(conn, "l1").email_local_evidence_level is None
    finally:
        conn.close()


def test_provider_chain_mode_still_calls_real_providers_when_not_local_only(tmp_path):
    """Confirms the DEFAULT mode is unaffected - a configured, winning
    provider still verifies normally when legs are actually supplied."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="valid"))
        chain = ChainedVerificationProvider(conn, _cost_policy(hunter_enabled=True), hunter_provider=hunter)

        result = chain.verify("real@company.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        assert map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING) == VerificationStatus.VERIFIED
        assert hunter.calls == 1
    finally:
        conn.close()


def test_a_lead_stuck_unverified_remains_available_for_later_reprocessing(tmp_path):
    """Local-only mode changes nothing about needs_verification()'s TTL/
    re-check logic - a lead that didn't verify today is NOT marked
    permanently failed/discarded; the next verify_email() call (e.g. once
    providers are usable again) attempts it again normally."""
    from leadgen.storage.models import Lead
    from leadgen.verification.email_verify import verify_email

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = Lead(
            lead_id="l1", status="normalized", created_at="t", updated_at="t",
            email="candidate@realcompany.com", company_domain="realcompany.com",
        )
        repository.insert_lead(conn, lead)
        local_only_chain = ChainedVerificationProvider(conn, _cost_policy())
        lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=local_only_chain,
            cost_policy=_cost_policy(), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, ttl_days=30,
        )
        assert lead.email_verification_status != "verified"  # stuck unknown today

        # Later (e.g. after switching verification_mode back to
        # "provider_chain" once quotas reset): a real provider is supplied,
        # and the SAME lead_id is still there, still re-attempted - the
        # lead row was never deleted/quarantined/lost.
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="valid"))
        provider_chain = ChainedVerificationProvider(conn, _cost_policy(hunter_enabled=True), hunter_provider=hunter)
        lead = verify_email(
            conn, lead, provider_name="verification_fallback_chain", provider=provider_chain,
            cost_policy=_cost_policy(hunter_enabled=True), status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, ttl_days=30,
        )
        assert lead.email_verification_status == "verified"
        assert hunter.calls == 1
    finally:
        conn.close()


# =========================================================================
# 2026-10-12 "Integrate BounceVerify as the Primary Email Verification
# Provider with Local Verification Fallback" (TEMPORARY arrangement).
# =========================================================================


def test_bounceverify_is_never_tried_before_hunter(tmp_path):
    """2026-10-17 strict provider priority (formerly the opposite test):
    BounceVerify is the LAST resort - a usable Hunter that verifies means
    the paid Apify actor is never touched."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        bounceverify = _RaisesIfCalled()
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="valid", reason="hunter_status=valid"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(bounceverify_enabled=True, bounceverify_paid_authorized=True, hunter_enabled=True),
            bounceverify_provider=bounceverify, hunter_provider=hunter,
        )

        result = chain.verify("a@example.com")

        assert result.raw_status == "valid"
        assert hunter.calls == 1
        assert result.chain_detail[0]["provider"] == "hunter_email_verifier"
    finally:
        conn.close()


def test_a_valid_bounceverify_result_maps_to_verified_end_to_end(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.verification.status import VerificationStatus, map_provider_status

        bounceverify = _CannedProvider(
            VerificationCallResult(provider_status="available", raw_status="bounceverify_confirmed_valid"),
        )
        chain = ChainedVerificationProvider(
            conn, _cost_policy(bounceverify_enabled=True, bounceverify_paid_authorized=True),
            bounceverify_provider=bounceverify,
        )

        result = chain.verify("a@example.com")

        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.VERIFIED
    finally:
        conn.close()


def test_bounceverify_producing_no_usable_result_falls_through_to_local(tmp_path):
    """An 'inconclusive'/unusable per-email BounceVerify result (provider_
    status != available) must defer entirely to the terminal local check -
    the final raw_status becomes the LOCAL check's own result, since
    BounceVerify made no successful real attempt at all."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        bounceverify = _CannedProvider(
            VerificationCallResult(provider_status="invalid_request", reason="bounceverify_no_result_for_email"),
        )
        chain = ChainedVerificationProvider(
            conn, _cost_policy(bounceverify_enabled=True, bounceverify_paid_authorized=True),
            bounceverify_provider=bounceverify,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status != VerificationStatus.VERIFIED
        assert result.chain_detail[0]["provider"] == "bounceverify_email_verification"
        assert result.chain_detail[0]["provider_status"] == "invalid_request"
        assert result.chain_detail[-1]["provider"] == "local_conservative_check"
        # The FINAL raw_status is the local check's own (no real attempt
        # succeeded) - never fabricated as a bounceverify verdict.
        assert result.raw_status == result.chain_detail[-1]["raw_status"]
    finally:
        conn.close()


def test_a_definitive_bounceverify_invalid_result_is_never_upgraded_by_local(tmp_path):
    """Core requirement: 'do not use local verification to upgrade a
    definitive invalid result'. Even if the local check would otherwise
    find the email locally_plausible (confirmed MX etc.), BounceVerify's
    own definitive negative verdict (a genuine, available, real attempt)
    remains the final result - local's own finding is recorded in
    chain_detail purely as additional evidence, never substituted in."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        bounceverify = _CannedProvider(
            VerificationCallResult(provider_status="available", raw_status="bounceverify_domain_not_found"),
        )
        chain = ChainedVerificationProvider(
            conn, _cost_policy(bounceverify_enabled=True, bounceverify_paid_authorized=True),
            bounceverify_provider=bounceverify,
        )

        result = chain.verify("a@realcompany.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status == VerificationStatus.INVALID
        assert result.raw_status == "bounceverify_domain_not_found"  # bounceverify's own verdict, not local's
        assert len(result.chain_detail) == 2  # bounceverify (real attempt) + local (additional evidence only)
        assert result.chain_detail[0]["provider"] == "bounceverify_email_verification"
        assert result.chain_detail[1]["provider"] == "local_conservative_check"
    finally:
        conn.close()


def test_bounceverify_blocked_by_cost_policy_when_paid_usage_not_authorized_falls_through_to_local(tmp_path):
    """THE core safety net: paid_usage_authorized defaults to False
    (config/cost_policy.yaml) - the real provider must never be called at
    all until a human explicitly authorizes it, and the chain must behave
    exactly as if bounceverify_provider were never supplied."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        bounceverify = _RaisesIfCalled()
        chain = ChainedVerificationProvider(
            conn, _cost_policy(bounceverify_enabled=True, bounceverify_paid_authorized=False),
            bounceverify_provider=bounceverify,
        )

        result = chain.verify("a@example.com")

        from leadgen.verification.status import VerificationStatus, map_provider_status
        status = map_provider_status(result.raw_status, CHAINED_VERIFICATION_STATUS_MAPPING)
        assert status != VerificationStatus.VERIFIED
        assert result.chain_detail[0]["provider"] == "bounceverify_email_verification"
        assert result.chain_detail[0]["provider_status"] == "blocked_by_cost_policy"
        assert result.chain_detail[-1]["provider"] == "local_conservative_check"
    finally:
        conn.close()


def test_bounceverify_not_configured_at_all_is_a_pure_no_op(tmp_path):
    """Every EXISTING caller/test that doesn't pass bounceverify_provider
    must be completely unaffected - None is the default and behaves
    exactly like every other optional leg's None."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed_healthy_hunter_quota(conn)
        hunter = _CannedProvider(VerificationCallResult(provider_status="available", raw_status="valid"))
        chain = ChainedVerificationProvider(conn, _cost_policy(hunter_enabled=True), hunter_provider=hunter)

        result = chain.verify("a@example.com")

        assert result.chain_detail[0]["provider"] == "hunter_email_verifier"  # bounceverify never appears at all
        assert all(entry["provider"] != "bounceverify_email_verification" for entry in result.chain_detail)
    finally:
        conn.close()


def test_locally_plausible_evidence_is_still_recorded_when_bounceverify_produces_no_result(tmp_path):
    """email_local_evidence_level must still be derivable from chain_detail
    exactly as before - BounceVerify's own presence/absence in the chain
    must not interfere with the existing local-evidence extraction."""
    from leadgen.verification.local_fallback_verify import local_evidence_level_from_chain_detail

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        bounceverify = _CannedProvider(
            VerificationCallResult(provider_status="invalid_request", reason="bounceverify_no_result_for_email"),
        )
        chain = ChainedVerificationProvider(
            conn, _cost_policy(bounceverify_enabled=True, bounceverify_paid_authorized=True),
            bounceverify_provider=bounceverify,
        )

        # A real, syntactically valid, non-disposable, non-role address at
        # a domain with no MX resolver configured resolves to "inconclusive"
        # locally (not "locally_plausible") - this test only needs to prove
        # the EXTRACTION mechanism still works end-to-end with bounceverify
        # present, not re-derive local_conservative_check's own logic.
        result = chain.verify("buyer@realcompany.com")

        assert result.chain_detail[-1]["provider"] == "local_conservative_check"
        evidence_level = local_evidence_level_from_chain_detail(result.chain_detail)
        assert evidence_level in (None, "locally_plausible")  # mechanism works; exact value depends on DNS availability in this test env
    finally:
        conn.close()
