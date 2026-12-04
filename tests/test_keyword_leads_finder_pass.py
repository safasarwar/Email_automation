"""Wiring tests for scripts/run_location_sourcing_cycle.py's
_run_keyword_leads_finder_pass() (2026-09-11) — the KEYWORD leads-finder
pass that runs at the start of the daily deficit cycle for the specialist
campaigns.

No real Apify/HTTP call: a fake runner returns real-shaped Actor items,
verification is a canned always-verified stand-in, the Sheet writer is
in-memory. The script module is loaded by file path without running its
__main__ (same convention as tests/test_verification_provider_activation.py).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from leadgen.campaigns.schema import (
    Campaign,
    CostPolicyConfig,
    CostPolicyProvider,
    DataPolicyConfig,
    ICPRules,
    LeadsFinderKeywords,
    MailboxDistributionEntry,
    PipelineConfig,
    RetryConfig,
    TemplateIds,
)
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    path = REPO_ROOT / "scripts" / "run_location_sourcing_cycle.py"
    spec = importlib.util.spec_from_file_location("_rlsc_kw_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _campaign(cid, industry, kw_terms) -> Campaign:
    return Campaign(
        campaign_id=cid, campaign_name=cid, domain=f"{cid}.example.com",
        google_sheet_id=f"SHEET_{cid}", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=[f"a@{cid}.example.com"],
        icp_rules=ICPRules(
            industry_in=[industry], geography_in=["United States"],
            title_keywords_primary=["Owner", "Founder", "CEO", "President"],
        ),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
        leadsfinder_keywords=LeadsFinderKeywords(
            company_keyword_includes=kw_terms, company_name_includes=kw_terms, stamp_industry=industry,
        ) if kw_terms else None,
    )


def _pipeline_config(*, max_items=10) -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0), dry_run_default=False,
        target_leads_per_mailbox_per_day=5, working_days_per_week=5,
        leadsfinder_keyword_max_items_per_campaign=max_items,
    )


_DATA_POLICY = DataPolicyConfig(
    fields={
        "company_name": ["personalization", "export"],
        "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
        "industry": ["icp_scoring", "export"],
        "country": ["icp_scoring", "suppression", "export"],
        "first_name": ["personalization", "export"],
        "last_name": ["personalization", "export"],
        "job_title": ["icp_scoring", "personalization", "export"],
        "email": ["email_selection", "email_verification", "suppression", "export"],
    },
    optional_fields={},
)


def _cost_policy(*, keyword_enabled=True) -> CostPolicyConfig:
    def p(enabled, tier="free", account=None, pools=None):
        return CostPolicyProvider(
            enabled=enabled, approved=enabled, cost_tier=tier, paid_usage_authorized=False,
            quota_pools=pools or [], quota_account=account,
        )
    return CostPolicyConfig(providers={
        "apify_keyword_leads_finder": p(
            keyword_enabled, tier="free_budget", account="apify", pools=["monthly_usage_usd_x100"],
        ),
        "verification_fallback_chain": p(True),
        "no_real_enrichment_provider_configured": p(False),
    })


class _FakeRunner:
    def __init__(self, items):
        self.items = items
        self.calls = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append(dict(actor_input))
        return ApifyRunResult(201, self.items)


class _AlwaysVerified:
    def verify(self, email):
        return VerificationCallResult(provider_status="available", raw_status="OK")


_ITEMS = [
    {"firstName": "Ada", "lastName": "L", "title": "Owner", "email": "ada@sudsworks.com",
     "emailStatus": "verified", "companyName": "Suds Works", "companyDomain": "sudsworks.com"},
    {"firstName": "Bo", "lastName": "K", "title": "Founder", "email": "bo@lathercraft.com",
     "emailStatus": "verified", "companyName": "Lather Craft", "companyDomain": "lathercraft.com"},
]


def _seed_apify_budget(conn, *, used=100, limit=1000):
    repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=used, limit_value=limit, source="test")


_DIAGNOSTIC = {
    "recordType": "diagnostic", "rowType": "diagnostic", "status": "end_of_saved_search",
    "summary": "NOT CHARGED: No new leads returned because saved-search cursor is already at the end.",
}


class _SequencedRunner:
    """Returns one queued item-list per call, in order."""

    def __init__(self, batches):
        self.batches = list(batches)
        self.calls = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append(dict(actor_input))
        if not self.batches:
            raise AssertionError("unexpected extra actor call")
        return ApifyRunResult(201, self.batches.pop(0))


def _call(module, conn, campaigns, runner, pipeline_config, cost_policy, *, dry_run=False, slice_states=None,
          keyword_discovery_config=None):
    """keyword_discovery_config (2026-10-23): these tests exercise the pass's
    OWN slice/hop rules, so they run against neutral adaptive defaults (no
    per-pass cap) instead of whatever config/keyword_discovery.yaml holds -
    the adaptive layer has its own tests (tests/test_adaptive_keyword_discovery.py)."""
    import leadgen.sourcing.keyword_variations as kv

    config = keyword_discovery_config or kv.KeywordDiscoveryConfig()
    original = kv.load_keyword_discovery_config
    if keyword_discovery_config is not False:
        kv.load_keyword_discovery_config = lambda path: config
    try:
        return _call_inner(module, conn, campaigns, runner, pipeline_config, cost_policy,
                           dry_run=dry_run, slice_states=slice_states)
    finally:
        kv.load_keyword_discovery_config = original


def _call_inner(module, conn, campaigns, runner, pipeline_config, cost_policy, *, dry_run=False, slice_states=None):
    sheet = InMemorySheetWriter()
    module._run_keyword_leads_finder_pass(
        conn, campaigns, campaigns, pipeline_config, cost_policy, _DATA_POLICY,
        "verification_fallback_chain", _AlwaysVerified(), {"OK": "verified"},
        sheet, dry_run=dry_run, runner=runner, slice_states=slice_states,
    )
    return sheet


def test_pass_runs_for_a_specialist_with_no_deficit(tmp_path):
    """2026-09-11 client requirement: the keyword pass runs for EVERY
    specialist campaign every scheduled cycle, whether or not it currently
    shows a deficit - to keep a steady daily inflow / build reserve. The
    caller (_run_deficit_mode) passes every keyword-configured active
    campaign regardless of deficit; this function must source for all of
    them."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy())

    assert len(runner.calls) == 1  # the actor WAS called even with no deficit context


def test_pass_sources_verifies_and_exports_a_state_slice_with_buyer_titles(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(max_items=8), _cost_policy(),
          slice_states=["California", "Texas"])

    # actor was asked with the campaign's filters + verified + USA + the
    # FIRST state slice + the campaign's own buyer titles; never customOffset
    inp = runner.calls[0]
    assert inp["emailStatusIncludes"] == ["verified"]
    assert inp["personLocationCountryIncludes"] == ["United States"]
    assert inp["personLocationStateIncludes"] == ["California"]
    assert inp["personTitleIncludes"] == ["Owner", "Founder", "CEO", "President"]
    assert inp["companyKeywordIncludes"] == ["soap"]
    assert inp["totalResults"] == 8
    assert "customOffset" not in inp and "resetProgress" not in inp
    # both real leads landed as canonical leads, stamped Soap & Bath
    leads = {l.email: l for l in repository.list_leads(conn)}
    assert "ada@sudsworks.com" in leads and leads["ada@sudsworks.com"].industry == "Soap & Bath"
    # the slice recorded what it pulled, and stays active (it returned leads)
    slices = {s["state"]: s for s in repository.list_keyword_slices(conn, "camp-08")}
    assert slices["California"]["items_pulled"] == 2 and slices["California"]["status"] == "active"


def test_next_run_stays_on_the_same_slice_while_it_keeps_returning_new_leads(tmp_path):
    """Two SEPARATE days, each turning up genuinely NEW (non-duplicate)
    candidates - the slice is still productive, so it must stay selected
    rather than advancing merely because a day passed."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    day1_items = _ITEMS
    day2_items = [
        {"firstName": "Cy", "lastName": "M", "title": "Owner", "email": "cy@purebarworks.com",
         "emailStatus": "verified", "companyName": "Pure Bar Works", "companyDomain": "purebarworks.com"},
        {"firstName": "Dee", "lastName": "N", "title": "Founder", "email": "dee@wildrootsoap.com",
         "emailStatus": "verified", "companyName": "Wild Root Soap", "companyDomain": "wildrootsoap.com"},
    ]

    r1, r2 = _FakeRunner(day1_items), _FakeRunner(day2_items)
    _call(module, conn, campaigns, r1, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])
    _call(module, conn, campaigns, r2, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])
    assert r1.calls[0]["personLocationStateIncludes"] == ["California"]
    assert r2.calls[0]["personLocationStateIncludes"] == ["California"]
    assert len(r2.calls) == 1  # genuinely new leads - no hop needed, no extra calls


# --- 2026-10-07 "slice advancement" fix: a slice with no USEFUL yield -------
# (all-duplicate or empty, but NOT the Actor's own end_of_saved_search
# diagnostic) now also hops within the same run - the real, confirmed
# production finding: California (first in config/location_coverage.yaml's
# fixed order) was being re-polled every single day for weeks, returning up
# to 82% duplicates, while 23 of 24 other fully-configured states for the
# SAME campaigns had never been queried even once.


def test_an_all_duplicate_slice_hops_to_the_next_state_in_the_same_run(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    # Seed California as already fully re-delivering known leads: pre-insert
    # the same two leads so the FIRST call to California is 100% duplicate.
    r0 = _FakeRunner(_ITEMS)
    _call(module, conn, campaigns, r0, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])
    assert r0.calls[0]["personLocationStateIncludes"] == ["California"]

    # Next run: California re-delivers the SAME (now-duplicate) leads -
    # must hop to Texas within this same run, without marking California
    # exhausted in the DB (it might still have real content another day).
    runner = _SequencedRunner([_ITEMS, [
        {"firstName": "Ev", "lastName": "P", "title": "Owner", "email": "ev@texasbathco.com",
         "emailStatus": "verified", "companyName": "Texas Bath Co", "companyDomain": "texasbathco.com"},
    ]])
    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])

    assert [c["personLocationStateIncludes"] for c in runner.calls] == [["California"], ["Texas"]]
    slices = {s["state"]: s for s in repository.list_keyword_slices(conn, "camp-08")}
    assert slices["California"]["status"] == "active"  # NOT marked exhausted - only hopped-past for this run
    assert "ev@texasbathco.com" in {l.email for l in repository.list_leads(conn)}
    # 2026-10-19 "least recently pulled first": tomorrow Texas (whose last
    # pull found a NEW lead) is offered first; California (last pull 100%
    # duplicate) moves to the back - but is still active, never exhausted.
    r3 = _FakeRunner([
        {"firstName": "Fi", "lastName": "Q", "title": "Owner", "email": "fi@newtexsoap.com",
         "emailStatus": "verified", "companyName": "New Tex Soap", "companyDomain": "newtexsoap.com"},
    ])
    _call(module, conn, campaigns, r3, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])
    assert r3.calls[0]["personLocationStateIncludes"] == ["Texas"]
    assert slices["California"]["status"] == "active"


def test_a_slice_with_some_genuinely_new_candidates_does_not_hop(tmp_path):
    """The hop threshold is exactly zero new candidates, not 'mostly
    duplicate' - a slice that still produces SOME real new leads must stay
    selected, matching the existing (unchanged) 'stay while productive'
    behavior."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    r0 = _FakeRunner(_ITEMS)
    _call(module, conn, campaigns, r0, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])

    # Second call mixes one already-known duplicate with one genuinely new
    # lead - net useful_new = 1, so this must NOT hop.
    mixed = [_ITEMS[0], {
        "firstName": "Gia", "lastName": "R", "title": "Owner", "email": "gia@sunsetbath.com",
        "emailStatus": "verified", "companyName": "Sunset Bath", "companyDomain": "sunsetbath.com",
    }]
    runner = _FakeRunner(mixed)
    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])
    assert len(runner.calls) == 1
    assert runner.calls[0]["personLocationStateIncludes"] == ["California"]


def test_no_useful_yield_hop_is_bounded_by_max_slice_hops_per_run(tmp_path):
    """No-uncontrolled-search guarantee: even if EVERY configured state
    returns zero useful candidates, the pass still stops after exactly
    _MAX_SLICE_HOPS_PER_RUN real Apify calls for that campaign, same bound
    the Actor-exhaustion hop path already respects."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    states = [f"S{i}" for i in range(10)]
    empty_result = [{"recordType": "diagnostic", "rowType": "diagnostic", "status": "no_match_whatever"}]
    runner = _SequencedRunner([empty_result] * 10)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=states)

    assert len(runner.calls) == module._MAX_SLICE_HOPS_PER_RUN
    # none of these states were the Actor's OWN end_of_saved_search
    # diagnostic, so none are DB-exhausted - all still active for tomorrow
    slices = repository.list_keyword_slices(conn, "camp-08")
    assert all(s["status"] == "active" for s in slices)


def test_existing_campaigns_without_leadsfinder_keywords_are_completely_unaffected(tmp_path):
    """camp-01/02/03/04 never declare leadsfinder_keywords - the pass (and
    this entire fix) must remain a pure no-op for them, exactly as before."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-01", "Food & Beverage", None)]
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy())

    assert runner.calls == []
    assert repository.list_keyword_slices(conn, "camp-01") == []


def test_an_exhausted_slice_hops_to_the_next_state_in_the_same_run(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _SequencedRunner([[_DIAGNOSTIC], _ITEMS])

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])

    assert [c["personLocationStateIncludes"] for c in runner.calls] == [["California"], ["Texas"]]
    slices = {s["state"]: s for s in repository.list_keyword_slices(conn, "camp-08")}
    assert slices["California"]["status"] == "exhausted"
    assert slices["Texas"]["status"] == "active" and slices["Texas"]["items_pulled"] == 2
    assert "ada@sudsworks.com" in {l.email for l in repository.list_leads(conn)}
    # and the NEXT day skips the exhausted slice entirely
    r2 = _FakeRunner(_ITEMS)
    _call(module, conn, campaigns, r2, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])
    assert r2.calls[0]["personLocationStateIncludes"] == ["Texas"]


def test_all_slices_exhausted_wraps_once_with_resetProgress(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    # Both slices come back exhausted in one run -> every slice exhausted,
    # so the very next call wraps around with resetProgress=true.
    runner = _SequencedRunner([[_DIAGNOSTIC], [_DIAGNOSTIC], _ITEMS])

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])

    assert [c["personLocationStateIncludes"] for c in runner.calls] == [["California"], ["Texas"], ["California"]]
    assert "resetProgress" not in runner.calls[0] and "resetProgress" not in runner.calls[1]
    assert runner.calls[2]["resetProgress"] is True
    slices = {s["state"]: s for s in repository.list_keyword_slices(conn, "camp-08")}
    assert slices["California"]["status"] == "active" and slices["California"]["reset_on_next"] == 0  # reset spent once
    assert slices["Texas"]["status"] == "active" and slices["Texas"]["reset_on_next"] == 1  # reset still pending


def test_slice_hops_are_bounded_per_run(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    states = [f"S{i}" for i in range(10)]
    runner = _SequencedRunner([[_DIAGNOSTIC]] * 10)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=states)
    assert len(runner.calls) == module._MAX_SLICE_HOPS_PER_RUN


def test_dry_run_does_not_record_slice_progress(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)

    _call(module, conn, campaigns, _FakeRunner(_ITEMS), _pipeline_config(), _cost_policy(), dry_run=True,
          slice_states=["California"])
    assert all(s["items_pulled"] == 0 for s in repository.list_keyword_slices(conn, "camp-08"))


def test_no_slice_list_falls_back_to_a_single_whole_usa_search(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy())
    assert "personLocationStateIncludes" not in runner.calls[0]


def test_exhausted_apify_budget_stops_the_pass_without_calling_the_actor(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn, used=1000, limit=1000)  # nothing left
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy())
    assert runner.calls == []
    assert repository.list_keyword_slices(conn, "camp-08") == []


def test_cost_policy_block_stops_the_pass(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(keyword_enabled=False))
    assert runner.calls == []


def test_no_specialist_campaign_configured_is_a_clean_skip(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-01", "Soap & Bath", None)]  # no leadsfinder_keywords
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy())
    assert runner.calls == []


def test_max_items_zero_disables_the_pass(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _FakeRunner(_ITEMS)

    _call(module, conn, campaigns, runner, _pipeline_config(max_items=0), _cost_policy())
    assert runner.calls == []


def test_editing_a_campaigns_keywords_restarts_its_exhausted_slices(tmp_path):
    """The real 2026-09-21 situation: camp-08's slices were exhausted under
    the old keyword list; after the keywords are expanded, the SAME states
    must be searched again (new Actor fingerprint), not skipped."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    states = ["California", "Texas", "Florida", "Ohio", "Utah"]
    old = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, old)
    # 4 hops (the per-run cap), each exhausted; the 5th state is never reached.
    _call(module, conn, old, _SequencedRunner([[_DIAGNOSTIC]] * module._MAX_SLICE_HOPS_PER_RUN),
          _pipeline_config(), _cost_policy(), slice_states=states)
    by_state = {s["state"]: s["status"] for s in repository.list_keyword_slices(conn, "camp-08")}
    assert [by_state[s] for s in states] == ["exhausted"] * 4 + ["active"]

    expanded = [_campaign("camp-08", "Soap & Bath", ["soap", "bath salts", "body butter"])]
    runner = _FakeRunner(_ITEMS)
    _call(module, conn, expanded, runner, _pipeline_config(), _cost_policy(), slice_states=states)

    assert runner.calls[0]["personLocationStateIncludes"] == ["California"]  # restarted from the first state
    assert runner.calls[0]["companyKeywordIncludes"] == ["soap", "bath salts", "body butter"]
    assert "resetProgress" not in runner.calls[0]  # a new fingerprint needs no reset


def test_unchanged_keywords_keep_their_exhausted_slices_across_runs(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    camps = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, camps)
    _call(module, conn, camps, _SequencedRunner([[_DIAGNOSTIC], _ITEMS]), _pipeline_config(), _cost_policy(),
          slice_states=["California", "Texas"])

    runner = _FakeRunner(_ITEMS)
    _call(module, conn, camps, runner, _pipeline_config(), _cost_policy(), slice_states=["California", "Texas"])
    assert runner.calls[0]["personLocationStateIncludes"] == ["Texas"]  # California stays exhausted


# =========================================================================
# 2026-10-17 controlled camp-06 run preparation: a call that was never
# actually searched (budget circuit breaker / quota refusal, or a provider
# failure) must never be recorded or reported as an empty search, and
# duplicate results must never count as new leads. Real incident: a
# circuit-breaker block on camp-06/Texas printed as "actor_returned=0 ...
# no new candidates" and was written to the slice table as a pull.
# =========================================================================


class _StatusRunner:
    def __init__(self, status_code):
        self.status_code = status_code
        self.calls = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append(dict(actor_input))
        return ApifyRunResult(self.status_code, None)


class _RaisingRunner:
    def __init__(self):
        self.calls = 0

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls += 1
        raise ConnectionError("simulated network failure")


def _slice(conn, cid, state):
    return next(s for s in repository.list_keyword_slices(conn, cid) if s["state"] == state)


def test_a_budget_blocked_call_is_reported_as_not_searched_never_as_an_empty_slice(tmp_path, capsys):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-06", "Tobacco & Smoking", ["tobacco"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _StatusRunner(429)  # the circuit breaker's sentinel / a real quota refusal

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=["Indiana", "Maryland"])

    out = capsys.readouterr().out
    assert "NOT SEARCHED - quota_exhausted" in out
    assert "no new candidates" not in out and "actor_returned=0" not in out
    assert len(runner.calls) == 1  # the pass stops - never hops on to spend on the next state
    indiana = _slice(conn, "camp-06", "Indiana")
    assert indiana["items_pulled"] == 0 and indiana["status"] == "active" and indiana["last_run_id"] is None


def test_a_provider_failure_is_not_recorded_as_an_empty_slice_either(tmp_path, capsys):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-06", "Tobacco & Smoking", ["tobacco"])]
    repository.sync_campaigns(conn, campaigns)
    runner = _RaisingRunner()

    _call(module, conn, campaigns, runner, _pipeline_config(), _cost_policy(), slice_states=["Indiana", "Maryland"])

    assert "NOT SEARCHED - unavailable" in capsys.readouterr().out
    assert runner.calls == 1
    assert _slice(conn, "camp-06", "Indiana")["last_run_id"] is None


def test_a_genuinely_empty_search_is_still_recorded_as_a_real_pull(tmp_path):
    """The fix must not hide REAL empty results - those are still recorded."""
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-06", "Tobacco & Smoking", ["tobacco"])]
    repository.sync_campaigns(conn, campaigns)

    _call(module, conn, campaigns, _FakeRunner([]), _pipeline_config(), _cost_policy(), slice_states=["Indiana"])

    assert _slice(conn, "camp-06", "Indiana")["last_run_id"] is not None


def test_circuit_breaker_block_through_the_real_guarded_runner_end_to_end(tmp_path, capsys):
    """BudgetGuardedApifyRunner allows ONE call (max 1 per workflow); that
    call returns only already-known leads (all duplicates -> 0 new leads,
    0 exports, hop); the hop's second call is refused by the breaker and
    must be logged as blocked - ledger 'blocked', slice untouched."""
    from leadgen.campaigns.schema import ApifyPaidBudgetConfig
    from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner

    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-06", "Tobacco & Smoking", ["tobacco"])]
    repository.sync_campaigns(conn, campaigns)
    # Seed the two leads so the guarded run's Indiana call is 100% duplicate.
    _call(module, conn, campaigns, _FakeRunner(_ITEMS), _pipeline_config(), _cost_policy(), slice_states=["Ohio"])
    leads_before = len([l for l in repository.list_leads(conn) if l.status != "duplicate"])

    budget = ApifyPaidBudgetConfig(
        account_label="apify_3", enabled=True, period_start_date="2026-10-16", period_length_days=31,
        monthly_budget_usd=19.0, reserve_usd=4.0, max_spend_per_actor_run_usd=0.05,
        max_spend_per_workflow_run_usd=0.75, daily_spend_limit_usd=1.0, max_actor_runs_per_workflow=1,
    )
    paid_policy = CostPolicyConfig(providers={"apify_token3_paid_discovery": CostPolicyProvider(
        enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=True,
    )})
    inner = _FakeRunner(_ITEMS)
    guarded = BudgetGuardedApifyRunner(
        inner, conn, budget, paid_policy, run_id="wf-test", workflow_name="test", campaign_id=None, task="keyword_leads_finder",
    )
    capsys.readouterr()
    sheet = _call(module, conn, campaigns, guarded, _pipeline_config(), _cost_policy(), slice_states=["Indiana", "Maryland"])

    out = capsys.readouterr().out
    assert len(inner.calls) == 1  # only the authorized call reached the actor
    assert "slice=Indiana: actor_returned=2" in out and "duplicates=2" in out
    assert "slice=Maryland: NOT SEARCHED - quota_exhausted" in out
    # duplicates never count as new leads, and nothing exported
    assert len([l for l in repository.list_leads(conn) if l.status != "duplicate"]) == leads_before
    assert not sheet.rows
    ledger = repository.list_apify_paid_budget_calls_for_run(conn, "wf-test")
    assert [(r.status, r.block_reason) for r in ledger] == [("completed", None), ("blocked", "exceeds_max_runs_per_workflow")]
    assert _slice(conn, "camp-06", "Maryland")["last_run_id"] is None


# =========================================================================
# 2026-10-19 "fair, least-recently-pulled-first keyword pass": real
# production finding - with the paid account's 5-calls-per-run cap, camp-05
# used 4 calls on California/New York/Illinois/Texas (all duplicates) and
# camp-06 the 5th; camp-07/08 never got a search.
# =========================================================================


def _multi_pipeline_config(n):
    import dataclasses

    return dataclasses.replace(
        _pipeline_config(), expected_campaign_count=n, expected_total_mailboxes=n,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=n, mailboxes_per_domain=1)],
    )


def _seed_duplicates(module, conn, campaigns):
    """Pre-insert _ITEMS so any later call returning them is 100% duplicate."""
    _call(module, conn, campaigns, _FakeRunner(_ITEMS), _multi_pipeline_config(len(campaigns)), _cost_policy(),
          slice_states=["Utah"])


def test_campaigns_take_turns_one_call_each_per_round(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-05", "Vape & E-Cigarette", ["vape"]), _campaign("camp-07", "Candles & Home Fragrance", ["candle"])]
    repository.sync_campaigns(conn, campaigns)
    _seed_duplicates(module, conn, campaigns)

    runner = _FakeRunner(_ITEMS)  # every call returns only already-known leads
    _call(module, conn, campaigns, runner, _multi_pipeline_config(2), _cost_policy(), slice_states=["California", "Texas"])

    keywords = [c["companyKeywordIncludes"] for c in runner.calls]
    assert keywords[:4] == [["vape"], ["candle"], ["vape"], ["candle"]]  # alternating, never 4 in a row


def test_a_five_call_cap_reaches_all_four_specialists(tmp_path, capsys):
    from leadgen.campaigns.schema import ApifyPaidBudgetConfig
    from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner

    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [
        _campaign("camp-05", "Vape & E-Cigarette", ["vape"]), _campaign("camp-06", "Tobacco & Smoking", ["tobacco"]),
        _campaign("camp-07", "Candles & Home Fragrance", ["candle"]), _campaign("camp-08", "Soap & Bath", ["soap"]),
    ]
    repository.sync_campaigns(conn, campaigns)
    _seed_duplicates(module, conn, campaigns)

    budget = ApifyPaidBudgetConfig(
        account_label="apify_3", enabled=True, period_start_date="2026-10-16", period_length_days=31,
        monthly_budget_usd=19.0, reserve_usd=4.0, max_spend_per_actor_run_usd=0.05,
        max_spend_per_workflow_run_usd=0.75, daily_spend_limit_usd=1.0, max_actor_runs_per_workflow=5,
    )
    paid = CostPolicyConfig(providers={"apify_token3_paid_discovery": CostPolicyProvider(
        enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=True)})
    inner = _FakeRunner(_ITEMS)
    guarded = BudgetGuardedApifyRunner(inner, conn, budget, paid, run_id="wf", workflow_name="t", campaign_id=None, task="kw")
    capsys.readouterr()
    _call(module, conn, campaigns, guarded, _multi_pipeline_config(4), _cost_policy(), slice_states=["California", "Texas", "Ohio"])

    first_four = [c["companyKeywordIncludes"] for c in inner.calls[:4]]
    assert first_four == [["vape"], ["tobacco"], ["candle"], ["soap"]]  # every specialist searched
    assert len(inner.calls) == 5
    assert "NOT SEARCHED - quota_exhausted" in capsys.readouterr().out  # the 6th was refused, logged as such


def test_each_pull_records_its_new_candidate_count(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    _call(module, conn, campaigns, _FakeRunner(_ITEMS), _pipeline_config(), _cost_policy(), slice_states=["Ohio"])
    _call(module, conn, campaigns, _FakeRunner(_ITEMS), _pipeline_config(), _cost_policy(), slice_states=["Texas"])
    rows = {r["state"]: r["last_useful_new"] for r in conn.execute(
        "SELECT state, last_useful_new FROM leadsfinder_keyword_slices WHERE campaign_id='camp-08'")}
    assert rows == {"Ohio": 2, "Texas": 0}  # Texas returned the same two leads -> duplicates, 0 new
