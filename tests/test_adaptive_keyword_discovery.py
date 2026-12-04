"""2026-10-23 adaptive keyword discovery: query variations generated from a
campaign's own keywords (deduplicated, traceable), and the keyword pass's
adaptive allocation - an unproductive keyword pool (every recent pull
duplicates-only) gets at most a bounded number of probe calls on something
UNTRIED, leaving the rest of the capped calls for the location walk.
Fake runner / local SQLite only - no network, no paid call."""

from __future__ import annotations

import pytest

import leadgen.sourcing.keyword_variations as kv
from leadgen.sourcing.keyword_variations import KeywordDiscoveryConfig, generate_query_variations, normalize_term
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from tests.test_keyword_leads_finder_pass import (
    _ITEMS,
    _FakeRunner,
    _call_inner as _call,
    _multi_pipeline_config,
    _campaign,
    _cost_policy,
    _load_script,
    _pipeline_config,
    _seed_apify_budget,
)

_CFG = KeywordDiscoveryConfig(
    lookback_pulls=3, probe_calls_when_unproductive=1, include_base_terms=True,
    business_suffixes=["brand", "manufacturer", "shop"], exclude_words=["jobs", "influencer"],
    max_terms_per_campaign=50,
)
_STATES = ["Ohio", "Utah", "Iowa"]


# --- variation generation ---------------------------------------------------------


def test_variations_are_normalized_deduplicated_and_traceable():
    out = generate_query_variations(["Vape", "  vape ", "Vape Shop", "e-liquid"], _CFG)
    terms = [v.term for v in out]
    assert len(terms) == len(set(terms))  # "Vape"/"  vape " collapse to one term
    assert terms[:3] == ["vape", "vape shop", "e-liquid"]  # every base term before any suffix variant
    assert "vape shop shop" not in terms  # a suffix already in the keyword is not repeated
    by_term = {v.term: v for v in out}
    assert by_term["e-liquid manufacturer"].source_keyword == "e-liquid"
    assert by_term["e-liquid manufacturer"].origin == "business_suffix:manufacturer"
    assert by_term["vape"].origin == "base_term"


def test_excluded_words_and_the_cap_are_enforced():
    cfg = KeywordDiscoveryConfig(include_base_terms=True, business_suffixes=["jobs", "brand"],
                                 exclude_words=["jobs"], max_terms_per_campaign=3)
    terms = [v.term for v in generate_query_variations(["soap", "bath bomb", "body wash"], cfg)]
    assert not any("jobs" in t for t in terms)
    assert terms == ["soap", "bath bomb", "body wash"]  # capped at 3, base terms kept first


def test_normalize_term():
    assert normalize_term("  Vape   SHOP ") == "vape shop"


# --- adaptive allocation in the real keyword pass ----------------------------------


@pytest.fixture
def adaptive_config(monkeypatch):
    monkeypatch.setattr(kv, "load_keyword_discovery_config", lambda path: _CFG)
    return _CFG


def _setup(tmp_path, *, history):
    """history: useful_new per already-pulled state slice (None = not pulled)."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaign = _campaign("camp-08", "Soap & Bath", ["suds", "lather"])
    repository.sync_campaigns(conn, [campaign])
    signature = module._keyword_signature(campaign, module._campaign_buyer_titles(campaign))
    repository.next_keyword_slice(conn, "camp-08", _STATES, signature=signature)  # seed rows, current signature
    for state, useful in zip(_STATES, history):
        if useful is not None:
            repository.record_keyword_slice_pull(conn, "camp-08", state, items_returned=5, exhausted=False,
                                                 run_id="r-old", useful_new=useful)
    return module, conn, campaign


def test_an_unproductive_pool_gets_one_probe_call_on_an_untried_query_variation(tmp_path, adaptive_config):
    module, conn, campaign = _setup(tmp_path, history=[0, 0, 0])
    try:
        runner = _FakeRunner(_ITEMS)
        _call(module, conn, [campaign], runner, _pipeline_config(), _cost_policy(), slice_states=_STATES)
        assert len(runner.calls) == 1  # NOT the old up-to-4 hops across duplicate-only states
        call = runner.calls[0]
        assert call["companyKeywordIncludes"] == ["suds"]  # first untried variation (a base term)
        assert "companyNameIncludes" not in call and "personLocationStateIncludes" not in call
        row = conn.execute("SELECT * FROM leadsfinder_query_terms WHERE campaign_id='camp-08' AND term='suds'").fetchone()
        assert row["times_searched"] == 1 and row["source_keyword"] == "suds"
    finally:
        conn.close()


def test_an_unproductive_pool_probes_a_never_pulled_state_before_any_variation(tmp_path, adaptive_config):
    module, conn, campaign = _setup(tmp_path, history=[0, 0, None])
    conn.execute("INSERT INTO leadsfinder_query_terms (campaign_id, term, source_keyword, origin, created_at, "
                 "times_searched, last_useful_new, last_searched_at) VALUES ('camp-08','x','x','base_term',"
                 "'2026-01-01', 1, 0, '2026-01-01T00:00:00')")  # a third zero-yield pull fills the lookback
    conn.commit()
    try:
        runner = _FakeRunner(_ITEMS)
        _call(module, conn, [campaign], runner, _pipeline_config(), _cost_policy(), slice_states=_STATES)
        assert len(runner.calls) == 1
        assert runner.calls[0]["personLocationStateIncludes"] == ["Iowa"]  # the one state never pulled
    finally:
        conn.close()


def test_too_little_history_keeps_the_previous_behaviour(tmp_path, adaptive_config):
    module, conn, campaign = _setup(tmp_path, history=[0, None, None])
    try:
        runner = _FakeRunner(_ITEMS)
        _call(module, conn, [campaign], runner, _pipeline_config(), _cost_policy(), slice_states=_STATES)
        assert runner.calls and all("personLocationStateIncludes" in c for c in runner.calls)
    finally:
        conn.close()


def test_zero_probe_calls_skips_an_unproductive_pool_entirely(tmp_path, monkeypatch):
    cfg = KeywordDiscoveryConfig(lookback_pulls=3, probe_calls_when_unproductive=0, business_suffixes=["brand"])
    monkeypatch.setattr(kv, "load_keyword_discovery_config", lambda path: cfg)
    module, conn, campaign = _setup(tmp_path, history=[0, 0, 0])
    try:
        runner = _FakeRunner(_ITEMS)
        _call(module, conn, [campaign], runner, _pipeline_config(), _cost_policy(), slice_states=_STATES)
        assert runner.calls == []
    finally:
        conn.close()


def test_a_productive_query_term_is_continued_before_duplicate_only_state_slices(tmp_path, adaptive_config):
    module, conn, campaign = _setup(tmp_path, history=[0, 0, 0])
    try:
        repository.sync_query_terms(conn, "camp-08", generate_query_variations(["suds", "lather"], _CFG))
        repository.record_query_term_pull(conn, "camp-08", "lather brand", items_returned=5, exhausted=False,
                                          useful_new=3, run_id="r1")
        runner = _FakeRunner(_ITEMS)
        _call(module, conn, [campaign], runner, _pipeline_config(), _cost_policy(), slice_states=_STATES)
        assert runner.calls[0]["companyKeywordIncludes"] == ["lather brand"]
    finally:
        conn.close()


def test_an_exhausted_or_no_longer_generated_term_is_never_searched(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        variations = generate_query_variations(["suds"], _CFG)
        repository.sync_query_terms(conn, "camp-08", variations)
        repository.record_query_term_pull(conn, "camp-08", "suds", items_returned=0, exhausted=True,
                                          useful_new=0, run_id="r1")
        allowed = [v.term for v in variations if v.term != "suds brand"]  # "suds brand" no longer generated
        picked = []
        while (row := repository.next_query_term(conn, "camp-08", allowed, skip=set(picked))) is not None:
            picked.append(row["term"])
        assert "suds" not in picked and "suds brand" not in picked
        assert picked == ["suds manufacturer", "suds shop"]
    finally:
        conn.close()


def test_the_keyword_pass_never_uses_more_than_its_per_pass_cap(tmp_path, monkeypatch):
    """2026-10-23 real finding: four 'productive' specialist pools took all
    5 capped paid calls in every pass, so the location walk (the only source
    for camp-01..04) got none. A per-pass keyword cap leaves it room."""
    cfg = KeywordDiscoveryConfig(lookback_pulls=3, probe_calls_when_unproductive=1, max_calls_per_pass=2)
    monkeypatch.setattr(kv, "load_keyword_discovery_config", lambda path: cfg)
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign(f"camp-0{i}", f"Industry {i}", [f"term{i}"]) for i in (5, 6, 7, 8)]
    repository.sync_campaigns(conn, campaigns)
    try:
        runner = _FakeRunner([])  # empty batches - every campaign would otherwise keep hopping
        _call(module, conn, campaigns, runner, _multi_pipeline_config(4), _cost_policy(), slice_states=_STATES)
        assert len(runner.calls) == 2
    finally:
        conn.close()


def test_specialists_take_turns_by_unmet_share_not_config_order(tmp_path, monkeypatch):
    """2026-10-25 real finding: camp-05/06 (first in config) used the per-pass
    keyword cap every pass; camp-07/08 never got a call. The campaign with
    the larger unmet share of its own target goes first."""
    cfg = KeywordDiscoveryConfig(lookback_pulls=3, probe_calls_when_unproductive=1, max_calls_per_pass=1)
    monkeypatch.setattr(kv, "load_keyword_discovery_config", lambda path: cfg)
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    first = _campaign("camp-05", "Industry 5", ["term5"])
    second = _campaign("camp-07", "Industry 7", ["term7"])
    second = type(second)(**{**second.__dict__, "mailboxes": ["a@x.com"]})  # same target, untouched
    repository.sync_campaigns(conn, [first, second])
    # camp-05 already has today's supply covered by an export -> smaller unmet share
    from leadgen.storage.models import CampaignAssignment, Lead
    from leadgen.common.ids import now_iso
    for i in range(5):
        repository.insert_lead(conn, Lead(lead_id=f"x{i}", status="assigned", created_at=now_iso(), updated_at=now_iso()))
        repository.insert_campaign_assignment(conn, CampaignAssignment(
            lead_id=f"x{i}", campaign_id="camp-05", assignment_status="exported", created_at=now_iso()))
    try:
        runner = _FakeRunner(_ITEMS)
        _call(module, conn, [first, second], runner, _multi_pipeline_config(2), _cost_policy(), slice_states=_STATES)
        assert len(runner.calls) == 1 and runner.calls[0]["companyKeywordIncludes"] == ["term7"]
    finally:
        conn.close()


# --- 2026-10-27 phrase mode (prepared, disabled) ---------------------------------


def _source(**kw):
    from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource

    return KeywordLeadsFinderSource(runner=None, actor_id="a", field_map={}, company_keyword_includes=["scented candle"],
                                    company_name_includes=["candle"], canonical_industry="Candles & Home Fragrance",
                                    campaign_id="camp-07", **kw)


def test_keyword_mode_is_not_sent_by_default():
    assert "companyKeywordMode" not in _source()._actor_input()


def test_phrase_mode_is_sent_when_configured_and_invalid_modes_are_refused():
    import pytest

    assert _source(company_keyword_mode="phrase")._actor_input()["companyKeywordMode"] == "phrase"
    with pytest.raises(ValueError):
        _source(company_keyword_mode="Phrase")  # the Actor's enum is lowercase: broad | phrase | exact


def test_phrase_mode_is_prepared_but_disabled_in_the_real_config():
    from pathlib import Path

    import yaml

    path = Path(__file__).resolve().parents[1] / "config" / "keyword_discovery.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["phrase_mode"] == {"enabled": False, "company_keyword_mode": "phrase"}
    assert kv.load_keyword_discovery_config(path).company_keyword_mode is None  # nothing sent live


def test_enabling_phrase_mode_in_config_turns_it_on(tmp_path):
    path = tmp_path / "kd.yaml"
    path.write_text("phrase_mode:\n  enabled: true\n  company_keyword_mode: phrase\n", encoding="utf-8")
    assert kv.load_keyword_discovery_config(path).company_keyword_mode == "phrase"


def test_the_keyword_pass_sends_the_configured_mode(tmp_path, monkeypatch):
    cfg = KeywordDiscoveryConfig(lookback_pulls=3, company_keyword_mode="phrase")
    monkeypatch.setattr(kv, "load_keyword_discovery_config", lambda path: cfg)
    module, conn, campaign = _setup(tmp_path, history=[None, None, None])
    try:
        runner = _FakeRunner(_ITEMS)
        _call(module, conn, [campaign], runner, _pipeline_config(), _cost_policy(), slice_states=_STATES)
        assert runner.calls and all(c.get("companyKeywordMode") == "phrase" for c in runner.calls)
    finally:
        conn.close()
