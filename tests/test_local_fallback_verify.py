"""Real, offline tests for leadgen/verification/local_fallback_verify.py —
the terminal, zero-cost, NEVER-verified step of the verification chain
(this task's §8 Step 5). See that module's docstring for the hard rule this
enforces: local syntax/MX/disposable/role-account checks can never
establish mailbox-level deliverability and must never be presented as
equivalent to real verification — CLAUDE.md §12A explicitly names syntax,
domain existence, and MX records as INSUFFICIENT for `verified`.

2026-09-11 policy re-evaluation added disposable-domain and role-account
detection (deterministic REJECT signals only, never positive evidence) —
tests below cover both, alongside the pre-existing syntax/MX coverage.
"""

from __future__ import annotations

from leadgen.verification.local_fallback_verify import (
    LOCAL_CHECK_STATUS_MAPPING,
    CachingMxResolver,
    MxLookupResult,
    local_conservative_check,
)
from leadgen.verification.status import VerificationStatus, map_provider_status


def test_no_mapping_target_is_ever_verified():
    """Structural guarantee: scan every value this module's mapping can
    produce - none of them is "verified"."""
    assert "verified" not in LOCAL_CHECK_STATUS_MAPPING.values()


def test_well_formed_email_with_no_resolver_is_inconclusive_never_valid():
    result = local_conservative_check("a@example.com")
    assert result == "inconclusive"
    status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN
    assert status != VerificationStatus.VERIFIED


def test_malformed_email_is_syntax_invalid():
    for bad in ["not-an-email", "a@", "@example.com", "a b@example.com", ""]:
        result = local_conservative_check(bad)
        assert result == "syntax_invalid", f"{bad!r} should be syntax_invalid, got {result!r}"
        status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
        assert status == VerificationStatus.INVALID


class _ResolverSaysNoMx:
    def check(self, domain):
        return MxLookupResult(has_mx=False, reason="no_mx_records")


class _ResolverSaysDomainNotFound:
    def check(self, domain):
        return MxLookupResult(has_mx=False, reason="domain_not_found")


class _ResolverSaysHasMx:
    def check(self, domain):
        return MxLookupResult(has_mx=True, reason="mx_found")


class _ResolverTimesOut:
    def check(self, domain):
        return MxLookupResult(has_mx=None, reason="dns_timeout")


class _ResolverUnavailable:
    def check(self, domain):
        return MxLookupResult(has_mx=None, reason="resolver_unavailable")


def test_injected_resolver_confirming_no_mx_is_invalid():
    result = local_conservative_check("a@example.com", mx_resolver=_ResolverSaysNoMx())
    assert result == "no_mx_record"
    status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
    assert status == VerificationStatus.INVALID


def test_injected_resolver_confirming_domain_not_found_is_also_no_mx_record():
    result = local_conservative_check("a@example.com", mx_resolver=_ResolverSaysDomainNotFound())
    assert result == "no_mx_record"


def test_injected_resolver_confirming_mx_exists_is_locally_plausible_never_verified():
    """2026-10-09: a confirmed-present MX record is now a more specific
    label ('locally_plausible') than a bare 'inconclusive' - but it must
    STILL map to `unknown`, never anything stronger (CLAUDE.md §12A names
    MX records by name as insufficient for `verified`)."""
    result = local_conservative_check("a@example.com", mx_resolver=_ResolverSaysHasMx())
    assert result == "locally_plausible"
    status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN
    assert status != VerificationStatus.VERIFIED


def test_dns_timeout_is_a_distinct_inconclusive_reason_not_a_false_invalid():
    result = local_conservative_check("a@example.com", mx_resolver=_ResolverTimesOut())
    assert result == "inconclusive_dns_timeout"
    status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN
    assert status != VerificationStatus.INVALID
    assert status != VerificationStatus.VERIFIED


def test_resolver_unavailable_is_a_distinct_inconclusive_reason_not_a_false_invalid():
    result = local_conservative_check("a@example.com", mx_resolver=_ResolverUnavailable())
    assert result == "inconclusive_resolver_unavailable"
    status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
    assert status == VerificationStatus.UNKNOWN
    assert status != VerificationStatus.INVALID
    assert status != VerificationStatus.VERIFIED


def test_default_call_has_no_resolver_dependency():
    """No new project dependency (e.g. dnspython) is required for the
    default path - confirms mx_resolver=None is a genuinely optional,
    injected concern, not silently required."""
    import inspect

    sig = inspect.signature(local_conservative_check)
    assert sig.parameters["mx_resolver"].default is None


# --- 2026-10-09 CachingMxResolver -----------------------------------------


class _CountingResolver:
    def __init__(self, result: MxLookupResult):
        self.result = result
        self.calls = 0

    def check(self, domain):
        self.calls += 1
        return self.result


def test_caching_resolver_only_calls_the_wrapped_resolver_once_per_domain():
    inner = _CountingResolver(MxLookupResult(has_mx=True, reason="mx_found"))
    cached = CachingMxResolver(inner)

    r1 = cached.check("example.com")
    r2 = cached.check("example.com")
    r3 = cached.check("example.com")

    assert r1 == r2 == r3 == MxLookupResult(has_mx=True, reason="mx_found")
    assert inner.calls == 1


def test_caching_resolver_calls_separately_for_different_domains():
    inner = _CountingResolver(MxLookupResult(has_mx=True, reason="mx_found"))
    cached = CachingMxResolver(inner)

    cached.check("a.com")
    cached.check("b.com")
    cached.check("a.com")

    assert inner.calls == 2


def test_caching_resolver_integrates_with_local_conservative_check():
    inner = _CountingResolver(MxLookupResult(has_mx=True, reason="mx_found"))
    cached = CachingMxResolver(inner)

    result1 = local_conservative_check("first@company.com", mx_resolver=cached)
    result2 = local_conservative_check("second@company.com", mx_resolver=cached)

    assert result1 == result2 == "locally_plausible"
    assert inner.calls == 1  # same domain, second lookup served from cache


# =========================================================================
# 2026-09-11 policy re-evaluation: disposable-domain / role-account
# detection - deterministic REJECT signals only, never positive evidence
# =========================================================================


def test_well_known_disposable_domain_is_flagged_never_verified():
    for email in ["a@mailinator.com", "test@10minutemail.com", "x@guerrillamail.com", "y@YOPMAIL.COM"]:
        result = local_conservative_check(email)
        assert result == "disposable_domain", f"{email!r} should be disposable_domain, got {result!r}"
        status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
        assert status == VerificationStatus.DISPOSABLE
        assert status != VerificationStatus.VERIFIED


def test_similar_but_different_domain_is_not_falsely_flagged_disposable():
    """Substring false-positive guard: "notmailinator.com" must not match
    just because it contains "mailinator.com"."""
    result = local_conservative_check("a@notmailinator.com")
    assert result != "disposable_domain"


def test_common_role_account_local_parts_are_flagged_never_verified():
    for email in ["info@example.com", "Support@example.com", "noreply@example.com", "admin@example.com"]:
        result = local_conservative_check(email)
        assert result == "role_account", f"{email!r} should be role_account, got {result!r}"
        status = map_provider_status(result, LOCAL_CHECK_STATUS_MAPPING)
        assert status == VerificationStatus.ROLE_BASED
        assert status != VerificationStatus.VERIFIED


def test_local_part_merely_containing_a_role_word_is_not_falsely_flagged():
    """Substring false-positive guard: "information@" must not match just
    because it contains "info" - only an exact local-part match counts."""
    result = local_conservative_check("information@example.com")
    assert result != "role_account"


def test_disposable_domain_check_runs_before_mx_check():
    """A disposable domain is rejected even if an injected resolver would
    otherwise report it has a valid MX record - the disposable-domain fact
    is the more specific, more useful signal."""
    result = local_conservative_check("a@mailinator.com", mx_resolver=_ResolverSaysHasMx())
    assert result == "disposable_domain"


def test_no_mapping_target_is_ever_verified_including_new_statuses():
    """Re-assert the structural guarantee after this task's additions -
    still no "verified" anywhere in the mapping, including the new
    2026-10-09 locally_plausible/inconclusive_* entries."""
    assert set(LOCAL_CHECK_STATUS_MAPPING.keys()) == {
        "syntax_invalid", "no_mx_record", "disposable_domain", "role_account",
        "locally_plausible", "inconclusive", "inconclusive_dns_timeout", "inconclusive_resolver_unavailable",
    }
    assert "verified" not in LOCAL_CHECK_STATUS_MAPPING.values()
    assert set(LOCAL_CHECK_STATUS_MAPPING.values()) <= {"invalid", "disposable", "role_based", "unknown"}
