"""Real tests for leadgen/verification/bounceverify_verify.py (2026-10-12
"Integrate BounceVerify as the Primary Email Verification Provider with
Local Verification Fallback").

Every ApifyRunner here is a fake implementing exactly the
leadgen.sourcing.apify_company_discovery.ApifyRunner protocol - no real
Apify/network call anywhere in this file, per this task's explicit "mock
Apify responses in automated tests, do not spend Apify credits for
routine unit tests."
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.verification.bounceverify_verify import (
    BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING,
    BounceVerifyConfig,
    BounceVerifyProvider,
)
from leadgen.verification.status import VerificationStatus, map_provider_status

_ACTOR_ID = "bounceverify~bounceverify-email-verifier"


class _FakeRunner:
    def __init__(self, *, result=None, raises=None):
        self.result = result
        self.raises = raises
        self.calls: list[dict] = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append({
            "actor_id": actor_id, "actor_input": actor_input,
            "max_items": max_items, "max_total_charge_usd": max_total_charge_usd,
        })
        if self.raises is not None:
            raise self.raises
        return self.result


def _config(max_total_charge_usd=0.01) -> BounceVerifyConfig:
    return BounceVerifyConfig(actor_id=_ACTOR_ID, max_total_charge_usd=max_total_charge_usd)


def _valid_item(email="a@example.com", **overrides):
    item = {
        "email": email, "status": "valid", "score": 85,
        "syntax_valid": True, "domain_exists": True, "mx_found": True, "smtp_valid": True,
        "is_catch_all": False, "is_disposable": False, "is_role_based": False, "is_free_provider": False,
        "risk_type": None, "mx_records": ["mx1.example.com"], "reason": "SMTP mailbox exists",
        "did_you_mean": None, "verified_at": "2026-10-12T00:00:00.000Z",
    }
    item.update(overrides)
    return item


# --- invocation shape: exactly one email per call, through the existing Apify integration ---


def test_verify_sends_exactly_one_email_per_call():
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[_valid_item("a@example.com")]))
    provider = BounceVerifyProvider(runner, _config())

    provider.verify("a@example.com")

    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["actor_id"] == _ACTOR_ID
    assert call["actor_input"]["emails"] == ["a@example.com"]
    assert call["max_items"] == 1


def test_skip_invalid_syntax_is_passed_true_to_avoid_unnecessary_charges():
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[_valid_item("a@example.com")]))
    provider = BounceVerifyProvider(runner, _config())

    provider.verify("a@example.com")

    assert runner.calls[0]["actor_input"]["skipInvalidSyntax"] is True


def test_the_configured_max_total_charge_usd_is_passed_through_unchanged():
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[_valid_item()]))
    provider = BounceVerifyProvider(runner, _config(max_total_charge_usd=0.02))

    provider.verify("a@example.com")

    assert runner.calls[0]["max_total_charge_usd"] == 0.02


# --- a valid, usable result is mapped correctly ---


def test_a_confirmed_valid_result_maps_to_verified():
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[_valid_item("a@example.com")]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.AVAILABLE.value
    assert result.raw_status == "bounceverify_confirmed_valid"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.VERIFIED


def test_status_valid_alone_without_smtp_valid_is_not_enough_to_confirm():
    """CLAUDE.md §12A / this task's explicit instruction: do not assume the
    actor's output means verified unless the documented result actually
    supports it - status=="valid" alone, with smtp_valid not True, must
    not be treated as a confirmed verdict."""
    item = _valid_item(smtp_valid=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.raw_status != "bounceverify_confirmed_valid"


# --- definitive negative results are mapped correctly, never upgraded ---


def test_syntax_invalid_maps_to_invalid():
    item = _valid_item(syntax_valid=False, status=None, smtp_valid=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.AVAILABLE.value
    assert result.raw_status == "bounceverify_syntax_invalid"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.INVALID


def test_domain_not_found_maps_to_invalid():
    item = _valid_item(domain_exists=False, mx_found=None, smtp_valid=None, status=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.raw_status == "bounceverify_domain_not_found"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.INVALID


def test_no_mx_record_maps_to_invalid():
    item = _valid_item(mx_found=False, smtp_valid=None, status=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.raw_status == "bounceverify_no_mx_record"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.INVALID


def test_smtp_invalid_maps_to_invalid():
    item = _valid_item(smtp_valid=False, status=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.raw_status == "bounceverify_smtp_invalid"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.INVALID


def test_disposable_maps_to_disposable():
    item = _valid_item(is_disposable=True, smtp_valid=None, status=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.raw_status == "bounceverify_disposable"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.DISPOSABLE


def test_role_based_maps_to_role_based():
    item = _valid_item(is_role_based=True, smtp_valid=None, status=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.raw_status == "bounceverify_role_based"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.ROLE_BASED


def test_catch_all_maps_to_risky_not_verified():
    item = _valid_item(is_catch_all=True, smtp_valid=None, status=None)
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.raw_status == "bounceverify_catch_all"
    assert map_provider_status(result.raw_status, BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING) == VerificationStatus.RISKY


def test_only_confirmed_valid_is_ever_verified_in_the_mapping():
    for key, target in BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING.items():
        if key != "bounceverify_confirmed_valid":
            assert target != "verified", f"{key!r} must never map to verified"


# --- actor startup/execution failure, timeout, network error -> fallback-eligible ---


def test_a_transport_exception_is_not_available_never_verified():
    runner = _FakeRunner(raises=ConnectionError("dns failed"))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status != ProviderStatus.AVAILABLE.value
    assert result.raw_status is None


def test_a_timeout_exception_is_not_available_never_verified():
    runner = _FakeRunner(raises=TimeoutError("timed out"))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAVAILABLE.value


def test_a_non_201_http_status_is_classified_and_never_verified():
    runner = _FakeRunner(result=ApifyRunResult(status_code=500, items=None))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAVAILABLE.value
    assert result.raw_status is None


def test_a_401_is_unauthorized():
    runner = _FakeRunner(result=ApifyRunResult(status_code=401, items=None))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.UNAUTHORIZED.value


def test_a_402_or_429_is_quota_exhausted():
    for code in (402, 429):
        runner = _FakeRunner(result=ApifyRunResult(status_code=code, items=None))
        provider = BounceVerifyProvider(runner, _config())

        result = provider.verify("a@example.com")

        assert result.provider_status == ProviderStatus.QUOTA_EXHAUSTED.value


# --- missing/malformed actor output -> fallback-eligible ---


def test_empty_dataset_is_not_available():
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status != ProviderStatus.AVAILABLE.value
    assert result.reason == "bounceverify_no_result_for_email"


def test_none_items_is_not_available():
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=None))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status != ProviderStatus.AVAILABLE.value


def test_a_result_for_a_completely_different_email_in_a_multi_item_dataset_is_not_available():
    """skipInvalidSyntax filtering/odd dataset shape could return items
    that don't include ours - must never attribute a WRONG email's
    result to the one we asked about."""
    runner = _FakeRunner(result=ApifyRunResult(
        status_code=201, items=[_valid_item("someone-else@example.com"), _valid_item("another@example.com")],
    ))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status != ProviderStatus.AVAILABLE.value


def test_a_single_item_result_is_tolerated_even_if_the_email_field_is_missing_or_odd():
    """A single-email run with a missing/differently-cased echo of the
    email field is still usable - not discarded just because the exact
    string didn't round-trip."""
    item = _valid_item("A@EXAMPLE.COM")
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status == ProviderStatus.AVAILABLE.value
    assert result.raw_status == "bounceverify_confirmed_valid"


def test_no_definitive_signal_in_an_otherwise_well_formed_item_is_not_available():
    """Every documented boolean present but genuinely ambiguous (none of
    the confident positive/negative combinations match) - must defer to
    local, never invent/guess a verdict from the undocumented status
    vocabulary."""
    item = {
        "email": "a@example.com", "status": "something_undocumented", "score": 50,
        "syntax_valid": True, "domain_exists": True, "mx_found": True, "smtp_valid": True,
        "is_catch_all": False, "is_disposable": False, "is_role_based": False,
    }
    runner = _FakeRunner(result=ApifyRunResult(status_code=201, items=[item]))
    provider = BounceVerifyProvider(runner, _config())

    result = provider.verify("a@example.com")

    assert result.provider_status != ProviderStatus.AVAILABLE.value
    assert result.reason == "bounceverify: no definitive signal in documented fields"


# --- secrets are never exposed ---


def test_no_reason_string_ever_contains_the_api_token():
    """BounceVerifyProvider never sees/holds the raw token itself (it only
    holds the runner) - confirms no scenario's reason string could ever
    leak one, across every real failure/success path exercised above."""
    secret = "sk_live_SECRET_TOKEN_VALUE_12345"
    scenarios = [
        ApifyRunResult(status_code=201, items=[_valid_item()]),
        ApifyRunResult(status_code=500, items=None),
        ApifyRunResult(status_code=401, items=None),
        ApifyRunResult(status_code=201, items=[]),
    ]
    for scenario in scenarios:
        runner = _FakeRunner(result=scenario)
        provider = BounceVerifyProvider(runner, _config())
        result = provider.verify("a@example.com")
        assert secret not in (result.reason or "")

    runner = _FakeRunner(raises=ConnectionError(f"failed using token {secret}"))
    provider = BounceVerifyProvider(runner, _config())
    result = provider.verify("a@example.com")
    assert secret not in (result.reason or "")  # only the exception TYPE is recorded, never its message


# --- independence across calls (no shared/corrupting state) ---


def test_one_emails_failure_does_not_affect_a_subsequent_emails_result():
    class _SequencedRunner:
        def __init__(self):
            self.calls = 0

        def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("transient")
            return ApifyRunResult(status_code=201, items=[_valid_item(actor_input["emails"][0])])

    runner = _SequencedRunner()
    provider = BounceVerifyProvider(runner, _config())

    first = provider.verify("fails@example.com")
    second = provider.verify("succeeds@example.com")

    assert first.provider_status == ProviderStatus.UNAVAILABLE.value
    assert second.provider_status == ProviderStatus.AVAILABLE.value
    assert second.raw_status == "bounceverify_confirmed_valid"
