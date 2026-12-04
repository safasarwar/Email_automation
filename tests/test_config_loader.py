"""Real, executable tests for leadgen/campaigns/loader.py against both the
project's actual config/*.yaml files and synthetic fixtures. Unlike the
other tests/test_*.py files in this project, these are not skip stubs —
loader.py exists and these prove it actually parses config correctly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.loader import (
    ConfigLoadError,
    load_campaigns,
    load_cost_policy,
    load_data_policy,
    load_hunter_industry_mapping,
    load_location_coverage_config,
    load_pipeline_config,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def test_load_campaigns_from_real_file():
    config_version, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")

    assert config_version == 3
    assert len(campaigns) == 8
    assert [c.campaign_id for c in campaigns] == [f"camp-0{i}" for i in range(1, 9)]
    assert all(c.active for c in campaigns)
    assert all(c.config_version == 3 for c in campaigns)


def test_real_campaigns_yaml_has_expected_mailbox_shape():
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")

    mailbox_counts = sorted(len(c.mailboxes) for c in campaigns)
    # 5 domains x 4 mailboxes, 2 domains x 2 mailboxes, 1 domain x 1 mailbox
    assert mailbox_counts == [1, 2, 2, 4, 4, 4, 4, 4]
    assert sum(mailbox_counts) == 25


def test_real_campaigns_yaml_mailbox_allocation_matches_claude_md_section_2():
    """2026-09-21 correction: config/campaigns.yaml previously had FOUR
    domains' mailbox counts swapped relative to the client's own approved
    allocation (CLAUDE.md Section 2 / the task that reported this
    mismatch) - wholesalecustomboxes.com, eliquidboxes.com,
    customcandlepackaging.com, and customsoappackaging.com. Fixed by
    editing config/campaigns.yaml directly (never business logic) - this
    test pins the exact per-domain allocation so it can never silently
    drift again."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    counts_by_domain = {c.domain: len(c.mailboxes) for c in campaigns}

    assert counts_by_domain == {
        "customdisplayboxes.com": 4,
        "customboxesplace.com": 4,
        "wholesalecustomboxes.com": 1,
        "leocustompackagingboxes.com": 4,
        "eliquidboxes.com": 2,
        "customcigarettepackaging.com": 2,
        "customcandlepackaging.com": 4,
        "customsoappackaging.com": 4,
    }
    assert sum(counts_by_domain.values()) == 25


def test_real_campaigns_yaml_icp_rules_and_template_ids_parse():
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")

    for c in campaigns:
        assert isinstance(c.icp_rules.industry_in, list)
        assert isinstance(c.icp_rules.geography_in, list)
        assert c.template_ids.subject_template_id == ""


def test_real_campaigns_yaml_leadsfinder_keywords_only_on_the_four_specialists():
    """2026-09-11: the KEYWORD leads-finder source is wired for the 4
    specialist campaigns only; the broad campaigns (01-04) deliberately
    have no leadsfinder_keywords block (no single product keyword for a
    12-23-industry ICP)."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}

    for cid in ("camp-01", "camp-02", "camp-03", "camp-04"):
        assert by_id[cid].leadsfinder_keywords is None

    expected_industry = {
        "camp-05": "Vape & E-Cigarette", "camp-06": "Tobacco & Smoking",
        "camp-07": "Candles & Home Fragrance", "camp-08": "Soap & Bath",
    }
    for cid, industry in expected_industry.items():
        kw = by_id[cid].leadsfinder_keywords
        assert kw is not None
        assert kw.company_keyword_includes and kw.company_name_includes
        assert kw.stamp_industry == industry
        assert kw.stamp_industry in by_id[cid].icp_rules.industry_in  # never a mismatch


def test_real_campaigns_yaml_has_confirmed_geography_title_hierarchy_and_exclusions():
    """Confirmed business requirements applied to the real config: USA-only
    geography, the confirmed title hierarchy (2026-09-01: approved
    executives folded into First Priority/primary alongside procurement/
    supply chain/packaging; Operations/Product/Brand/General Manager are
    Second Priority/secondary; COO restored 2026-09-01 follow-up as the
    sole occupant of the lower-weighted executive tier - see
    tests/test_scoring_icp.py for the full regression coverage), and
    the irrelevant-role exclusion list — for all 8 campaigns."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")

    for c in campaigns:
        assert c.icp_rules.geography_in == ["United States"]
        assert "Buyer" in c.icp_rules.title_keywords_primary
        assert "Supply Chain Manager" in c.icp_rules.title_keywords_primary
        assert "Operations Manager" in c.icp_rules.title_keywords_secondary
        assert "Founder" in c.icp_rules.title_keywords_primary
        assert c.icp_rules.title_keywords_executive == ["COO"]
        # no numeric company-size cutoff has been confirmed
        assert c.icp_rules.company_size_min is None
        assert c.icp_rules.company_size_max is None
        assert any(
            exclusion.get("field") == "job_title" and "HR" in exclusion.get("contains_any", [])
            for exclusion in c.exclusions
        )


def test_real_campaigns_yaml_has_pdf_derived_domains_and_industries():
    """Confirmed: real domain/industry content from
    Docs/campaigns/custom_packaging_domain_details_only.pdf is applied,
    replacing the earlier domain1.example.com-style placeholders."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}

    assert by_id["camp-01"].domain == "customdisplayboxes.com"
    assert by_id["camp-02"].domain == "customboxesplace.com"
    assert by_id["camp-03"].domain == "wholesalecustomboxes.com"
    assert by_id["camp-04"].domain == "leocustompackagingboxes.com"
    assert by_id["camp-05"].domain == "eliquidboxes.com"
    assert by_id["camp-06"].domain == "customcigarettepackaging.com"
    assert by_id["camp-07"].domain == "customcandlepackaging.com"
    assert by_id["camp-08"].domain == "customsoappackaging.com"

    # broad domains cover the full canonical industry breadth
    assert "Food & Beverage" in by_id["camp-02"].icp_rules.industry_in
    assert "Cannabis / Pre-Roll" in by_id["camp-02"].icp_rules.industry_in
    # wholesale domain uniquely includes Bakery & Confectionery per the PDF
    assert "Bakery & Confectionery" in by_id["camp-03"].icp_rules.industry_in
    assert "Bakery & Confectionery" not in by_id["camp-02"].icp_rules.industry_in
    # specialist domains carry only their own product-scope industries
    assert by_id["camp-07"].icp_rules.industry_in == ["Candles & Home Fragrance"]
    assert by_id["camp-08"].icp_rules.industry_in == ["Soap & Bath"]
    assert set(by_id["camp-05"].icp_rules.industry_in) == {"Vape & E-Cigarette", "CBD & Wellness"}


def test_real_campaigns_yaml_confirms_intentional_multi_campaign_overlap():
    """The confirmed overlap example: a candle-industry lead is a
    candidate for both the candle specialist domain AND the broad
    domains — proven against the real config, not a synthetic fixture."""
    from leadgen.campaigns.eligibility import compute_candidate_campaigns
    from leadgen.storage.models import Lead

    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    lead = Lead(
        lead_id="l1", status="normalized", created_at="t", updated_at="t",
        industry="Candles & Home Fragrance", country="United States",
    )
    candidates = compute_candidate_campaigns(lead, campaigns)

    assert "camp-07" in candidates  # Custom Candle Packaging (specialist)
    assert "camp-02" in candidates  # Custom Boxes Place (broad)
    assert "camp-03" in candidates  # Wholesale Custom Boxes (broad)
    assert "camp-04" in candidates  # Leo Custom Packaging Boxes (broad)
    assert len(candidates) >= 4


def test_load_pipeline_config_from_real_file():
    config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")

    assert config.expected_campaign_count == 8
    assert config.expected_total_mailboxes == 25
    assert config.allow_shared_sheet_ids is False
    assert config.dry_run_default is True
    distribution = {
        (e.domains, e.mailboxes_per_domain) for e in config.expected_mailbox_distribution
    }
    assert distribution == {(5, 4), (2, 2), (1, 1)}
    assert config.verification_mode == "provider_chain"  # 2026-10-17: bounceverify_first removed - BounceVerify is now provider_chain's last resort
    assert config.allow_local_evidence_export is False  # real shipped default - strict mode


def test_verification_mode_parses_local_only_when_set(tmp_path):
    path = tmp_path / "pipeline.yaml"
    path.write_text(
        "pipeline_version: 1\n"
        "expected_campaign_count: 1\n"
        "expected_total_mailboxes: 1\n"
        "expected_mailbox_distribution:\n"
        "  - domains: 1\n"
        "    mailboxes_per_domain: 1\n"
        "verification_mode: local_only\n",
        encoding="utf-8",
    )
    config = load_pipeline_config(path)
    assert config.verification_mode == "local_only"


def test_verification_mode_defaults_to_provider_chain_when_omitted(tmp_path):
    path = tmp_path / "pipeline.yaml"
    path.write_text(
        "pipeline_version: 1\n"
        "expected_campaign_count: 1\n"
        "expected_total_mailboxes: 1\n"
        "expected_mailbox_distribution:\n"
        "  - domains: 1\n"
        "    mailboxes_per_domain: 1\n",
        encoding="utf-8",
    )
    config = load_pipeline_config(path)
    assert config.verification_mode == "provider_chain"


def test_allow_local_evidence_export_parses_true_when_set(tmp_path):
    path = tmp_path / "pipeline.yaml"
    path.write_text(
        "pipeline_version: 1\n"
        "expected_campaign_count: 1\n"
        "expected_total_mailboxes: 1\n"
        "expected_mailbox_distribution:\n"
        "  - domains: 1\n"
        "    mailboxes_per_domain: 1\n"
        "allow_local_evidence_export: true\n",
        encoding="utf-8",
    )
    config = load_pipeline_config(path)
    assert config.allow_local_evidence_export is True


def test_allow_local_evidence_export_defaults_to_false_when_omitted(tmp_path):
    path = tmp_path / "pipeline.yaml"
    path.write_text(
        "pipeline_version: 1\n"
        "expected_campaign_count: 1\n"
        "expected_total_mailboxes: 1\n"
        "expected_mailbox_distribution:\n"
        "  - domains: 1\n"
        "    mailboxes_per_domain: 1\n",
        encoding="utf-8",
    )
    config = load_pipeline_config(path)
    assert config.allow_local_evidence_export is False


def test_load_cost_policy_from_real_file():
    policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")

    assert "example_provider" in policy.providers
    provider = policy.providers["example_provider"]
    assert provider.enabled is False
    assert provider.approved is False
    assert provider.cost_tier == "unknown"
    assert provider.paid_usage_authorized is False
    assert provider.quota_pools == []  # not declared for this entry - defaults to no quota gate
    assert provider.quota_account is None


def test_load_cost_policy_parses_quota_pools_and_shared_quota_account():
    policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")

    domain_search = policy.providers["hunter_domain_search"]
    assert domain_search.quota_pools == ["searches", "verifications"]
    assert domain_search.quota_account == "hunter"

    email_finder = policy.providers["hunter_email_finder"]
    assert email_finder.quota_pools == ["searches", "verifications"]
    assert email_finder.quota_account == "hunter"

    discover = policy.providers["hunter_discover"]
    assert discover.quota_pools == []  # confirmed free/unlimited - no metered pool

    assert "hunter_account" in policy.providers


def test_real_cost_policy_approves_exactly_the_deliberately_activated_free_operations():
    """CLAUDE.md §12B: turning a provider on is a deliberate, narrow, human
    edit to this file — never a blanket switch. Confirms the real config
    approves exactly these FREE (cost_tier: free, genuinely callable)
    operations:
      - hunter_discover/hunter_domain_search/hunter_email_finder/
        hunter_account (2026-09-01 sourcing activation)
      - hunter_email_verifier/abstract_api_email_verification/
        verification_fallback_chain (2026-09-11 verification-fallback
        activation — both real-call-confirmed working against the primary
        accounts before being turned on)
      - emailawesome_email_verification (2026-09-10 — the client supplied
        EMAILAWESOME_API_KEY + a working curl and asked for it in the
        verification fallback chain "when hunter and abstract are
        exhausted"; async submit-then-poll contract + verdict vocabulary
        real-call-confirmed before being turned on — see
        leadgen/verification/emailawesome_verify.py)
      - minelead_email_finder/email_finder_fallback_chain (2026-09-18
        email-finding-fallback activation — real-call-confirmed working
        before being turned on)
      - company_discovery_fallback_chain (2026-09-19 - a real controlled
        pipeline test that day discovered this top-level gate had been
        left disabled even after Hunter itself and every individual
        fallback source were activated, silently blocking ALL company
        discovery through leadgen/sourcing/hunter_location_source.py's
        fallback-aware path with no loud error - fixed as part of that
        same test)
      - overture_places_company_discovery/la_open_data_company_discovery
        (2026-09-20 "automated campaign operation" task - client's explicit
        direction to activate both as part of the configured Hunter ->
        Apify -> Overture -> LA Open Data source priority; both already
        real-call-confirmed working, previously deferred pending exactly
        this decision)
      - osm_overpass_company_discovery (2026-09-07 - explicit human
        authorization: "I am explicitly authorizing you to activate the
        existing OSM candle source path... Enable OSM only for legitimate
        candle/home-fragrance company discovery." This flips the PROVIDER-
        level gate on cost_tier: free like every other entry here, but
        real usage stays scoped to ONLY "Candles & Home Fragrance" at the
        wiring layer (scripts/run_location_sourcing_cycle.py's
        _build_location_source_adapter_factory filters config/
        osm_industry_mapping.yaml before it reaches the planning layer) -
        this file's provider-level gate alone does not reactivate it for
        Vape & E-Cigarette/Pet Products/Toys & Games/Stationery/Cannabis,
        which stay exactly as unsuitable as the 2026-09-13 real test found)
      - homepage_evidence_offline_evaluation (2026-10-27 - client-requested
        OFFLINE evaluation of existing records only)
      - homepage_evidence_live_qualification (2026-10-30 - explicit client
        direction to qualify keyword-sourced leads on their own website's
        product evidence, not on a name match)
    each still cost_tier free with paid_usage_authorized false (no paid
    usage introduced), and that nothing else FREE (the scraper, MailVeri
    (confirmed non-functional), the example placeholder, any future
    Apollo-shaped entry) was swept in by any of these changes.

    The apify_* entries (apify_company_discovery / apify_contact_discovery /
    apify_domain_resolution / apify_keyword_leads_finder) are DELIBERATELY
    excluded from this set - enabled/approved as the client's chosen
    active fallback (config/apify_actors.yaml), but cost_tier:
    "free_budget" (2026-09-20; apify_keyword_leads_finder added 2026-09-11),
    not plain "free" - a distinct tier for
    automatic consumption of a tracked, finite, real free allowance,
    never paid/overage usage - tested separately below."""
    policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")

    approved_free_ops = {
        "hunter_discover", "hunter_domain_search", "hunter_email_finder", "hunter_account",
        "hunter_email_verifier", "abstract_api_email_verification", "emailawesome_email_verification",
        "verification_fallback_chain",
        "minelead_email_finder", "email_finder_fallback_chain", "company_discovery_fallback_chain",
        "overture_places_company_discovery", "la_open_data_company_discovery",
        "osm_overpass_company_discovery",
        "homepage_evidence_offline_evaluation",
        # 2026-10-30 explicit client direction: qualify keyword-sourced leads
        # on evidence from the company's own website (free; no paid usage)
        "homepage_evidence_live_qualification",
        # 2026-11-07 client decision (option 3): one business inbox per vetted
        # company's own public pages, camp-05..08 (free; no paid usage)
        "website_inbox_scraper",
    }
    for name in approved_free_ops:
        provider = policy.providers[name]
        assert provider.enabled is True
        assert provider.approved is True
        assert provider.cost_tier == "free"
        assert provider.paid_usage_authorized is False  # never introduced by any of these changes

    currently_enabled_free = {
        name for name, p in policy.providers.items()
        if (p.enabled or p.approved) and p.cost_tier == "free"
    }
    assert currently_enabled_free == approved_free_ops  # nothing unrelated FREE turned on


def test_real_cost_policy_apify_is_free_budget_authorized_but_never_paid():
    """2026-09-20 ("Apify free usage must work automatically in
    production"): pipelinelabs/leads-finder-with-emails-apollo-lusha-
    zoominfo is the client's chosen active Apify fallback - enabled/
    approved AND cost_tier: "free_budget", so leadgen/common/cost_policy.py
    's evaluate_provider() now DOES permit it automatically (checklist
    items 1-3), with NO runtime config edit - the remaining, separate
    question of whether a SPECIFIC call's bounded cost still fits in the
    tracked free allowance is answered one layer up by
    leadgen/common/quota_policy.py (tested in
    tests/test_company_discovery_fallback.py). paid_usage_authorized stays
    permanently false either way - paid/overage usage remains
    structurally prohibited regardless of this automatic permission."""
    from leadgen.common.cost_policy import evaluate_provider

    policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")

    for name in ["apify_company_discovery", "apify_contact_discovery",
                 "apify_domain_resolution", "apify_keyword_leads_finder"]:
        provider = policy.providers[name]
        assert provider.enabled is True
        assert provider.approved is True
        assert provider.cost_tier == "free_budget"
        assert provider.paid_usage_authorized is False

        decision = evaluate_provider(name, policy)
        assert decision.allowed is True  # automatic - no paid_usage_authorized flip needed
        assert decision.reason == "ok_free_budget"


def test_real_cost_policy_approval_does_not_bypass_the_quota_gate(tmp_path):
    """Being enabled/approved in config/cost_policy.yaml (checklist items
    1-3) is independent of leadgen/common/quota_policy.py's separate
    pre-call quota check - a fresh database with no persisted quota
    observation must still block a credit-consuming Hunter call with
    quota_unknown, even though the provider is now approved."""
    from leadgen.common.cost_policy import evaluate_provider
    from leadgen.common.quota_policy import evaluate_provider_quota
    from leadgen.storage.db import connect, init_db

    policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")
    assert evaluate_provider("hunter_domain_search", policy).allowed is True

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        decision = evaluate_provider_quota(conn, "hunter_domain_search", policy)
        assert decision.allowed is False
        assert decision.reason == "quota_unknown"
    finally:
        conn.close()


def test_load_data_policy_from_real_file():
    policy = load_data_policy(CONFIG_DIR / "data_policy.yaml")

    assert "email" in policy.fields
    assert "email_verification" in policy.fields["email"]
    assert "company_website" not in policy.fields
    assert "company_website" in policy.optional_fields
    assert "city" in policy.optional_fields


def test_load_campaigns_missing_file_raises():
    with pytest.raises(ConfigLoadError):
        load_campaigns(CONFIG_DIR / "does_not_exist.yaml")


def test_load_campaigns_missing_config_version_raises(tmp_path):
    bad_file = tmp_path / "campaigns.yaml"
    bad_file.write_text("campaigns: []\n", encoding="utf-8")

    with pytest.raises(ConfigLoadError, match="config_version"):
        load_campaigns(bad_file)


def test_load_campaigns_missing_campaign_id_raises(tmp_path):
    bad_file = tmp_path / "campaigns.yaml"
    bad_file.write_text(
        "config_version: 1\ncampaigns:\n  - domain: example.com\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigLoadError, match="campaign_id"):
        load_campaigns(bad_file)


def test_load_campaigns_empty_file_raises(tmp_path):
    empty_file = tmp_path / "campaigns.yaml"
    empty_file.write_text("", encoding="utf-8")

    with pytest.raises(ConfigLoadError, match="empty"):
        load_campaigns(empty_file)


def test_load_campaigns_invalid_yaml_raises(tmp_path):
    bad_file = tmp_path / "campaigns.yaml"
    bad_file.write_text("campaigns: [this is: not: valid", encoding="utf-8")

    with pytest.raises(ConfigLoadError):
        load_campaigns(bad_file)


# --- location_coverage.yaml (2026-09-02 geographic sourcing coverage) ------


def test_load_location_coverage_config_from_real_file():
    """The real shipped config/location_coverage.yaml (2026-09-02 initial
    rollout: United States -> California -> Los Angeles, confirmed as an
    operational starting choice, not a permanent business rule). The
    tracking sheet ID is now the client's real, confirmed spreadsheet ID
    (2026-09-08, read-only validated — see tests/
    test_tracking_sheet_real_config.py and the conversation's task report)
    — leadgen/sourcing/location_coverage.py never reads it either way, and
    campaign startup validation is entirely independent of this file (see
    tests/test_location_coverage.py's "does not block" proofs, which now
    use a synthetic unset config to keep exercising that generic case).

    2026-09-08 'USA-wide campaign-demand-driven sourcing' task: real
    expansion beyond Los Angeles-only — CA gained San Diego/San Francisco,
    and NY/IL were added as real additional states — per the confirmed
    business requirement (USA targeting, not LA-only). Los Angeles stays
    first (starting_state/first city unchanged) so its existing progress/
    history is preserved exactly.

    2026-09-08 'continuous campaign-coverage/replenishment' task (same
    day, follow-up): 26 more real cities across 20 more real states were
    added — "the current five-location configuration must NOT become the
    permanent ceiling" — bringing the real configured pool to 29
    cities/23 states. Still not a claim of exhaustive 50-state coverage;
    just asserts the real, current shipped config, state order and city
    order preserved exactly as configured."""
    config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")

    assert config.country == "United States"
    assert config.starting_state == "CA"
    assert [s.state for s in config.states] == [
        "CA", "NY", "IL", "TX", "AZ", "PA", "WA", "CO", "MA", "FL", "GA", "MI",
        "MN", "OR", "NV", "TN", "NC", "OH", "IN", "MD", "MO", "WI", "LA", "UT",
    ]
    assert config.states[0].cities == ["Los Angeles", "San Diego", "San Francisco"]
    assert config.states[1].cities == ["New York City"]
    assert config.states[2].cities == ["Chicago"]
    assert config.states[3].cities == ["Houston", "Dallas", "Austin", "San Antonio"]
    assert config.states[9].cities == ["Miami", "Orlando", "Tampa"]
    assert sum(len(s.cities) for s in config.states) == 31
    assert config.tracking_google_sheet_id == "1ECNpi5T3P__eXkFA3zs1Bg6uFzSprCekuEkYEunQyIg"
    assert config.tracking_sheet_tab == "Coverage"


def test_load_location_coverage_config_parses_states_and_cities(tmp_path):
    real_shaped = tmp_path / "location_coverage.yaml"
    real_shaped.write_text(
        """
        country: "United States"
        starting_state: "TX"
        states:
          - state: "TX"
            cities: ["Austin", "Dallas"]
          - state: "CA"
            cities: ["Fresno"]
        tracking_google_sheet_id: "SHEET123"
        tracking_sheet_tab: "US Coverage"
        """,
        encoding="utf-8",
    )

    config = load_location_coverage_config(real_shaped)

    assert config.starting_state == "TX"
    assert [s.state for s in config.states] == ["TX", "CA"]
    assert config.states[0].cities == ["Austin", "Dallas"]
    assert config.states[1].cities == ["Fresno"]
    assert config.tracking_google_sheet_id == "SHEET123"
    assert config.tracking_sheet_tab == "US Coverage"


def test_load_location_coverage_config_missing_starting_state_parses_as_none(tmp_path):
    minimal = tmp_path / "location_coverage.yaml"
    minimal.write_text('country: "United States"\nstates: []\n', encoding="utf-8")

    config = load_location_coverage_config(minimal)

    assert config.starting_state is None


def test_load_location_coverage_config_missing_file_raises(tmp_path):
    with pytest.raises(ConfigLoadError):
        load_location_coverage_config(tmp_path / "does_not_exist.yaml")


def test_load_hunter_industry_mapping_from_real_file():
    """The real shipped file carries the 13 canonical industries that have a
    confirmed Hunter taxonomy value (2026-09-03). Every value is validated
    against Hunter's real vendored taxonomy in
    tests/test_hunter_industry_mapping.py."""
    mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml").mapping
    assert len(mapping) == 13
    assert mapping["Soap & Bath"] == ["Soap and Cleaning Product Manufacturing"]
    assert mapping["Tobacco & Smoking"] == ["Tobacco", "Tobacco Manufacturing"]
    # Industries Hunter's taxonomy cannot express are absent, not guessed.
    for unmapped in ("Candles & Home Fragrance", "Vape & E-Cigarette", "Pet Products"):
        assert unmapped not in mapping


def test_load_hunter_industry_mapping_normalizes_a_single_string_value_to_a_list(tmp_path):
    fixture = tmp_path / "hunter_industry_mapping.yaml"
    fixture.write_text(
        'mapping:\n'
        '  "Soap & Bath": "Soap and Cleaning Product Manufacturing"\n'
        '  "Candles & Home Fragrance":\n'
        '    - "Candle Manufacturing"\n'
        '    - "Home Fragrance Manufacturing"\n',
        encoding="utf-8",
    )

    mapping = load_hunter_industry_mapping(fixture)

    assert mapping.mapping == {
        "Soap & Bath": ["Soap and Cleaning Product Manufacturing"],
        "Candles & Home Fragrance": ["Candle Manufacturing", "Home Fragrance Manufacturing"],
    }


def test_load_hunter_industry_mapping_missing_file_raises(tmp_path):
    with pytest.raises(ConfigLoadError):
        load_hunter_industry_mapping(tmp_path / "does_not_exist.yaml")
