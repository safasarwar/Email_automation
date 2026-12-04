"""2026-10-25 nationwide discovery: every US state + DC as the slice list,
and a bounded state-level INDUSTRY pass for campaigns without a keyword list
(camp-01..04). Fake runner / local SQLite only - no network, no paid call."""

from __future__ import annotations

from pathlib import Path

from leadgen.campaigns.router import passes_current_routing_rules
from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.nationwide import IndustryLeadsFinderSource, industry_slice_key, load_nationwide_config
from leadgen.sourcing.us_states import US_STATE_NAMES
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead, LeadSource
from tests.test_keyword_leads_finder_pass import (
    _DATA_POLICY,
    _AlwaysVerified,
    _load_script,
    _multi_pipeline_config,
    _seed_apify_budget,
)

CONFIG = Path(__file__).resolve().parents[1] / "config"


def test_nationwide_config_lists_every_us_state_and_dc_exactly_once():
    cfg = load_nationwide_config(CONFIG / "nationwide_discovery.yaml")
    assert len(cfg.states) == 51 and set(cfg.states) == set(US_STATE_NAMES.values())


def test_industry_source_searches_one_state_by_confirmed_actor_industry():
    source = IndustryLeadsFinderSource(
        runner=None, actor_industries=["Consumer Goods"], actor_id="a", field_map={},
        canonical_industry="Toys & Games", campaign_id=industry_slice_key("Toys & Games"),
        state="Oregon", title_includes=["Owner"], max_items=5, max_total_charge_usd=0.05,
    )
    actor_input = source._actor_input()
    assert actor_input["companyIndustryIncludes"] == ["Consumer Goods"]
    assert actor_input["personLocationStateIncludes"] == ["Oregon"]
    assert actor_input["personLocationCountryIncludes"] == ["United States"]
    assert "companyKeywordIncludes" not in actor_input and "companyNameIncludes" not in actor_input
    assert IndustryLeadsFinderSource.NAME == "apify_industry_leads_finder"


def _lead():
    return Lead(lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(),
                company_name="Generic Holdings", company_domain="genericholdings.com", industry="Toys & Games",
                country="United States", job_title="Owner", email="o@genericholdings.com",
                verified_email="o@genericholdings.com", email_verification_status="verified", email_verified_at=now_iso())


def _broad(cid="camp-01", industries=("Toys & Games", "Gifts"), mailboxes=1):
    return Campaign(
        campaign_id=cid, campaign_name=cid, domain=f"{cid}.example.com", google_sheet_id=f"SHEET_{cid}",
        sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=[f"m{i}@{cid}.example.com" for i in range(mailboxes)],
        icp_rules=ICPRules(industry_in=list(industries), geography_in=["United States"],
                           title_keywords_primary=["Owner", "Founder", "CEO"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def test_an_industry_pass_lead_is_weak_evidence_like_a_keyword_lead():
    """2026-10-25 first live run: the Actor's industry taxonomy proved far
    broader than ours (gyms stamped CBD & Wellness, HVAC stamped Toys &
    Games), so its stamp alone must never qualify a lead - same rule as
    keyword-sourced leads; a strong (taxonomy) source still passes."""
    campaign = _broad()
    for weak in ("apify_industry_leads_finder", "apify_keyword_leads_finder"):
        src = [LeadSource(lead_id="l1", source=weak, ingested_at=now_iso())]
        assert not passes_current_routing_rules(_lead(), campaign, src), weak
    strong = [LeadSource(lead_id="l1", source="hunter_discover", ingested_at=now_iso())]
    assert passes_current_routing_rules(_lead(), campaign, strong)


def test_the_industry_pass_is_disabled_in_production_config():
    assert not load_nationwide_config(CONFIG / "nationwide_discovery.yaml").industry_pass_enabled


class _Runner:
    def __init__(self, items):
        self.items, self.calls = items, []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append(dict(actor_input))
        return ApifyRunResult(201, self.items)


_ITEMS = [{"firstName": "Ada", "lastName": "L", "title": "Owner", "email": "ada@toyforge.com",
           "emailStatus": "verified", "companyName": "Toy Forge", "companyDomain": "toyforge.com"}]


def _cost_policy():
    from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
    free = dict(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
    return CostPolicyConfig(providers={
        "apify_company_discovery": CostPolicyProvider(enabled=True, approved=True, cost_tier="free_budget",
                                                      paid_usage_authorized=False,
                                                      quota_pools=["monthly_usage_usd_x100"], quota_account="apify"),
        "verification_fallback_chain": CostPolicyProvider(**free),
    })


def _pass(module, conn, campaigns, runner, states, max_calls):
    from leadgen.export.google_sheets import InMemorySheetWriter

    sheet = InMemorySheetWriter()
    module._run_industry_leads_finder_pass(
        conn, campaigns, _multi_pipeline_config(len(campaigns)), _cost_policy(), _DATA_POLICY,
        "verification_fallback_chain", _AlwaysVerified(), {"OK": "verified"}, sheet,
        dry_run=False, slice_states=states, max_calls=max_calls, runner=runner,
    )
    return sheet


def test_the_industry_pass_is_bounded_tracks_states_and_exports_through_the_normal_gate(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_broad()]
    repository.sync_campaigns(conn, campaigns)
    try:
        runner = _Runner(_ITEMS)
        sheet = _pass(module, conn, campaigns, runner, ["Oregon", "Utah", "Iowa"], max_calls=2)
        assert len(runner.calls) == 2  # bounded by max_calls even with 3 untried states
        assert [c["personLocationStateIncludes"] for c in runner.calls] == [["Oregon"], ["Utah"]]
        assert all(c["companyIndustryIncludes"] == ["Consumer Goods"] for c in runner.calls)  # confirmed mapping only
        slices = {r["state"]: r for r in repository.list_keyword_slices(conn, industry_slice_key("Toys & Games"))}
        assert slices["Oregon"]["last_run_id"] and slices["Utah"]["last_run_id"] and not slices["Iowa"]["last_run_id"]
        # weak evidence now: "Toy Forge" has no corroborating vocabulary for a
        # broad campaign, so nothing qualifies or exports (fail closed)
        assert not sheet.rows.get(("SHEET_camp-01", "Leads"))
        log = conn.execute("SELECT * FROM search_yield_log WHERE search_kind='industry_state' ORDER BY id").fetchall()
        assert [r["qualified_leads"] for r in log] == [0, 0] and log[1]["duplicates"] == 1

        # Next run: Oregon (its last search found a NEW candidate - keep paging
        # it), then never-searched Iowa - ahead of Utah (duplicates-only).
        runner2 = _Runner(_ITEMS)
        _pass(module, conn, campaigns, runner2, ["Oregon", "Utah", "Iowa"], max_calls=2)
        assert [c["personLocationStateIncludes"] for c in runner2.calls] == [["Oregon"], ["Iowa"]]
    finally:
        conn.close()


def test_industries_without_a_confirmed_actor_value_are_never_searched(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_broad(industries=("Gifts", "Stationery"))]  # no apify_industry_mapping entry for either
    repository.sync_campaigns(conn, campaigns)
    try:
        runner = _Runner(_ITEMS)
        _pass(module, conn, campaigns, runner, ["Oregon"], max_calls=2)
        assert runner.calls == []
    finally:
        conn.close()


class _Refusing(_Runner):
    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append(dict(actor_input))
        return ApifyRunResult(402, [])  # e.g. budget/quota refusal


def test_a_refused_search_leaves_the_state_unsearched_and_stops_the_pass(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    campaigns = [_broad()]
    repository.sync_campaigns(conn, campaigns)
    try:
        runner = _Refusing([])
        _pass(module, conn, campaigns, runner, ["Oregon", "Utah"], max_calls=2)
        assert len(runner.calls) == 1
        slices = {r["state"]: r for r in repository.list_keyword_slices(conn, industry_slice_key("Toys & Games"))}
        assert not slices["Oregon"]["last_run_id"]  # still unsearched - retried next run
    finally:
        conn.close()
