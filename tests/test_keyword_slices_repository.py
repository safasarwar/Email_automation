"""Tests for the 2026-09-18 per-US-state keyword slice tracking
(schema migration 7, leadgen/storage/repository.py next_keyword_slice /
record_keyword_slice_pull / list_keyword_slices) and its small helpers."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.sourcing.us_states import US_STATE_NAMES, state_full_name
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

STATES = ["California", "Texas", "Florida"]


def _conn(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_migration_7_creates_the_slice_table(tmp_path):
    conn = _conn(tmp_path)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(leadsfinder_keyword_slices)").fetchall()]
        assert cols == ["campaign_id", "state", "status", "reset_on_next", "items_pulled", "last_run_id", "updated_at", "signature",
                        "last_useful_new"]  # migration 11 (2026-10-19)
    finally:
        conn.close()


def test_first_slice_is_the_first_configured_state_without_reset(tmp_path):
    conn = _conn(tmp_path)
    try:
        assert repository.next_keyword_slice(conn, "camp-08", STATES) == ("California", False)
        assert [s["state"] for s in repository.list_keyword_slices(conn, "camp-08")] == STATES
    finally:
        conn.close()


def test_empty_state_list_returns_none(tmp_path):
    conn = _conn(tmp_path)
    try:
        assert repository.next_keyword_slice(conn, "camp-08", []) is None
    finally:
        conn.close()


def test_pull_accumulates_items_and_only_exhaustion_advances_the_slice(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES)
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=15, exhausted=False, run_id="r1")
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=7, exhausted=False, run_id="r2")
        assert repository.next_keyword_slice(conn, "camp-08", STATES) == ("California", False)
        california = repository.list_keyword_slices(conn, "camp-08")[0]
        assert california["items_pulled"] == 22 and california["last_run_id"] == "r2"

        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=0, exhausted=True, run_id="r3")
        assert repository.next_keyword_slice(conn, "camp-08", STATES) == ("Texas", False)
    finally:
        conn.close()


def test_wrap_reopens_every_slice_with_a_one_shot_reset(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES)
        for st in STATES:
            repository.record_keyword_slice_pull(conn, "camp-08", st, items_returned=0, exhausted=True, run_id="r")

        assert repository.next_keyword_slice(conn, "camp-08", STATES) == ("California", True)
        assert all(s["status"] == "active" and s["reset_on_next"] == 1 for s in repository.list_keyword_slices(conn, "camp-08"))

        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=5, exhausted=False, run_id="r")
        assert repository.next_keyword_slice(conn, "camp-08", STATES) == ("California", False)  # reset spent once
    finally:
        conn.close()


def test_slices_are_independent_per_campaign(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-05", STATES)
        repository.next_keyword_slice(conn, "camp-08", STATES)
        repository.record_keyword_slice_pull(conn, "camp-05", "California", items_returned=0, exhausted=True, run_id="r")
        assert repository.next_keyword_slice(conn, "camp-05", STATES) == ("Texas", False)
        assert repository.next_keyword_slice(conn, "camp-08", STATES) == ("California", False)
    finally:
        conn.close()


def test_a_newly_configured_state_is_picked_up_without_disturbing_progress(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", ["California"])
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=0, exhausted=True, run_id="r")
        assert repository.next_keyword_slice(conn, "camp-08", ["California", "Ohio"]) == ("Ohio", False)
    finally:
        conn.close()


# --- 2026-10-07 "slice advancement" fix: `skip` (tried-this-run states) ----


def test_skip_excludes_an_active_state_without_touching_its_db_status(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES)
        assert repository.next_keyword_slice(conn, "camp-08", STATES, skip={"California"}) == ("Texas", False)
        california = repository.list_keyword_slices(conn, "camp-08")[0]
        assert california["status"] == "active" and california["items_pulled"] == 0  # untouched in the DB
    finally:
        conn.close()


def test_skip_does_not_persist_across_separate_calls(tmp_path):
    """`skip` is purely an in-memory, per-call exclusion - a state skipped
    on one call is offered again normally on the next (e.g. the next day's
    run), since nothing about it was ever written to the DB."""
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES)
        repository.next_keyword_slice(conn, "camp-08", STATES, skip={"California"})
        assert repository.next_keyword_slice(conn, "camp-08", STATES) == ("California", False)
    finally:
        conn.close()


def test_every_remaining_active_state_skipped_returns_none_not_a_premature_wrap(tmp_path):
    """Skipping every currently-active state must stop cleanly (None) - it
    must NOT be confused with every slice being DB-exhausted, which has a
    different, special behavior (reopen-with-reset)."""
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES)
        result = repository.next_keyword_slice(conn, "camp-08", STATES, skip=set(STATES))
        assert result is None
        assert all(s["status"] == "active" for s in repository.list_keyword_slices(conn, "camp-08"))  # unchanged
    finally:
        conn.close()


def test_skip_never_interferes_with_a_genuine_full_exhaustion_wrap(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES)
        for st in STATES:
            repository.record_keyword_slice_pull(conn, "camp-08", st, items_returned=0, exhausted=True, run_id="r")
        # even with an unrelated skip set, a TRUE full exhaustion still wraps
        assert repository.next_keyword_slice(conn, "camp-08", STATES, skip={"Ohio"}) == ("California", True)
    finally:
        conn.close()


def test_state_full_name_maps_codes_and_passes_names_through():
    assert state_full_name("CA") == "California"
    assert state_full_name("ny") == "New York"
    assert state_full_name("Texas") == "Texas"
    assert len(US_STATE_NAMES) == 51


def test_every_state_in_the_real_location_config_has_a_full_name():
    from leadgen.campaigns.loader import load_location_coverage_config

    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_location_coverage_config(repo_root / "config" / "location_coverage.yaml")
    for s in cfg.states:
        assert s.state.upper() in US_STATE_NAMES, s.state


def test_campaign_buyer_titles_dedupes_across_the_three_tiers():
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_location_sourcing_cycle.py"
    spec = importlib.util.spec_from_file_location("_rlsc_titles_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    campaign = Campaign(
        campaign_id="camp-05", campaign_name="c", domain="d", google_sheet_id="s", sheet_tab="Leads", priority=1,
        active=True, config_version=1, mailboxes=["a@d"], minimum_score=60, exclusions=[], template_ids=TemplateIds(),
        icp_rules=ICPRules(
            industry_in=["x"], geography_in=["United States"],
            title_keywords_primary=["Owner", "Buyer"], title_keywords_secondary=["Buyer", "General Manager"],
            title_keywords_executive=["COO", "Owner"],
        ),
    )
    assert module._campaign_buyer_titles(campaign) == ["Owner", "Buyer", "General Manager", "COO"]


# --- 2026-09-21: keyword edits restart a campaign's slices (migration 8) ------


def test_changing_the_keyword_signature_restarts_exhausted_slices(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES, signature="old")
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=9, exhausted=True, run_id="r")
        repository.record_keyword_slice_pull(conn, "camp-08", "Texas", items_returned=4, exhausted=True, run_id="r")
        assert repository.next_keyword_slice(conn, "camp-08", STATES, signature="old") == ("Florida", False)

        # keywords edited -> new signature -> every slice is active again, counters cleared
        assert repository.next_keyword_slice(conn, "camp-08", STATES, signature="new") == ("California", False)
        slices = repository.list_keyword_slices(conn, "camp-08")
        assert all(s["status"] == "active" and s["items_pulled"] == 0 for s in slices)
    finally:
        conn.close()


def test_an_unchanged_signature_keeps_progress(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES, signature="same")
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=9, exhausted=True, run_id="r")
        assert repository.next_keyword_slice(conn, "camp-08", STATES, signature="same") == ("Texas", False)
        assert repository.list_keyword_slices(conn, "camp-08")[0]["status"] == "exhausted"
    finally:
        conn.close()


def test_a_signature_change_only_affects_that_campaign(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-05", STATES, signature="a")
        repository.next_keyword_slice(conn, "camp-08", STATES, signature="b")
        repository.record_keyword_slice_pull(conn, "camp-05", "California", items_returned=0, exhausted=True, run_id="r")
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=0, exhausted=True, run_id="r")

        repository.next_keyword_slice(conn, "camp-08", STATES, signature="b2")  # only camp-08's keywords changed

        assert repository.list_keyword_slices(conn, "camp-05")[0]["status"] == "exhausted"
        assert repository.list_keyword_slices(conn, "camp-08")[0]["status"] == "active"
    finally:
        conn.close()


def test_legacy_rows_with_no_recorded_signature_are_restarted_once_then_stable(tmp_path):
    conn = _conn(tmp_path)
    try:
        repository.next_keyword_slice(conn, "camp-08", STATES)  # no signature (pre-migration-8 behaviour)
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=0, exhausted=True, run_id="r")

        assert repository.next_keyword_slice(conn, "camp-08", STATES, signature="s1") == ("California", False)  # restarted once
        repository.record_keyword_slice_pull(conn, "camp-08", "California", items_returned=0, exhausted=True, run_id="r")
        assert repository.next_keyword_slice(conn, "camp-08", STATES, signature="s1") == ("Texas", False)  # now stable
    finally:
        conn.close()


def test_keyword_signature_changes_with_keywords_names_or_titles_but_not_order():
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_location_sourcing_cycle.py"
    spec = importlib.util.spec_from_file_location("_rlsc_sig_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    from leadgen.campaigns.schema import LeadsFinderKeywords

    def camp(kws, names):
        return Campaign(
            campaign_id="camp-08", campaign_name="c", domain="d", google_sheet_id="s", sheet_tab="Leads", priority=1,
            active=True, config_version=1, mailboxes=["a@d"], minimum_score=60, exclusions=[], template_ids=TemplateIds(),
            icp_rules=ICPRules(industry_in=["x"], geography_in=["United States"]),
            leadsfinder_keywords=LeadsFinderKeywords(company_keyword_includes=kws, company_name_includes=names, stamp_industry="x"),
        )

    base = module._keyword_signature(camp(["soap", "bath"], ["soap"]), ["Owner"])
    assert base == module._keyword_signature(camp(["bath", "soap"], ["soap"]), ["Owner"])  # order-insensitive
    assert base != module._keyword_signature(camp(["soap", "bath", "body butter"], ["soap"]), ["Owner"])
    assert base != module._keyword_signature(camp(["soap", "bath"], ["soap", "suds"]), ["Owner"])
    assert base != module._keyword_signature(camp(["soap", "bath"], ["soap"]), ["Owner", "CEO"])


# --- 2026-10-19 order="least_recently_pulled" --------------------------------


def _slices_db(tmp_path):
    from leadgen.storage.db import connect, init_db

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_least_recently_pulled_order_productive_then_never_pulled_then_oldest(tmp_path):
    import time

    from leadgen.storage import repository

    conn = _slices_db(tmp_path)
    try:
        states = ["California", "Texas", "Ohio", "Utah"]
        repository.next_keyword_slice(conn, "camp-05", states, signature="sig")  # seed rows
        repository.record_keyword_slice_pull(conn, "camp-05", "California", items_returned=15, exhausted=False, run_id="r1", useful_new=0)
        time.sleep(0.01)
        repository.record_keyword_slice_pull(conn, "camp-05", "Texas", items_returned=15, exhausted=False, run_id="r2", useful_new=0)
        time.sleep(0.01)
        repository.record_keyword_slice_pull(conn, "camp-05", "Ohio", items_returned=15, exhausted=False, run_id="r3", useful_new=4)

        order = []
        skip: set[str] = set()
        while True:
            nxt = repository.next_keyword_slice(conn, "camp-05", states, signature="sig", skip=skip, order="least_recently_pulled")
            if nxt is None:
                break
            order.append(nxt[0])
            skip.add(nxt[0])
        # productive (Ohio) first, then never pulled (Utah), then oldest duplicate-only first
        assert order == ["Ohio", "Utah", "California", "Texas"]
        # the default order is unchanged
        assert repository.next_keyword_slice(conn, "camp-05", states, signature="sig")[0] == "California"
    finally:
        conn.close()


def test_unknown_slice_order_is_rejected(tmp_path):
    import pytest

    from leadgen.storage import repository

    conn = _slices_db(tmp_path)
    try:
        with pytest.raises(ValueError):
            repository.next_keyword_slice(conn, "camp-05", ["Ohio"], order="random")
    finally:
        conn.close()
