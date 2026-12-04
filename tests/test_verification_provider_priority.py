"""2026-10-17 "strict email verification provider priority" requirement.

Order: EmailAwesome -> Hunter verifier -> Abstract -> MailVeri -> (gate) ->
BounceVerify (paid Apify actor, LAST RESORT) -> local conservative check.

BounceVerify may be tried only when every configured provider before it
ended THIS email's attempt in evidence-backed quota exhaustion or "not
authorized". Fakes only - no real HTTP call, no real Apify credential, no
paid verification anywhere in this file.
"""

from __future__ import annotations

from datetime import datetime, timezone

from leadgen.campaigns.schema import ApifyPaidBudgetConfig, CostPolicyConfig, CostPolicyProvider
from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.bounceverify_verify import BounceVerifyConfig, BounceVerifyProvider
from leadgen.verification.chained_verification import ChainedVerificationProvider, classify_chain_entry
from leadgen.verification.email_verify import VerificationCallResult
from leadgen.verification.provider_usage import summarize_verification_provider_usage

EA = "emailawesome_email_verification"
HUNTER = "hunter_email_verifier"
ABSTRACT = "abstract_api_email_verification"
BV = "bounceverify_email_verification"


class _Canned:
    def __init__(self, result: VerificationCallResult):
        self.result = result
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        return self.result


class _MustNotBeCalled:
    def __init__(self):
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        raise AssertionError("the paid Apify verification actor must not have been called")


class _RaisesConnectionError:
    def verify(self, email):
        raise ConnectionError("simulated network failure")


def _r(status, raw=None, reason="r"):
    return VerificationCallResult(provider_status=status, raw_status=raw, reason=reason)


def _free(**_):
    return CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)


def _cost_policy(*, include=(EA, HUNTER, ABSTRACT), bounceverify_authorized=True) -> CostPolicyConfig:
    providers = {"verification_fallback_chain": _free()}
    for name in include:
        providers[name] = _free()
    if HUNTER in include:
        providers[HUNTER] = CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            quota_pools=["searches", "verifications"], quota_account="hunter",
        )
    providers[BV] = CostPolicyProvider(
        enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=bounceverify_authorized,
    )
    return CostPolicyConfig(providers=providers)


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _hunter_quota(conn, *, exhausted: bool):
    used = 50 if exhausted else 1
    repository.set_quota_pool(conn, "hunter", "searches", used=used, limit_value=50, source="test")
    repository.set_quota_pool(conn, "hunter", "verifications", used=used * 2, limit_value=100, source="test")


def _bv_gate_entry(result):
    return next(e for e in result.chain_detail if e["provider"] == BV)


# --- order -----------------------------------------------------------------


def test_emailawesome_is_used_before_apify_verification(tmp_path):
    conn = _db(tmp_path)
    try:
        ea = _Canned(_r("available", "VALID"))
        bv = _MustNotBeCalled()
        chain = ChainedVerificationProvider(conn, _cost_policy(include=(EA,)), emailawesome_provider=ea, bounceverify_provider=bv)

        result = chain.verify("a@example.com")

        assert ea.calls == 1 and bv.calls == 0
        assert result.raw_status == "VALID"
        assert [e["provider"] for e in result.chain_detail] == [EA]
    finally:
        conn.close()


def test_apify_is_not_called_while_emailawesome_returns_definitive_results(tmp_path):
    """A usable EmailAwesome saying INVALID is a real answer - the paid
    actor must never be asked for a second opinion."""
    conn = _db(tmp_path)
    try:
        ea = _Canned(_r("available", "INVALID"))
        bv = _MustNotBeCalled()
        chain = ChainedVerificationProvider(conn, _cost_policy(include=(EA,)), emailawesome_provider=ea, bounceverify_provider=bv)

        result = chain.verify("a@example.com")

        assert bv.calls == 0
        gate = _bv_gate_entry(result)
        assert gate["provider_status"] == "not_eligible"
        assert gate["reason"] == f"apify_verification_not_eligible:{EA}=definitive"
        assert gate["outcome_class"] == "skipped_priority_gate"
    finally:
        conn.close()


def test_other_providers_are_attempted_in_order_after_emailawesome(tmp_path):
    conn = _db(tmp_path)
    try:
        _hunter_quota(conn, exhausted=False)
        chain = ChainedVerificationProvider(
            conn, _cost_policy(),
            emailawesome_provider=_Canned(_r("quota_exhausted", reason="emailawesome_job_status=BILLING_BLOCKED")),
            hunter_provider=_Canned(_r("available", "unknown")),
            abstract_provider=_Canned(_r("available", "undeliverable")),
            bounceverify_provider=_MustNotBeCalled(),
        )

        result = chain.verify("a@example.com")

        assert [e["provider"] for e in result.chain_detail][:3] == [EA, HUNTER, ABSTRACT]
    finally:
        conn.close()


# --- when Apify becomes eligible -----------------------------------------


def test_apify_called_only_after_every_other_configured_provider_is_exhausted_or_unauthorized(tmp_path):
    conn = _db(tmp_path)
    try:
        _hunter_quota(conn, exhausted=True)  # observed pool below threshold -> evidence-backed exhaustion
        ea = _Canned(_r("quota_exhausted", reason="emailawesome_job_status=BILLING_BLOCKED"))
        hunter = _Canned(_r("available", "valid"))  # never reached: blocked by its own quota gate
        abstract = _Canned(_r("available", "deliverable"))  # never reached: not authorized (absent from cost policy)
        bv = _Canned(_r("available", "bounceverify_confirmed_valid"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA, HUNTER)),
            emailawesome_provider=ea, hunter_provider=hunter, abstract_provider=abstract, bounceverify_provider=bv,
        )

        result = chain.verify("a@example.com")

        assert bv.calls == 1
        assert hunter.calls == 0 and abstract.calls == 0
        assert result.raw_status == "bounceverify_confirmed_valid"
        outcomes = {e["provider"]: e["outcome_class"] for e in result.chain_detail}
        assert outcomes[EA] == "quota_exhausted"
        assert outcomes[HUNTER] == "quota_exhausted"
        assert outcomes[ABSTRACT] == "not_authorized"
    finally:
        conn.close()


def test_rejected_credentials_count_as_unavailable_for_further_verification(tmp_path):
    conn = _db(tmp_path)
    try:
        bv = _Canned(_r("available", "bounceverify_smtp_invalid"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("unauthorized", reason="emailawesome_http_401")), bounceverify_provider=bv,
        )
        chain.verify("a@example.com")
        assert bv.calls == 1
    finally:
        conn.close()


def test_an_inconclusive_result_alone_does_not_mark_a_provider_exhausted(tmp_path):
    conn = _db(tmp_path)
    try:
        bv = _MustNotBeCalled()
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("available", "UNKNOWN")), bounceverify_provider=bv,
        )

        result = chain.verify("a@example.com")

        assert bv.calls == 0
        assert classify_chain_entry(result.chain_detail[0]) == "inconclusive"
        assert _bv_gate_entry(result)["reason"].endswith(f"{EA}=inconclusive")
    finally:
        conn.close()


def test_a_per_email_invalid_request_is_inconclusive_not_exhaustion(tmp_path):
    conn = _db(tmp_path)
    try:
        bv = _MustNotBeCalled()
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("invalid_request", reason="submit_http_400")), bounceverify_provider=bv,
        )
        result = chain.verify("a@example.com")
        assert bv.calls == 0
        assert _bv_gate_entry(result)["reason"].endswith(f"{EA}=inconclusive")
    finally:
        conn.close()


def test_a_temporary_provider_error_is_not_treated_as_permanent_exhaustion(tmp_path):
    conn = _db(tmp_path)
    try:
        bv = _MustNotBeCalled()
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("unavailable", reason="emailawesome_http_503")), bounceverify_provider=bv,
        )
        result = chain.verify("a@example.com")
        assert bv.calls == 0
        assert result.chain_detail[0]["outcome_class"] == "temporarily_unavailable"
        assert _bv_gate_entry(result)["reason"].endswith(f"{EA}=temporarily_unavailable")
    finally:
        conn.close()


def test_a_transport_exception_is_not_treated_as_permanent_exhaustion(tmp_path):
    conn = _db(tmp_path)
    try:
        bv = _MustNotBeCalled()
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)), emailawesome_provider=_RaisesConnectionError(), bounceverify_provider=bv,
        )
        result = chain.verify("a@example.com")
        assert bv.calls == 0
        assert _bv_gate_entry(result)["reason"].endswith(f"{EA}=temporarily_unavailable")
    finally:
        conn.close()


def test_unknown_provider_status_blocks_automatic_apify_verification(tmp_path):
    """Hunter is configured but its quota pool has never been observed -
    there is no reliable evidence either way, so Apify must not run."""
    conn = _db(tmp_path)
    try:
        bv = _MustNotBeCalled()
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA, HUNTER)),
            emailawesome_provider=_Canned(_r("quota_exhausted")),
            hunter_provider=_Canned(_r("available", "valid")),
            bounceverify_provider=bv,
        )
        result = chain.verify("a@example.com")
        assert bv.calls == 0
        assert _bv_gate_entry(result)["reason"].endswith(f"{HUNTER}=status_unknown")
    finally:
        conn.close()


def test_unconfigured_providers_never_block_the_last_resort(tmp_path):
    """A provider with no credential (leg None) is never called and never
    blocks - only CONFIGURED providers must prove exhaustion."""
    conn = _db(tmp_path)
    try:
        bv = _Canned(_r("available", "bounceverify_confirmed_valid"))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("quota_exhausted")), hunter_provider=None, abstract_provider=None,
            bounceverify_provider=bv,
        )
        chain.verify("a@example.com")
        assert bv.calls == 1
    finally:
        conn.close()


# --- Apify's own budget/circuit breaker still applies -------------------


class _FakeInnerRunner:
    def __init__(self):
        self.calls = 0

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls += 1
        return ApifyRunResult(status_code=201, items=[{"email": "a@example.com", "status": "valid", "smtp_valid": True}])


def _budget(**overrides):
    defaults = dict(
        account_label="apify_3", enabled=True, period_start_date="2026-10-16", period_length_days=31,
        monthly_budget_usd=19.0, reserve_usd=4.0, max_spend_per_actor_run_usd=0.25,
        max_spend_per_workflow_run_usd=0.75, daily_spend_limit_usd=1.0, max_actor_runs_per_workflow=5,
    )
    defaults.update(overrides)
    return ApifyPaidBudgetConfig(**defaults)


def _paid_account_policy(authorized: bool) -> CostPolicyConfig:
    return CostPolicyConfig(providers={"apify_token3_paid_discovery": CostPolicyProvider(
        enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=authorized,
    )})


def test_apify_budget_circuit_breaker_still_applies_when_fallback_is_permitted(tmp_path):
    """Priority gate passes (EmailAwesome exhausted, nothing else
    configured) - but the paid third account is not authorized, so the
    budget circuit breaker refuses BEFORE any real actor call."""
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner()
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _budget(), _paid_account_policy(authorized=False),
            run_id="wf-1", workflow_name="test", campaign_id=None, task="bounceverify_email_verification",
        )
        bv = BounceVerifyProvider(guarded, BounceVerifyConfig(actor_id="bounceverify~x", max_total_charge_usd=0.01))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("quota_exhausted")), bounceverify_provider=bv,
        )

        result = chain.verify("a@example.com")

        assert inner.calls == 0  # never reached Apify - no money at risk
        entry = next(e for e in result.chain_detail if e["provider"] == BV)
        assert entry["provider_status"] == "quota_exhausted"  # the circuit breaker's 429 sentinel
        ledger = repository.list_apify_paid_budget_calls_since(conn, "apify_3", "2000-01-01")
        assert [row.status for row in ledger] == ["blocked"]
    finally:
        conn.close()


def test_apify_budget_permits_the_call_when_fallback_permitted_and_budget_allows(tmp_path):
    conn = _db(tmp_path)
    try:
        inner = _FakeInnerRunner()
        guarded = BudgetGuardedApifyRunner(
            inner, conn, _budget(), _paid_account_policy(authorized=True),
            run_id="wf-1", workflow_name="test", campaign_id=None, task="bounceverify_email_verification",
        )
        bv = BounceVerifyProvider(guarded, BounceVerifyConfig(actor_id="bounceverify~x", max_total_charge_usd=0.01))
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("quota_exhausted")), bounceverify_provider=bv,
        )

        result = chain.verify("a@example.com")

        assert inner.calls == 1
        assert result.raw_status == "bounceverify_confirmed_valid"
        ledger = repository.list_apify_paid_budget_calls_since(conn, "apify_3", "2000-01-01")
        assert [row.status for row in ledger] == ["completed"]
    finally:
        conn.close()


def test_discovery_actors_keep_their_own_independent_budget_rules(tmp_path):
    """The verification priority gate lives only inside the verification
    chain. A discovery actor call through the SAME paid account is governed
    solely by its own budget rules - even right after the gate refused
    Apify verification for an email."""
    conn = _db(tmp_path)
    try:
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("available", "UNKNOWN")), bounceverify_provider=_MustNotBeCalled(),
        )
        assert _bv_gate_entry(chain.verify("a@example.com"))["provider_status"] == "not_eligible"

        inner = _FakeInnerRunner()
        discovery_runner = BudgetGuardedApifyRunner(
            inner, conn, _budget(), _paid_account_policy(authorized=True),
            run_id="wf-1", workflow_name="test", campaign_id="camp-05", task="company_discovery",
        )
        result = discovery_runner.run("pipelinelabs~x", {}, max_items=5, max_total_charge_usd=0.25)

        assert inner.calls == 1 and result.status_code == 201
    finally:
        conn.close()


def test_discovery_actor_charge_is_clamped_by_its_own_per_run_cap(tmp_path):
    """A discovery actor's $1.00 per-call cap is clamped to the paid
    account's own $0.25 per-run cap and sent to Apify that way - its own
    budget rule, applied with no reference to verification state."""
    conn = _db(tmp_path)
    try:
        sent_caps = []

        class _Recording(_FakeInnerRunner):
            def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
                sent_caps.append(max_total_charge_usd)
                return super().run(actor_id, actor_input, max_items=max_items, max_total_charge_usd=max_total_charge_usd)

        discovery_runner = BudgetGuardedApifyRunner(
            _Recording(), conn, _budget(max_spend_per_actor_run_usd=0.25), _paid_account_policy(authorized=True),
            run_id="wf-1", workflow_name="test", campaign_id="camp-05", task="company_discovery",
        )
        discovery_runner.run("pipelinelabs~x", {}, max_items=5, max_total_charge_usd=1.0)
        assert sent_caps == [0.25]
    finally:
        conn.close()


# --- usage tracking ---------------------------------------------------------


def test_usage_summary_counts_attempts_and_outcomes_per_provider(tmp_path):
    from leadgen.common.ids import now_iso
    from leadgen.storage.models import Lead

    conn = _db(tmp_path)
    try:
        chain = ChainedVerificationProvider(
            conn, _cost_policy(include=(EA,)),
            emailawesome_provider=_Canned(_r("unavailable", reason="emailawesome_http_503")),
            bounceverify_provider=_MustNotBeCalled(),
        )
        detail = chain.verify("a@example.com").chain_detail
        repository.insert_lead(conn, Lead(
            lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(), email="a@example.com",
            email_verified_at=datetime.now(timezone.utc).isoformat(),
            email_verification_chain=detail,
        ))

        summary = summarize_verification_provider_usage(conn, "2000-01-01")

        assert summary[EA]["attempted"] == 1
        assert summary[EA]["temporarily_unavailable"] == 1
        assert summary[EA]["fallback_reasons"] == {"emailawesome_http_503": 1}
        assert summary[BV]["skipped_priority_gate"] == 1
        assert not any("key" in str(k).lower() for stats in summary.values() for k in stats)
    finally:
        conn.close()
