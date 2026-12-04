"""2026-10-29: the global known-domain exclusion inside the DAILY keyword
pass (scripts/run_location_sourcing_cycle.py _run_keyword_leads_finder_pass,
config/keyword_discovery.yaml domain_exclusion).

Fake runner only - no Apify call, no network; every database is a temporary
file, so no production lead, assignment, export or search progress changes."""

from __future__ import annotations

import dataclasses

from leadgen.campaigns.schema import MailboxDistributionEntry
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.keyword_variations import KeywordDiscoveryConfig, load_keyword_discovery_config
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from tests.test_daily_lead_supply import _full_lead
from tests.test_keyword_leads_finder_pass import (
    REPO_ROOT, _call, _campaign, _cost_policy, _load_script, _pipeline_config, _seed_apify_budget,
)

ON = KeywordDiscoveryConfig(exclude_known_domains=True, max_excluded_domains=5000)
MODULE = _load_script()


def _pc2():
    return dataclasses.replace(_pipeline_config(), expected_campaign_count=2, expected_total_mailboxes=2,
                               expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=1)])


def _item(email, company, domain):
    return {"firstName": "A", "lastName": "B", "title": "Owner", "email": email, "emailStatus": "verified",
            "companyName": company, "companyDomain": domain}


class _Runner:
    """Queued (status_code, items) per call; records every actor input. Never touches the network."""

    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append(dict(actor_input))
        status, items = self.responses.pop(0) if self.responses else (201, [])
        return ApifyRunResult(status, items)


def _db(tmp_path, domains=()):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    for i, (domain, industry) in enumerate(domains):
        lead = _full_lead(f"known{i}")
        lead.company_domain, lead.industry, lead.email = domain, industry, f"x{i}@{domain}"
        repository.insert_lead(conn, lead)
    return conn


def _one(conn):
    campaigns = [_campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    return campaigns


def _two(conn):
    campaigns = [_campaign("camp-07", "Candles & Home Fragrance", ["candle"]),
                 _campaign("camp-08", "Soap & Bath", ["soap"])]
    repository.sync_campaigns(conn, campaigns)
    return campaigns


def _state(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("leads", "campaign_assignments", "export_records", "leadsfinder_keyword_slices",
                      "leadsfinder_query_terms", "search_yield_log")}


def test_production_config_enables_it_with_a_guard_and_keeps_phrase_mode_off():
    kd = load_keyword_discovery_config(REPO_ROOT / "config" / "keyword_discovery.yaml")
    assert kd.exclude_known_domains and kd.max_excluded_domains == 5000 and kd.company_keyword_mode is None


def test_every_known_domain_across_campaigns_is_sent_exactly(tmp_path):
    conn = _db(tmp_path, [("HaloSoap.com", "Soap & Bath"), ("glowcandle.com", "Candles & Home Fragrance"),
                          ("acme.com", "Food & Beverage"), ("shop.brandx.com", "Gifts")])
    runner = _Runner([(201, [_item("ann@newsoap.com", "New Soap", "newsoap.com")])])

    _call(MODULE, conn, _one(conn), runner, _pipeline_config(), _cost_policy(), keyword_discovery_config=ON)

    sent = runner.calls[0]
    assert sent["companyDomainExcludes"] == ["acme.com", "glowcandle.com", "halosoap.com", "shop.brandx.com"]
    assert sent["companyDomainMatchMode"] == "strict"  # exact domains only, never "contains"
    assert "brandx.com" not in sent["companyDomainExcludes"]  # a subdomain is not its parent


def test_domains_returned_earlier_in_the_pass_are_excluded_from_later_searches(tmp_path):
    conn = _db(tmp_path, [("halosoap.com", "Soap & Bath")])
    no_email = {"firstName": "N", "lastName": "E", "title": "Owner", "companyName": "Wick Co", "companyDomain": "wickco.com"}
    runner = _Runner([(201, [_item("bo@glowcandle.com", "Glow Candle", "glowcandle.com"), no_email]),
                      (201, [_item("cy@purebar.com", "Pure Bar Soap", "purebar.com")])])

    _call(MODULE, conn, _two(conn), runner, _pc2(), _cost_policy(), keyword_discovery_config=ON)

    assert len(runner.calls) == 2
    first, second = (set(c["companyDomainExcludes"]) for c in runner.calls)
    assert first == {"halosoap.com"}
    assert second == {"halosoap.com", "glowcandle.com", "wickco.com"}  # incl. an item without an email


def test_a_large_list_is_passed_whole_and_one_over_the_guard_makes_no_call(tmp_path):
    conn = _db(tmp_path, [(f"brand{i:04d}.com", "Gifts") for i in range(2000)])
    campaigns = _one(conn)
    runner = _Runner([(201, [])])
    _call(MODULE, conn, campaigns, runner, _pipeline_config(), _cost_policy(), keyword_discovery_config=ON)
    assert len(runner.calls[0]["companyDomainExcludes"]) == 2000  # nothing dropped

    guarded = _Runner([(201, [])])
    before = _state(conn)
    _call(MODULE, conn, campaigns, guarded, _pipeline_config(), _cost_policy(),
          keyword_discovery_config=dataclasses.replace(ON, max_excluded_domains=1999))
    assert guarded.calls == []  # never truncated, never sent unfiltered - simply no paid call
    assert _state(conn) == before


def test_an_actor_rejection_stops_the_pass_with_no_unfiltered_retry(tmp_path):
    conn = _db(tmp_path, [("halosoap.com", "Soap & Bath")])
    campaigns = _two(conn)
    runner = _Runner([(400, None), (201, [_item("x@y.com", "Y Soap", "y.com")])])
    before = _state(conn)

    _call(MODULE, conn, campaigns, runner, _pc2(), _cost_policy(), keyword_discovery_config=ON)

    assert len(runner.calls) == 1 and "companyDomainExcludes" in runner.calls[0]
    after = _state(conn)
    for table in ("leads", "campaign_assignments", "export_records", "search_yield_log"):
        assert after[table] == before[table], table  # no lead, no assignment, nothing recorded as searched
    # query terms are registered at pass setup, as always - none is recorded as searched
    assert conn.execute("SELECT COALESCE(SUM(times_searched), 0) FROM leadsfinder_query_terms").fetchone()[0] == 0
    # the slice's tracking row (created before the call, as always) records no pull
    assert [tuple(r) for r in conn.execute(
        "SELECT items_pulled, COALESCE(last_useful_new, 0) FROM leadsfinder_keyword_slices")] in ([], [(0, 0)])


def test_a_filter_that_is_not_honoured_stops_before_the_next_paid_call(tmp_path):
    conn = _db(tmp_path, [("halosoap.com", "Soap & Bath")])
    runner = _Runner([(201, [_item("old@halosoap.com", "Halo Soap", "halosoap.com")]),
                      (201, [_item("x@y.com", "Y Soap", "y.com")])])

    _call(MODULE, conn, _two(conn), runner, _pc2(), _cost_policy(), keyword_discovery_config=ON)

    assert len(runner.calls) == 1


def test_an_exclusion_list_that_cannot_be_built_makes_no_call(tmp_path, monkeypatch):
    import leadgen.sourcing.domain_exclusion as dx

    conn = _db(tmp_path, [("halosoap.com", "Soap & Bath")])

    def broken(*a, **k):
        raise RuntimeError("database locked")

    monkeypatch.setattr(dx, "build_exclusion_list", broken)
    runner = _Runner([(201, [])])
    _call(MODULE, conn, _one(conn), runner, _pipeline_config(), _cost_policy(), keyword_discovery_config=ON)
    assert runner.calls == []


def test_with_the_option_off_the_request_is_unchanged(tmp_path):
    conn = _db(tmp_path, [("halosoap.com", "Soap & Bath")])
    runner = _Runner([(201, [])])
    _call(MODULE, conn, _one(conn), runner, _pipeline_config(), _cost_policy(),
          keyword_discovery_config=KeywordDiscoveryConfig())
    assert "companyDomainExcludes" not in runner.calls[0] and "companyDomainMatchMode" not in runner.calls[0]


# --- 2026-10-30: title-independent role filter (config/keyword_discovery.yaml role_filter) ---

ROLE = dataclasses.replace(ON, title_independent=True,
                           function_excludes=["human_resources", "information_technology", "support", "education"])


def test_production_role_filter_is_enabled_with_function_exclusions_only():
    kd = load_keyword_discovery_config(REPO_ROOT / "config" / "keyword_discovery.yaml")
    assert kd.title_independent is True  # 2026-11-02 client approval
    assert kd.exclude_known_domains and kd.company_keyword_mode is None  # exclusion on, phrase mode off
    assert set(kd.function_excludes) == {"human_resources", "information_technology", "support", "education"}


def test_default_still_sends_buyer_titles_and_no_role_filter(tmp_path):
    conn = _db(tmp_path)
    runner = _Runner([(201, [])])
    _call(MODULE, conn, _one(conn), runner, _pipeline_config(), _cost_policy(), keyword_discovery_config=ON)
    sent = runner.calls[0]
    assert sent["personTitleIncludes"]  # unchanged behaviour while role_filter is off
    assert "functionExcludes" not in sent and "seniorityIncludes" not in sent


def test_role_filter_sends_no_titles_no_seniority_only_function_excludes(tmp_path):
    conn = _db(tmp_path, [("halosoap.com", "Soap & Bath")])
    runner = _Runner([(201, [])])
    _call(MODULE, conn, _one(conn), runner, _pipeline_config(), _cost_policy(), keyword_discovery_config=ROLE)
    sent = runner.calls[0]
    assert "personTitleIncludes" not in sent
    assert "seniorityIncludes" not in sent and "seniorityExcludes" not in sent
    assert set(sent["functionExcludes"]) == {"human_resources", "information_technology", "support", "education"}
    assert sent["roleMatchMode"] == "all"
    assert sent["companyDomainExcludes"] == ["halosoap.com"]  # global exclusion unchanged


def test_role_filter_lead_with_non_senior_title_still_needs_business_evidence(tmp_path):
    """Title no longer blocks discovery - but a keyword lead is never exported
    on its name alone: without relevant homepage evidence (none offline) it
    is rejected, not exported."""
    conn = _db(tmp_path)
    item = dict(_item("pat@purebarsoap.com", "Pure Bar Soap", "purebarsoap.com"), title="Production Associate")
    runner = _Runner([(201, [item])])
    _call(MODULE, conn, _one(conn), runner, _pipeline_config(), _cost_policy(), keyword_discovery_config=ROLE)
    lead = repository.find_lead_by_email(conn, "pat@purebarsoap.com")
    assert lead is not None  # discovered despite a non-senior title
    assert conn.execute("SELECT COUNT(*) FROM export_records WHERE status = 'exported'").fetchone()[0] == 0


def test_role_filter_signature_differs_and_default_signature_is_unchanged():
    campaign = _campaign("camp-08", "Soap & Bath", ["soap"])
    titles = MODULE._campaign_buyer_titles(campaign)
    assert MODULE._keyword_signature(campaign, titles) == MODULE._keyword_signature(campaign, titles, None)
    assert MODULE._keyword_signature(campaign, [], ["support"]) != MODULE._keyword_signature(campaign, titles)


def test_role_filter_config_rejects_unknown_functions_and_an_empty_filter(tmp_path):
    import pytest

    bad = tmp_path / "kd.yaml"
    bad.write_text("role_filter:\n  enabled: true\n  function_excludes: [hr]\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_keyword_discovery_config(bad)
    empty = tmp_path / "kd2.yaml"
    empty.write_text("role_filter:\n  enabled: true\n  function_excludes: []\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_keyword_discovery_config(empty)
