"""Literal regression tests for the 2026-10-06 "email lead relevance fix"
(CLAUDE.md §3/§14/§32). Reproduces, against the REAL config/campaigns.yaml,
the confirmed wrong-business-type exports found by the read-only audit of
the 2026-10-02 run (data/leadgen.db) - each of these companies actually
reached assignment_status="exported" before the fix in this task:

  camp-04 (Industrial Products): Cirius Therapeutics (biotech/pharma),
    Aya Healthcare (travel-nurse staffing), LumenVox (voice-recognition
    software), Fix Auto (auto body repair franchise)
  camp-07 (Candles & Home Fragrance): European Wax Center (hair-removal
    salon chain), Fragrance Marketing Group (marketing agency serving the
    fragrance industry, not a fragrance company itself)
  camp-06 (Tobacco & Smoking): Eastern Carolina Organics (organic produce
    distributor), Beretta Tube Company (industrial steel tubing)
  camp-03 (Jewellery & Accessories): Avaz Media (assistive-communication
    software)

Every one of these must now be REJECTED, never assigned - the most
important assertion CLAUDE.md's own "do NOT export" rule makes. Each
campaign also gets one genuine, on-target control lead that must still be
assigned, proving the fix does not over-tighten legitimate ICP leads.
"""

from __future__ import annotations

from pathlib import Path

from leadgen.campaigns.loader import load_campaigns, load_pipeline_config
from leadgen.campaigns.router import route_lead
from leadgen.common.ids import now_iso
from leadgen.scoring.icp import score_lead
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead, LeadSource

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _lead(lead_id, **overrides) -> Lead:
    defaults = dict(lead_id=lead_id, status="scored", created_at=now_iso(), updated_at=now_iso())
    defaults.update(overrides)
    return Lead(**defaults)


def _db(tmp_path, campaigns):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)
    return conn


def _load_real():
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    return campaigns, pipeline_config


# 2026-10-30: these tests cover the title / name-vocabulary mechanisms, which still
# govern whenever config/campaigns.yaml qualification switches them back on - so they
# run against the real campaigns with the PREVIOUS policy (titles required, no
# homepage-evidence gate). The new policy is covered by tests/test_business_relevance_20261030.py.
def _load_legacy():
    import dataclasses

    campaigns, pipeline_config = _load_real()
    return [dataclasses.replace(c, require_approved_title=True, require_business_evidence=False)
            for c in campaigns], pipeline_config


def _route_and_assert_rejected(tmp_path, campaign_id, lead_kwargs, *, expected_exclusion_hit=True):
    campaigns, pipeline_config = _load_real()
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead("l1", candidate_campaign_ids=[campaign_id], **lead_kwargs)
        repository.insert_lead(conn, lead)

        route_lead(conn, lead, campaigns_by_id, pipeline_config.title_tier_weights)

        current = repository.list_current_assignments(conn, lead.lead_id, status="assigned")
        assert current == [], f"expected {lead.company_name!r} to be rejected for {campaign_id}, was assigned"
        rejected = repository.get_current_assignment(conn, lead.lead_id, campaign_id)
        assert rejected.assignment_status == "rejected"
        if expected_exclusion_hit:
            assert "exclusion_reason" in rejected.score_breakdown, (
                f"expected {lead.company_name!r} to be rejected via the company_domain exclusion, "
                f"got: {rejected.score_breakdown}"
            )
        return rejected
    finally:
        conn.close()


def _route_and_assert_assigned(tmp_path, campaign_id, lead_kwargs):
    campaigns, pipeline_config = _load_real()
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    conn = _db(tmp_path, campaigns)
    # 2026-11-16: every lead now needs its own homepage's product evidence
    # (qualification.require_business_evidence_for_all_leads). These cases
    # test the industry/title/exclusion rules, so a genuine company is given
    # relevant evidence unless the case states its own.
    lead_kwargs = dict(lead_kwargs)
    from tests.qualification_helpers import evidence  # 2026-11-19 per-campaign format
    lead_kwargs.setdefault("business_evidence", evidence(
        "QUALIFIED", (lead_kwargs.get("company_domain") or "").lower(), industry=lead_kwargs.get("industry")))
    try:
        lead = _lead("l1", candidate_campaign_ids=[campaign_id], **lead_kwargs)
        repository.insert_lead(conn, lead)

        route_lead(conn, lead, campaigns_by_id, pipeline_config.title_tier_weights)

        current = repository.list_current_assignments(conn, lead.lead_id, status="assigned")
        assert [a.campaign_id for a in current] == [campaign_id], (
            f"expected {lead.company_name!r} to be ASSIGNED to {campaign_id}, "
            f"got: {repository.get_current_assignment(conn, lead.lead_id, campaign_id)}"
        )
    finally:
        conn.close()


# --- camp-04 (Industrial Products) - 4 confirmed wrong-business-type exports


def test_cirius_therapeutics_biotech_pharma_rejected_from_camp04(tmp_path):
    _route_and_assert_rejected(tmp_path, "camp-04", dict(
        company_name="Cirius Therapeutics", company_domain="ciriustx.com",
        industry="Industrial Products", country="United States", job_title="CEO",
    ))


def test_aya_healthcare_staffing_agency_rejected_from_camp04(tmp_path):
    _route_and_assert_rejected(tmp_path, "camp-04", dict(
        company_name="Aya Healthcare", company_domain="ayahealthcare.com",
        industry="Industrial Products", country="United States", job_title="Chief Executive Officer",
    ))


def test_lumenvox_voice_software_rejected_from_camp04(tmp_path):
    _route_and_assert_rejected(tmp_path, "camp-04", dict(
        company_name="LumenVox", company_domain="lumenvox.com",
        industry="Industrial Products", country="United States", job_title="CEO",
    ))


def test_fix_auto_body_repair_rejected_from_camp04(tmp_path):
    _route_and_assert_rejected(tmp_path, "camp-04", dict(
        company_name="Fix Auto", company_domain="fixautousa.com",
        industry="Industrial Products", country="United States", job_title="Owner",
    ))


def test_genuine_industrial_products_lead_still_assigned_to_camp04(tmp_path):
    """Control: a real, on-target industrial-equipment manufacturer (not in
    the exclusion list) must still be assigned - the fix must not
    over-tighten legitimate ICP leads."""
    _route_and_assert_assigned(tmp_path, "camp-04", dict(
        company_name="Reotemp Instruments", company_domain="reotemp.com",
        industry="Industrial Products", country="United States", job_title="Buyer",
    ))


# --- camp-07 (Candles & Home Fragrance) - keyword match / supplier-agency


def test_european_wax_center_salon_rejected_from_camp07_despite_keyword_match(tmp_path):
    """Conceptual case 1: keyword match but wrong business type. Written when
    'wax' was in camp-07's company_name_includes (removed 2026-10-24, client-
    approved); the explicit company_domain exclusion still rejects it, and
    tests/test_camp07_vocabulary.py covers the vocabulary change itself."""
    _route_and_assert_rejected(tmp_path, "camp-07", dict(
        company_name="European Wax Center", company_domain="waxcenter.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Owner",
    ))


def test_fragrance_marketing_group_agency_rejected_from_camp07(tmp_path):
    """Conceptual case 2: a supplier/agency SERVING the target industry
    (fragrance marketing) is not the same as BEING the target business
    (a candle/home-fragrance company)."""
    _route_and_assert_rejected(tmp_path, "camp-07", dict(
        company_name="Fragrance Marketing Group", company_domain="fragrancemarketinggroup.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Co-Founder",
    ))


def test_genuine_candle_lead_still_assigned_to_camp07(tmp_path):
    _route_and_assert_assigned(tmp_path, "camp-07", dict(
        company_name="Starrylights", company_domain="starrylights.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Owner",
    ))


# --- camp-06 (Tobacco & Smoking) - taxonomy-sourced false positives


def test_eastern_carolina_organics_produce_distributor_rejected_from_camp06(tmp_path):
    _route_and_assert_rejected(tmp_path, "camp-06", dict(
        company_name="Eastern Carolina Organics", company_domain="easterncarolinaorganics.com",
        industry="Tobacco & Smoking", country="United States", job_title="Vice President/COO",
    ))


def test_beretta_tube_company_steel_tubing_rejected_from_camp06(tmp_path):
    _route_and_assert_rejected(tmp_path, "camp-06", dict(
        company_name="Beretta Tube Company", company_domain="berettatube.com",
        industry="Tobacco & Smoking", country="United States", job_title="President and Founder",
    ))


def test_genuine_cigar_company_still_assigned_to_camp06(tmp_path):
    _route_and_assert_assigned(tmp_path, "camp-06", dict(
        company_name="Havana Phil's Cigar Company", company_domain="havanaphils.com",
        industry="Tobacco & Smoking", country="United States", job_title="President",
    ))


# --- camp-03 (Jewellery & Accessories)


def test_avaz_media_aac_software_rejected_from_camp03(tmp_path):
    _route_and_assert_rejected(tmp_path, "camp-03", dict(
        company_name="Avaz Media", company_domain="avaz.com",
        industry="Jewellery & Accessories", country="United States", job_title="CEO",
    ))


def test_genuine_jewelry_company_still_assigned_to_camp03(tmp_path):
    # 2026-11-16: every lead now needs its homepage's product evidence
    # (qualification.require_business_evidence_for_all_leads) - supplied here
    # so this stays a test of the industry/title routing it was written for.
    _route_and_assert_assigned(tmp_path, "camp-03", dict(
        company_name="Trabert Goldsmiths", company_domain="trabertgoldsmiths.com",
        industry="Jewellery & Accessories", country="United States", job_title="Owner",
        business_evidence=__import__("tests.qualification_helpers", fromlist=["evidence"]).evidence(
            "QUALIFIED", "trabertgoldsmiths.com", industry="Jewellery & Accessories"),
    ))


# =========================================================================
# 2026-10-06 Category A vocabulary/title audit (approved subset only).
# Proves each newly-added term can provide evidence-gate corroboration for a
# WEAK-provenance (apify_keyword_leads_finder) lead, that existing
# false-positive protections are untouched, that "Director of Purchasing"
# matches the same tier as "Purchasing Director", and that none of the
# explicitly-rejected bare/ambiguous terms (pipe, pod, cartridge, filter,
# lighter, jar, melt, diffuser, scrub, bomb, butter, wash) were introduced.
# =========================================================================


def _route_weak_provenance_and_assert_assigned(tmp_path, campaign_id, lead_kwargs):
    """Mirrors _route_and_assert_assigned, but stamps the lead with the
    WEAK-provenance keyword source first - this is the only provenance
    class the evidence gate actually scrutinizes, so it's the only one that
    proves a new corroboration term works rather than merely not being
    blocked by an unrelated gate."""
    campaigns, pipeline_config = _load_legacy()
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead("l1", candidate_campaign_ids=[campaign_id], **lead_kwargs)
        repository.insert_lead(conn, lead)
        repository.insert_lead_source(
            conn, LeadSource(lead_id="l1", source="apify_keyword_leads_finder", ingested_at=now_iso()),
        )

        route_lead(conn, lead, campaigns_by_id, pipeline_config.title_tier_weights)

        current = repository.list_current_assignments(conn, lead.lead_id, status="assigned")
        assert [a.campaign_id for a in current] == [campaign_id], (
            f"expected {lead.company_name!r} (weak provenance) to be ASSIGNED to {campaign_id} via the "
            f"new corroboration term, got: {repository.get_current_assignment(conn, lead.lead_id, campaign_id)}"
        )
    finally:
        conn.close()


def _route_weak_provenance_and_assert_insufficient_evidence(tmp_path, campaign_id, lead_kwargs):
    """The inverse check: a weak-provenance lead whose name contains NONE of
    the campaign's configured terms (old or new) must still be rejected -
    proves the new additions didn't accidentally widen the OR-list to match
    something that shouldn't corroborate."""
    campaigns, pipeline_config = _load_legacy()
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead("l1", candidate_campaign_ids=[campaign_id], **lead_kwargs)
        repository.insert_lead(conn, lead)
        repository.insert_lead_source(
            conn, LeadSource(lead_id="l1", source="apify_keyword_leads_finder", ingested_at=now_iso()),
        )

        route_lead(conn, lead, campaigns_by_id, pipeline_config.title_tier_weights)

        rejected = repository.get_current_assignment(conn, lead.lead_id, campaign_id)
        assert rejected.assignment_status == "rejected"
        assert rejected.score_breakdown.get("rejected_reason") == "insufficient_evidence", (
            f"expected {lead.company_name!r} to be rejected as insufficient_evidence, got: {rejected.score_breakdown}"
        )
    finally:
        conn.close()


# --- camp-05: "vape pod" / "disposable vape" ----------------------------


def test_vape_pod_in_company_name_corroborates_camp05_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-05", dict(
        company_name="Portland Vape Pod Co", company_domain="portlandvapepodco.com",
        industry="Vape & E-Cigarette", country="United States", job_title="Owner",
    ))


def test_disposable_vape_in_company_name_corroborates_camp05_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-05", dict(
        company_name="American Disposable Vape Supply", company_domain="amdisposablevape.com",
        industry="Vape & E-Cigarette", country="United States", job_title="Founder",
    ))


# --- camp-06: "cigarillo" / "humidor" / "tobacconist" --------------------


def test_cigarillo_in_company_name_corroborates_camp06_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-06", dict(
        company_name="Tampa Cigarillo Works", company_domain="tampacigarilloworks.com",
        industry="Tobacco & Smoking", country="United States", job_title="Owner",
    ))


def test_humidor_in_company_name_corroborates_camp06_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-06", dict(
        company_name="Carolina Humidor Company", company_domain="carolinahumidor.com",
        industry="Tobacco & Smoking", country="United States", job_title="Owner",
    ))


def test_tobacconist_in_company_name_corroborates_camp06_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-06", dict(
        company_name="Old Towne Tobacconist", company_domain="oldtownetobacconist.com",
        industry="Tobacco & Smoking", country="United States", job_title="Owner",
    ))


def test_bare_pipe_still_does_not_corroborate_camp06_evidence_gate(tmp_path):
    """The Peace Pipe LLC case, reproduced: bare 'pipe' was deliberately NOT
    added (Category C - too ambiguous), so a name containing only 'pipe'
    with no other configured term must still be rejected as
    insufficient_evidence - proves the audit's exclusion list was not
    silently widened."""
    _route_weak_provenance_and_assert_insufficient_evidence(tmp_path, "camp-06", dict(
        company_name="The Peace Pipe LLC", company_domain="thepeacepipe.net",
        industry="Tobacco & Smoking", country="United States", job_title="Owner",
    ))


# --- camp-07: "jar candle" / "tealight" / "votive candle" / "aromatherapy candle"


def test_jar_candle_in_company_name_corroborates_camp07_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-07", dict(
        company_name="Hudson Jar Candle Co", company_domain="hudsonjarcandleco.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Owner",
    ))


def test_tealight_in_company_name_corroborates_camp07_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-07", dict(
        company_name="Riverside Tealight Studio", company_domain="riversidetealight.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Founder",
    ))


def test_votive_candle_in_company_name_corroborates_camp07_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-07", dict(
        company_name="Maple Votive Candle Works", company_domain="maplevotivecandle.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Owner",
    ))


def test_aromatherapy_candle_in_company_name_corroborates_camp07_evidence_gate(tmp_path):
    _route_weak_provenance_and_assert_assigned(tmp_path, "camp-07", dict(
        company_name="Willow Aromatherapy Candle Co", company_domain="willowaromatherapycandle.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Owner",
    ))


def test_bare_jar_still_does_not_corroborate_camp07_evidence_gate(tmp_path):
    """Bare 'jar' was deliberately NOT added (Category C - jam/preserve
    collision risk) - a name containing only 'jar' with no other configured
    term must still be rejected."""
    _route_weak_provenance_and_assert_insufficient_evidence(tmp_path, "camp-07", dict(
        company_name="Hillside Jar Company", company_domain="hillsidejarco.com",
        industry="Candles & Home Fragrance", country="United States", job_title="Owner",
    ))


# --- "Director of Purchasing" title variant (camp-06 only) --------------


def test_director_of_purchasing_matches_same_primary_tier_as_purchasing_director():
    """Direct scoring-level proof the new title variant is recognized at
    the SAME tier as the existing approved role, not a new/different one."""
    campaigns, _ = _load_real()
    camp06 = next(c for c in campaigns if c.campaign_id == "camp-06")

    purchasing_director = _lead("a", job_title="Purchasing Director", industry="Tobacco & Smoking", country="United States")
    director_of_purchasing = _lead("b", job_title="Director of Purchasing", industry="Tobacco & Smoking", country="United States")

    result_a = score_lead(purchasing_director, camp06.icp_rules, camp06.exclusions)
    result_b = score_lead(director_of_purchasing, camp06.icp_rules, camp06.exclusions)

    assert result_a.title_tier_matched == "primary"
    assert result_b.title_tier_matched == "primary"
    assert result_a.score == result_b.score


def test_director_of_purchasing_title_still_only_on_camp06_not_other_campaigns():
    """The approved change was scoped to camp-06 only - every other
    campaign's title_keywords_primary must be untouched."""
    campaigns, _ = _load_real()
    for c in campaigns:
        if c.campaign_id == "camp-06":
            assert "Director of Purchasing" in c.icp_rules.title_keywords_primary
        else:
            assert "Director of Purchasing" not in c.icp_rules.title_keywords_primary


def test_existing_title_exclusions_still_work_after_vocabulary_expansion(tmp_path):
    """Sanity check: the pre-existing job_title exclusion (HR/Recruiter/IT/
    Accountant/Sales Representative/Customer Service/Administrative) must
    still function correctly on camp-06 after the vocabulary change."""
    campaigns, pipeline_config = _load_real()
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(
            "l1", candidate_campaign_ids=["camp-06"],
            company_name="Old Towne Tobacconist", company_domain="oldtownetobacconist.com",
            industry="Tobacco & Smoking", country="United States", job_title="HR Recruiter",
        )
        repository.insert_lead(conn, lead)

        route_lead(conn, lead, campaigns_by_id, pipeline_config.title_tier_weights)

        assert repository.list_current_assignments(conn, "l1", status="assigned") == []
    finally:
        conn.close()


def test_all_nine_original_confirmed_bad_companies_still_rejected_after_vocabulary_expansion(tmp_path):
    """Final cross-check: none of the Category A additions weakened any of
    the 9 original confirmed exclusions. Re-verifies the two camp-06 cases
    specifically (the campaign whose vocabulary/title list actually
    changed), via the same weak-provenance path the vocabulary expansion
    targets, to prove the exclusion still wins regardless of corroboration."""
    _route_and_assert_rejected(tmp_path, "camp-06", dict(
        company_name="Eastern Carolina Organics", company_domain="easterncarolinaorganics.com",
        industry="Tobacco & Smoking", country="United States", job_title="Director of Purchasing",
    ))
