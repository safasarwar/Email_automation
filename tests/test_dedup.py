"""Real tests for leadgen/dedup/{rules,pre_enrichment,post_enrichment}.py
(CLAUDE.md §12 — two required passes). Replaces the earlier skip-stub
version of this file now that the module exists.
"""

from __future__ import annotations

from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.dedup import post_enrichment, pre_enrichment
from leadgen.dedup.rules import email_conflict, find_duplicate, merge_into_canonical
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead, LeadSource


def _lead(lead_id, **overrides) -> Lead:
    defaults = dict(lead_id=lead_id, status="normalized", created_at=now_iso(), updated_at=now_iso())
    defaults.update(overrides)
    return Lead(**defaults)


def _campaign(campaign_id, **icp_overrides) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=campaign_id,
        domain="example.com",
        google_sheet_id="sheet",
        sheet_tab="Leads",
        priority=10,
        active=True,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(**icp_overrides),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


# --- rules.py --------------------------------------------------------------


def test_find_duplicate_by_email(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.insert_lead(conn, _lead("a", email="x@example.com"))
        incoming = _lead("b", email="x@example.com")
        found = find_duplicate(conn, incoming)
        assert found.lead_id == "a"
    finally:
        conn.close()


def test_find_duplicate_by_source_record_takes_priority(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.insert_lead(conn, _lead("a", email="x@example.com"))
        repository.insert_lead_source(
            conn, LeadSource(lead_id="a", source="apollo", source_record_id="rec-1", ingested_at=now_iso())
        )
        incoming = _lead("b", email="different@example.com")
        found = find_duplicate(conn, incoming, source="apollo", source_record_id="rec-1")
        assert found.lead_id == "a"
    finally:
        conn.close()


def test_find_duplicate_by_domain_and_name(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.insert_lead(
            conn, _lead("a", company_domain="example.com", first_name="Ada", last_name="Lovelace")
        )
        incoming = _lead("b", company_domain="example.com", first_name="Ada", last_name="Lovelace")
        found = find_duplicate(conn, incoming)
        assert found.lead_id == "a"
    finally:
        conn.close()


def test_find_duplicate_none_when_no_match(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.insert_lead(conn, _lead("a", email="x@example.com"))
        incoming = _lead("b", email="y@example.com")
        assert find_duplicate(conn, incoming) is None
    finally:
        conn.close()


def test_find_duplicate_never_matches_itself(tmp_path):
    conn = _db(tmp_path)
    try:
        lead = _lead("a", email="x@example.com")
        repository.insert_lead(conn, lead)
        assert find_duplicate(conn, lead) is None
    finally:
        conn.close()


def test_merge_into_canonical_prefers_new_valid_values():
    canonical = _lead("a", first_name="Ada", company_size=None)
    incoming = _lead("b", first_name=None, company_size=250)
    merged = merge_into_canonical(canonical, incoming)
    assert merged.first_name == "Ada"  # incoming blank does not overwrite
    assert merged.company_size == 250  # incoming fills a gap


# --- email is handled specially (regression: a real live test found the ---
# generic "newest non-empty wins" rule silently corrupted an
# already-verified, already-exported canonical's email the moment a
# same-domain/same-name duplicate with a DIFFERENT email arrived) ----------


def test_merge_into_canonical_keeps_existing_email_over_a_different_incoming_one():
    canonical = _lead("a", email="verified@example.com")
    incoming = _lead("b", email="different@example.com")
    merged = merge_into_canonical(canonical, incoming)
    assert merged.email == "verified@example.com"


def test_merge_into_canonical_fills_empty_canonical_email_from_incoming():
    canonical = _lead("a", email=None)
    incoming = _lead("b", email="found@example.com")
    merged = merge_into_canonical(canonical, incoming)
    assert merged.email == "found@example.com"


def test_merge_into_canonical_same_email_both_sides_is_unaffected():
    canonical = _lead("a", email="same@example.com")
    incoming = _lead("b", email="same@example.com")
    merged = merge_into_canonical(canonical, incoming)
    assert merged.email == "same@example.com"


def test_email_conflict_true_only_for_two_different_non_empty_emails():
    assert email_conflict(_lead("a", email="x@example.com"), _lead("b", email="y@example.com")) is True
    assert email_conflict(_lead("a", email="x@example.com"), _lead("b", email="x@example.com")) is False
    assert email_conflict(_lead("a", email=None), _lead("b", email="y@example.com")) is False
    assert email_conflict(_lead("a", email="x@example.com"), _lead("b", email=None)) is False


# --- pre_enrichment.process --------------------------------------------------


def test_pre_enrichment_no_duplicate_returns_lead_unchanged(tmp_path):
    conn = _db(tmp_path)
    try:
        lead = _lead("a", email="unique@example.com")
        repository.insert_lead(conn, lead)
        result, was_duplicate = pre_enrichment.process(conn, lead)
        assert was_duplicate is False
        assert result.lead_id == "a"
    finally:
        conn.close()


def test_pre_enrichment_duplicate_removes_obvious_duplicate_before_enrichment(tmp_path):
    conn = _db(tmp_path)
    try:
        canonical = _lead("a", email="dup@example.com", first_name="Ada")
        repository.insert_lead(conn, canonical)
        incoming = _lead("b", email="dup@example.com", company_size=99)
        repository.insert_lead(conn, incoming)

        result, was_duplicate = pre_enrichment.process(conn, incoming)

        assert was_duplicate is True
        assert result.lead_id == "a"
        assert result.company_size == 99  # merged in from incoming

        refetched_incoming = repository.get_lead(conn, "b")
        assert refetched_incoming.status == "duplicate"
        assert refetched_incoming.duplicate_of_lead_id == "a"
    finally:
        conn.close()


def test_pre_enrichment_conflicting_email_kept_and_recorded(tmp_path):
    conn = _db(tmp_path)
    try:
        canonical = _lead("a", company_domain="example.com", first_name="Ada", last_name="Lovelace",
                           email="verified@example.com", email_verification_status="verified")
        repository.insert_lead(conn, canonical)
        incoming = _lead("b", company_domain="example.com", first_name="Ada", last_name="Lovelace",
                          email="different@example.com")
        repository.insert_lead(conn, incoming)

        result, was_duplicate = pre_enrichment.process(conn, incoming)

        assert was_duplicate is True
        assert result.email == "verified@example.com"  # never silently overwritten
        assert result.email_verification_status == "verified"  # untouched
        errors = repository.list_processing_errors(conn)
        assert any(
            e.error_type == "conflicting_email_kept_existing" and e.stage == "dedup_pre_enrichment"
            for e in errors
        )
    finally:
        conn.close()


def test_duplicate_lead_does_not_trigger_duplicate_provider_call(tmp_path):
    """The dedup call itself makes no external call — proven structurally:
    process() takes no provider/adapter argument and every branch is pure
    DB reads/writes, so there is nothing in this function that could call a
    provider even for a duplicate."""
    conn = _db(tmp_path)
    try:
        import inspect

        source = inspect.getsource(pre_enrichment.process)
        assert "requests" not in source
        assert "provider" not in source.lower()
    finally:
        conn.close()


# --- post_enrichment.process (with candidate recompute) ----------------------


def test_post_enrichment_dedup_catches_duplicate_missed_by_pre_pass(tmp_path):
    conn = _db(tmp_path)
    try:
        campaigns = [_campaign("camp-01", geography_in=["US"])]
        repository.sync_campaigns(conn, campaigns)

        # pre-enrichment pass had no shared email/domain+name to go on
        canonical = _lead("a", email="ada@personal-email.com", first_name="Ada", last_name="Lovelace")
        repository.insert_lead(conn, canonical)
        # enrichment has since filled in company_domain for both records,
        # making the domain+name match visible only now
        incoming = _lead("b", company_domain="example.com", first_name="Ada", last_name="Lovelace", country="US")
        repository.insert_lead(conn, incoming)
        canonical.company_domain = "example.com"
        repository.update_lead(conn, canonical)

        result, was_duplicate = post_enrichment.process(conn, incoming, campaigns)

        assert was_duplicate is True
        assert result.lead_id == "a"
    finally:
        conn.close()


def test_post_enrichment_merge_recomputes_candidate_campaigns(tmp_path):
    """CLAUDE.md §12 'Post-merge consistency': after a merge, the canonical
    record's candidate set must reflect the merged data, not whatever either
    input record had before merging."""
    conn = _db(tmp_path)
    try:
        campaigns = [_campaign("camp-01", geography_in=["US"])]
        repository.sync_campaigns(conn, campaigns)

        # canonical previously had no country -> was a candidate
        canonical = _lead("a", email="ada@example.com", candidate_campaign_ids=["camp-01"])
        repository.insert_lead(conn, canonical)
        # incoming reveals (via enrichment) that this person is in Germany,
        # which should rule camp-01 out once merged
        incoming = _lead("b", email="ada@example.com", country="Germany")
        repository.insert_lead(conn, incoming)

        result, was_duplicate = post_enrichment.process(conn, incoming, campaigns)

        assert was_duplicate is True
        assert result.country == "Germany"
        assert result.candidate_campaign_ids == []
        assert result.status == "unmatched"
    finally:
        conn.close()


def test_post_enrichment_conflicting_email_kept_and_recorded(tmp_path):
    conn = _db(tmp_path)
    try:
        campaigns = [_campaign("camp-01", geography_in=["US"])]
        repository.sync_campaigns(conn, campaigns)
        canonical = _lead("a", company_domain="example.com", first_name="Ada", last_name="Lovelace",
                           email="verified@example.com", email_verification_status="verified")
        repository.insert_lead(conn, canonical)
        incoming = _lead("b", company_domain="example.com", first_name="Ada", last_name="Lovelace",
                          email="different@example.com", country="US")
        repository.insert_lead(conn, incoming)

        result, was_duplicate = post_enrichment.process(conn, incoming, campaigns)

        assert was_duplicate is True
        assert result.email == "verified@example.com"
        errors = repository.list_processing_errors(conn)
        assert any(
            e.error_type == "conflicting_email_kept_existing" and e.stage == "dedup_post_enrichment"
            for e in errors
        )
    finally:
        conn.close()


def test_post_enrichment_no_duplicate_returns_lead_unchanged(tmp_path):
    conn = _db(tmp_path)
    try:
        campaigns = [_campaign("camp-01")]
        repository.sync_campaigns(conn, campaigns)
        lead = _lead("a", email="unique@example.com")
        repository.insert_lead(conn, lead)
        result, was_duplicate = post_enrichment.process(conn, lead, campaigns)
        assert was_duplicate is False
        assert result.lead_id == "a"
    finally:
        conn.close()


# --- idempotent rerun --------------------------------------------------------


def test_rerunning_same_input_does_not_create_duplicate_leads(tmp_path):
    """Simulates the same source record being processed twice across two
    separate runs: the second run's pre-enrichment dedup must fold it into
    the first, not create a second independent lead."""
    conn = _db(tmp_path)
    try:
        first = _lead("a", email="same@example.com")
        repository.insert_lead(conn, first)
        repository.insert_lead_source(
            conn, LeadSource(lead_id="a", source="apollo", source_record_id="rec-1", ingested_at=now_iso())
        )
        pre_enrichment.process(conn, first, source="apollo", source_record_id="rec-1")

        second = _lead("b", email="same@example.com")
        repository.insert_lead(conn, second)
        result, was_duplicate = pre_enrichment.process(
            conn, second, source="apollo", source_record_id="rec-1"
        )

        assert was_duplicate is True
        assert result.lead_id == "a"
        non_duplicate_leads = repository.list_leads(conn)
        canonical_count = sum(1 for lead in non_duplicate_leads if lead.status != "duplicate")
        assert canonical_count == 1
    finally:
        conn.close()
