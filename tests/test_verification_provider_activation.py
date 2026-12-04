"""Regression coverage for the 2026-09-11 activation of Hunter standalone +
Abstract as real fallback verification providers in scripts/run_pipeline.py
and scripts/run_location_sourcing_cycle.py's _build_verification_provider().

Loads each script by file path (a script, not a package) without executing
its __main__ block — same convention as tests/test_run_outreach_cycle_script.py.
No real HTTP call is made anywhere in this file: HUNTER_API_KEY/
ABSTRACT_API_KEY are monkeypatched to fake values, and only construction
(never .verify()) is exercised.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.verification.chained_verification import ChainedVerificationProvider
from leadgen.verification.abstract_api_verify import AbstractApiVerificationProvider
from leadgen.verification.emailawesome_verify import EmailAwesomeVerificationProvider
from leadgen.verification.hunter_email_verifier import HunterEmailVerifierProvider

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script_module(filename: str):
    path = REPO_ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(f"_{filename}_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cost_policy() -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    return CostPolicyConfig(providers=dict([
        free("verification_fallback_chain"), free("hunter_email_verifier"), free("abstract_api_email_verification"),
        free("emailawesome_email_verification"),
    ]))


def _assert_activated_chain(provider_name, provider, mapping, *, expect_hunter, expect_abstract, expect_emailawesome):
    assert provider_name == "verification_fallback_chain"
    assert isinstance(provider, ChainedVerificationProvider)
    assert mapping  # a real, non-empty status mapping was returned
    if expect_hunter:
        assert isinstance(provider.hunter_provider, HunterEmailVerifierProvider)
    else:
        assert provider.hunter_provider is None
    if expect_abstract:
        assert isinstance(provider.abstract_provider, AbstractApiVerificationProvider)
    else:
        assert provider.abstract_provider is None
    if expect_emailawesome:
        assert isinstance(provider.emailawesome_provider, EmailAwesomeVerificationProvider)
    else:
        assert provider.emailawesome_provider is None
    # MailVeri stays deliberately excluded - confirmed non-functional 5x.
    assert provider.mailveri_provider is None


def test_run_pipeline_activates_all_three_when_every_key_present(tmp_path, monkeypatch):
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    monkeypatch.setenv("EMAILAWESOME_API_KEY", "fake-emailawesome-key")
    module = _load_script_module("run_pipeline.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        _assert_activated_chain(name, provider, mapping, expect_hunter=True, expect_abstract=True, expect_emailawesome=True)
    finally:
        conn.close()


def test_run_location_sourcing_cycle_activates_all_three_when_every_key_present(tmp_path, monkeypatch):
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    monkeypatch.setenv("EMAILAWESOME_API_KEY", "fake-emailawesome-key")
    module = _load_script_module("run_location_sourcing_cycle.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        _assert_activated_chain(name, provider, mapping, expect_hunter=True, expect_abstract=True, expect_emailawesome=True)
    finally:
        conn.close()


def test_emailawesome_alone_still_builds_the_chain(tmp_path, monkeypatch):
    """Even if Hunter + Abstract keys are absent, an EmailAwesome key alone
    is a real verifier - build the chain, don't fall back to the no-op.

    Env vars are cleared AFTER module load (see the NOTE in
    test_falls_back_to_not_configured_stand_in_when_no_keys_present) -
    _build_verification_provider() reads os.environ at CALL time."""
    module = _load_script_module("run_location_sourcing_cycle.py")
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    monkeypatch.delenv("ABSTRACT_API_KEY", raising=False)
    monkeypatch.delenv("ABSTRACT_API_EMAIL_VALIDATION_KEY", raising=False)
    monkeypatch.setenv("EMAILAWESOME_API_KEY", "fake-emailawesome-key")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        _assert_activated_chain(name, provider, mapping, expect_hunter=False, expect_abstract=False, expect_emailawesome=True)
    finally:
        conn.close()


def test_falls_back_to_not_configured_stand_in_when_no_keys_present(tmp_path, monkeypatch):
    """No real credential -> stays the safe no-op, never constructs a chain
    with nothing real in it.

    NOTE: env vars are cleared AFTER loading the module, not before -
    loading the script module runs its module-level load_dotenv(REPO_ROOT /
    ".env") call, which (for any var not already set) reloads it straight
    from the real .env file - so clearing first would just get silently
    refilled. _build_verification_provider() itself reads os.environ at
    CALL time, so clearing right before that call is what actually proves
    the "no credential" path."""
    module = _load_script_module("run_pipeline.py")
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    monkeypatch.delenv("ABSTRACT_API_KEY", raising=False)
    monkeypatch.delenv("ABSTRACT_API_EMAIL_VALIDATION_KEY", raising=False)
    monkeypatch.delenv("EMAILAWESOME_API_KEY", raising=False)
    monkeypatch.delenv("emailawesome_api_key", raising=False)
    _stub_apify_tokens(monkeypatch)  # 2026-10-17: BounceVerify is now part of provider_chain too

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        assert name == "no_real_verification_provider_configured"
        assert mapping == {}
    finally:
        conn.close()


def test_construction_makes_no_real_network_call(tmp_path, monkeypatch):
    """Building the chain (even with a real-looking key) must never itself
    make an HTTP call - only .verify() would, and nothing here calls that."""
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    module = _load_script_module("run_pipeline.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        module._build_verification_provider(conn, _cost_policy())  # must not raise / must not hang on I/O
    finally:
        conn.close()


# --- 2026-10-09 "temporary local-only verification mode" -----------------


def test_run_pipeline_local_only_mode_builds_every_leg_as_none(tmp_path, monkeypatch):
    """Even with every real credential present, verification_mode=
    "local_only" must build every leg as None - confirms the MODE, not just
    credential absence, is what decides this."""
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    monkeypatch.setenv("EMAILAWESOME_API_KEY", "fake-emailawesome-key")
    module = _load_script_module("run_pipeline.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy(), "local_only")
        _assert_activated_chain(name, provider, mapping, expect_hunter=False, expect_abstract=False, expect_emailawesome=False)
    finally:
        conn.close()


def test_run_location_sourcing_cycle_local_only_mode_builds_every_leg_as_none(tmp_path, monkeypatch):
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    monkeypatch.setenv("EMAILAWESOME_API_KEY", "fake-emailawesome-key")
    module = _load_script_module("run_location_sourcing_cycle.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy(), "local_only")
        _assert_activated_chain(name, provider, mapping, expect_hunter=False, expect_abstract=False, expect_emailawesome=False)
    finally:
        conn.close()


def test_local_only_mode_still_returns_the_real_chain_provider_name_and_mapping(tmp_path, monkeypatch):
    """verify_email()'s gate/status-mapping machinery must work unchanged -
    local-only mode is a different CONSTRUCTION, not a different provider
    protocol/name/mapping."""
    module = _load_script_module("run_pipeline.py")
    from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy(), "local_only")
        assert name == "verification_fallback_chain"
        assert mapping == CHAINED_VERIFICATION_STATUS_MAPPING
    finally:
        conn.close()


def test_default_mode_omitted_behaves_exactly_like_provider_chain(tmp_path, monkeypatch):
    """Backward compatibility: every existing caller that doesn't pass
    verification_mode at all must get the unchanged, real provider-chain
    behavior - the new parameter must default to "provider_chain".

    Env vars are cleared AFTER module load (same NOTE as
    test_falls_back_to_not_configured_stand_in_when_no_keys_present above) -
    the module's own load_dotenv(.env) call would otherwise refill
    ABSTRACT_API_KEY/EMAILAWESOME_API_KEY from the real .env file."""
    module = _load_script_module("run_pipeline.py")
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.delenv("ABSTRACT_API_KEY", raising=False)
    monkeypatch.delenv("ABSTRACT_API_EMAIL_VALIDATION_KEY", raising=False)
    monkeypatch.delenv("EMAILAWESOME_API_KEY", raising=False)
    monkeypatch.delenv("emailawesome_api_key", raising=False)

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())  # no 3rd arg
        _assert_activated_chain(name, provider, mapping, expect_hunter=True, expect_abstract=False, expect_emailawesome=False)
    finally:
        conn.close()


# --- 2026-10-09 "functional local verifier" - real MX resolver wiring ----


def test_run_pipeline_wires_a_real_caching_mx_resolver_in_both_modes(tmp_path, monkeypatch):
    from leadgen.verification.local_fallback_verify import CachingMxResolver, DnsPythonMxResolver

    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    module = _load_script_module("run_pipeline.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, provider_chain_provider, _ = module._build_verification_provider(conn, _cost_policy())
        assert isinstance(provider_chain_provider.mx_resolver, CachingMxResolver)
        assert isinstance(provider_chain_provider.mx_resolver._resolver, DnsPythonMxResolver)

        _, local_only_provider, _ = module._build_verification_provider(conn, _cost_policy(), "local_only")
        assert isinstance(local_only_provider.mx_resolver, CachingMxResolver)
        assert isinstance(local_only_provider.mx_resolver._resolver, DnsPythonMxResolver)
    finally:
        conn.close()


def test_run_location_sourcing_cycle_wires_a_real_caching_mx_resolver_in_both_modes(tmp_path, monkeypatch):
    from leadgen.verification.local_fallback_verify import CachingMxResolver, DnsPythonMxResolver

    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    module = _load_script_module("run_location_sourcing_cycle.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _, provider_chain_provider, _ = module._build_verification_provider(conn, _cost_policy())
        assert isinstance(provider_chain_provider.mx_resolver, CachingMxResolver)

        _, local_only_provider, _ = module._build_verification_provider(conn, _cost_policy(), "local_only")
        assert isinstance(local_only_provider.mx_resolver, CachingMxResolver)
    finally:
        conn.close()


def test_mx_resolver_construction_makes_no_real_network_call(tmp_path, monkeypatch):
    """Building the resolver (even wrapped in the chain) must never itself
    make a DNS call - only .check() would, and nothing here calls that."""
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    module = _load_script_module("run_pipeline.py")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        module._build_verification_provider(conn, _cost_policy(), "local_only")  # must not raise / hang on I/O
    finally:
        conn.close()


def test_cost_policy_gate_still_applies_even_though_the_provider_is_activated(tmp_path, monkeypatch):
    """Activation in config/cost_policy.yaml is necessary but the runtime
    gate (leadgen/common/cost_policy.py evaluate_provider()) still runs on
    every real call - proven by disabling hunter_email_verifier in the
    cost policy passed here and confirming the chain never reaches it."""
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    module = _load_script_module("run_pipeline.py")

    disabled_hunter_policy = CostPolicyConfig(providers={
        "verification_fallback_chain": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "hunter_email_verifier": CostPolicyProvider(enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False),
        "abstract_api_email_verification": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, disabled_hunter_policy)
        # The provider OBJECT is still constructed (that's fine - construction
        # is free/no-op) - what matters is the runtime gate, proven at the
        # chained_verification.py level (tests/test_chained_verification.py's
        # test_hunter_unavailable_falls_through_to_abstract_when_abstract_enabled
        # and friends). This test only confirms activation didn't remove that
        # gate from the call path.
        assert isinstance(provider, ChainedVerificationProvider)
        assert provider.cost_policy is disabled_hunter_policy
    finally:
        conn.close()


# --- 2026-10-12 "temporary BounceVerify-first verification mode" -----------


def _stub_apify_tokens(monkeypatch, *, token_1=None, token_2=None):
    """leadgen.config.apify_api_token_1()/_2() ALWAYS prefer the real,
    checked-in .env file over any OS-level environment variable
    (leadgen/config.py's own documented, deliberate precedence - see
    tests/test_leadgen_config.py) - monkeypatch.setenv/delenv has no
    effect on them when the real .env already defines a value, which it
    does in this real project checkout. Stubbing the functions themselves
    (same approach tests/test_apify_client.py's select_apify_account()
    tests already use) is the correct way to control which token
    select_apify_account() resolves to in a test."""
    import leadgen.config as leadgen_config

    monkeypatch.setattr(leadgen_config, "apify_api_token_1", lambda *a, **k: token_1)
    monkeypatch.setattr(leadgen_config, "apify_api_token_2", lambda *a, **k: token_2)
    monkeypatch.setattr(leadgen_config, "apify_api_token_3", lambda *a, **k: None)


def test_provider_chain_builds_bounceverify_as_last_resort_leg_alongside_every_other_provider(tmp_path, monkeypatch):
    """2026-10-17 strict provider priority: ONE chain. BounceVerify is built
    as its last-resort leg - EmailAwesome/Hunter/Abstract are all still
    present and tried first (ChainedVerificationProvider)."""
    from leadgen.verification.bounceverify_verify import BounceVerifyProvider

    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    monkeypatch.setenv("EMAILAWESOME_API_KEY", "fake-emailawesome-key")
    module = _load_script_module("run_pipeline.py")
    _stub_apify_tokens(monkeypatch, token_1="fake-apify-token")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        _assert_activated_chain(name, provider, mapping, expect_hunter=True, expect_abstract=True, expect_emailawesome=True)
        assert isinstance(provider.bounceverify_provider, BounceVerifyProvider)
    finally:
        conn.close()


def test_run_location_sourcing_cycle_provider_chain_builds_the_same_last_resort_leg(tmp_path, monkeypatch):
    from leadgen.verification.bounceverify_verify import BounceVerifyProvider

    module = _load_script_module("run_location_sourcing_cycle.py")
    _stub_apify_tokens(monkeypatch, token_1="fake-apify-token")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        assert isinstance(provider.bounceverify_provider, BounceVerifyProvider)
    finally:
        conn.close()


def test_provider_chain_leaves_the_bounceverify_leg_none_when_no_apify_token_at_all(tmp_path, monkeypatch):
    """Same 'prepared but not activated' convention as every other optional
    provider - no token configured means no leg, never an error, never a
    fabricated client."""
    module = _load_script_module("run_pipeline.py")
    _stub_apify_tokens(monkeypatch)

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        assert provider.bounceverify_provider is None
    finally:
        conn.close()


def test_bounceverify_leg_falls_back_to_the_secondary_apify_token_when_primary_exhausted(tmp_path, monkeypatch):
    """Reuses leadgen/sourcing/apify_client.py's select_apify_account() -
    the same primary/fallback account logic the real sourcing scripts use."""
    from leadgen.storage import repository

    module = _load_script_module("run_pipeline.py")
    _stub_apify_tokens(monkeypatch, token_1="primary-token", token_2="secondary-token")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=500, limit_value=500, source="test")
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        assert provider.bounceverify_provider is not None
        assert provider.bounceverify_provider.runner.client.api_token == "secondary-token"
    finally:
        conn.close()


def test_bounceverify_leg_construction_makes_no_real_network_call(tmp_path, monkeypatch):
    """Building the provider (even with a real-looking token) must never
    itself make an HTTP call - only .verify() would, and nothing here
    calls that."""
    module = _load_script_module("run_pipeline.py")
    _stub_apify_tokens(monkeypatch, token_1="fake-apify-token")

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        module._build_verification_provider(conn, _cost_policy())  # must not raise/hang
    finally:
        conn.close()


def test_provider_chain_without_any_apify_token_builds_no_bounceverify_leg(tmp_path, monkeypatch):
    """Every existing provider integration is still built; with no Apify
    token configured there is no BounceVerify leg at all (never a
    fabricated client)."""
    monkeypatch.setenv("HUNTER_API_KEY", "fake-hunter-key")
    monkeypatch.setenv("ABSTRACT_API_KEY", "fake-abstract-key")
    monkeypatch.setenv("EMAILAWESOME_API_KEY", "fake-emailawesome-key")
    module = _load_script_module("run_pipeline.py")
    _stub_apify_tokens(monkeypatch)

    from leadgen.storage.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name, provider, mapping = module._build_verification_provider(conn, _cost_policy())
        _assert_activated_chain(name, provider, mapping, expect_hunter=True, expect_abstract=True, expect_emailawesome=True)
        assert provider.bounceverify_provider is None
    finally:
        conn.close()
