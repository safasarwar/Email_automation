"""2026-10-29 batch-lead importer (scripts/run_import_batch_leads_20261029.py)
- PREPARED, never run against production here. Temporary databases only."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from leadgen.campaigns.outreach_selection import select_outreach_campaign
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, LeadSource
from tests.test_daily_lead_supply import _full_lead
from tests.test_phrase_mode_comparison import CAMPAIGNS

REPO_ROOT = Path(__file__).resolve().parents[1]
BY_ID = {c.campaign_id: c for c in CAMPAIGNS}


def _load():
    path = REPO_ROOT / "scripts" / "run_import_batch_leads_20261029.py"
    spec = importlib.util.spec_from_file_location("_import_batch_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


M = _load()


def _lead(lead_id, email, domain, *, verified_days_ago=1, status="verified"):
    lead = _full_lead(lead_id)
    lead.company_name, lead.company_domain, lead.industry = f"{domain.split('.')[0]} candle co", domain, "Candles & Home Fragrance"
    lead.job_title, lead.email, lead.verified_email = "Owner", email, email
    lead.email_verification_status = status
    lead.email_verification_provider, lead.email_verification_reason = "verification_fallback_chain", "emailawesome_email_verification:VALID"
    lead.email_verified_at = (datetime.now(timezone.utc) - timedelta(days=verified_days_ago)).isoformat()
    lead.status, lead.candidate_campaign_ids = "assigned", ["camp-07"]
    return lead


def _batch_lead(conn, lead_id, email, domain, **kw):
    repository.insert_lead(conn, _lead(lead_id, email, domain, **kw))
    repository.insert_lead_source(conn, LeadSource(lead_id=lead_id, source="apify_keyword_leads_finder",
                                                   ingested_at=now_iso(), source_record_id=f"li/{lead_id}",
                                                   raw_payload={"keyword_leads_finder_campaign": "camp-07"}))
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id=lead_id, campaign_id="camp-07", assignment_status="campaign_prepared", created_at=now_iso(),
        score_breakdown={"score": 100, "title_tier_matched": "primary", "matched_rules": ["industry_in"]}))


@pytest.fixture
def dbs(tmp_path, monkeypatch):
    prod = connect(tmp_path / "prod.db")
    init_db(prod)
    repository.sync_campaigns(prod, CAMPAIGNS)
    batch = connect(tmp_path / "batch.db")
    init_db(batch)
    repository.sync_campaigns(batch, CAMPAIGNS)
    _batch_lead(batch, "ok1", "jo@glow.com", "glow.com")
    _batch_lead(batch, "dupmail", "known@old.com", "newsite.com")
    _batch_lead(batch, "dupdom", "amy@known.com", "known.com")
    _batch_lead(batch, "supp", "nope@blocked.com", "blocked.com")
    _batch_lead(batch, "stale", "s@stale.com", "stale.com", verified_days_ago=40)
    _batch_lead(batch, "unknown", "u@unk.com", "unk.com", status="unknown")
    _batch_lead(batch, "held", "h@heldco.com", "heldco.com")
    existing = _full_lead("prod1")
    existing.email, existing.company_domain = "known@old.com", "known.com"
    repository.insert_lead(prod, existing)
    repository.insert_suppression_entry(prod, type="email", value="nope@blocked.com", reason="unsubscribe")
    monkeypatch.setattr(M, "DECISIONS", {lid: ("hold" if lid == "held" else "import", "camp-07", "test")
                                          for lid in ("ok1", "dupmail", "dupdom", "supp", "stale", "unknown", "held")})
    yield tmp_path / "prod.db", prod, batch
    prod.close()
    batch.close()


def _decisions(rows):
    return {r["lead_id"]: (r["decision"], tuple(r.get("blocking_checks") or [])) for r in rows}


def test_the_plan_refuses_duplicates_suppression_and_unusable_verification(dbs):
    _, prod, batch = dbs
    got = _decisions(M.plan(prod, batch, 30))
    assert got["ok1"] == ("import", ())
    assert got["held"][0] == "hold"
    assert got["dupmail"][0] == "blocked" and "same email already in production" in got["dupmail"][1]
    assert got["dupdom"][0] == "blocked" and "company domain already in production" in got["dupdom"][1]
    assert got["supp"][0] == "blocked" and "email suppressed" in got["supp"][1]
    assert got["stale"][0] == "blocked" and got["unknown"][0] == "blocked"


def test_apply_copies_unchanged_holds_the_lead_and_is_idempotent(dbs, tmp_path):
    prod_path, prod, batch = dbs
    prod.close()
    rows = M.plan(sqlite3.connect(prod_path), batch, 30)
    result = M.apply(prod_path, batch, rows, 30)
    assert result["imported"] == 1 and Path(result["backup"]).exists()

    conn = connect(prod_path)
    try:
        lead, original = repository.get_lead(conn, "ok1"), repository.get_lead(batch, "ok1")
        for f in ("email", "verified_email", "email_verification_status", "email_verification_provider",
                  "email_verification_reason", "email_verified_at", "company_domain", "job_title"):
            assert getattr(lead, f) == getattr(original, f), f  # verification preserved, never relabelled
        assert lead.status == "blocked"
        assert repository.get_current_assignment(conn, "ok1", "camp-07").assignment_status == "assigned"
        assert repository.has_open_quarantine_entry(conn, "ok1")
        assert select_outreach_campaign(conn, lead, BY_ID) is None  # cannot be exported while held
        assert conn.execute("SELECT COUNT(*) FROM export_records").fetchone()[0] == 0
        for lid in ("dupmail", "dupdom", "supp", "stale", "unknown", "held"):
            assert repository.get_lead(conn, lid) is None
        assert repository.get_lead(conn, "prod1").email == "known@old.com"  # existing row untouched
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("leads", "lead_sources", "campaign_assignments", "quarantine_entries")}
    finally:
        conn.close()

    again = M.apply(prod_path, batch, M.plan(sqlite3.connect(prod_path), batch, 30), 30)
    assert again["imported"] == 0
    conn = connect(prod_path)
    try:
        assert {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("leads", "lead_sources", "campaign_assignments", "quarantine_entries")} == before
    finally:
        conn.close()


def test_a_failure_part_way_rolls_everything_back(dbs, monkeypatch):
    prod_path, prod, batch = dbs
    monkeypatch.setattr(M, "DECISIONS", {"ok1": ("import", "camp-07", "t"), "held": ("import", "camp-07", "t")})
    rows = M.plan(prod, batch, 30)
    prod.close()
    calls = {"n": 0}
    real = repository.get_current_assignment

    def failing(conn, lead_id, campaign_id):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return real(conn, lead_id, campaign_id)

    monkeypatch.setattr(repository, "get_current_assignment", failing)
    with pytest.raises(RuntimeError):
        M.apply(prod_path, batch, rows, 30)
    conn = connect(prod_path)
    try:
        assert repository.get_lead(conn, "ok1") is None and repository.get_lead(conn, "held") is None
        assert conn.execute("SELECT COUNT(*) FROM quarantine_entries").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_failed_backup_imports_nothing(dbs):
    prod_path, prod, batch = dbs
    rows = M.plan(prod, batch, 30)
    prod.close()

    def bad_backup(path):
        raise RuntimeError("backup failed its integrity check - nothing imported")

    with pytest.raises(RuntimeError):
        M.apply(prod_path, batch, rows, 30, backup=bad_backup)
    conn = connect(prod_path)
    try:
        assert repository.get_lead(conn, "ok1") is None
    finally:
        conn.close()


def test_the_production_decisions_cover_the_twelve_with_one_contact_per_company():
    decisions = _load().DECISIONS
    assert len(decisions) == 12
    imports = [lid for lid, (d, _, _) in decisions.items() if d == "import"]
    assert len(imports) == 7
    assert decisions["84a59b8e1f344e8ca8c86bd4d158e3ac"][0] == "hold"  # The Roman Candle
    candle_warmers = ["a110f7e088f54a8e8bcdb944b15aa162", "09dc82df694c4159823686fd82baef54",
                      "a2d6f612e1b3471fa43058c3294da0d0", "7a4461976e5f4eaab7235994419e2de5"]
    assert sum(decisions[lid][0] == "import" for lid in candle_warmers) == 1
