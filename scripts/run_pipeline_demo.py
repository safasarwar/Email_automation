"""Runnable end-to-end demonstration of the confirmed workflow:

    source -> normalize -> pre-dedup -> eligibility -> minimum enrichment
    -> post-dedup -> email selection -> verification -> multi-campaign
    assignment -> campaign preparation -> final validation -> Google Sheet
    export

against the REAL config/campaigns.yaml (8 real domains, confirmed USA
geography / title hierarchy / no-industry-exclusion ICP rules) with a
handful of synthetic example leads chosen to exercise: a multi-campaign
match (confirmed intentional overlap), a single match, a title-based
exclusion, a suppressed lead, and a lead ruled out by geography before any
provider is ever called.

Every provider here is a local mock — no real Apollo/enrichment/
verification/Google Sheets API call is made anywhere in this script, and
no paid provider is enabled (see the in-memory CostPolicyConfig below,
which never touches config/cost_policy.yaml). This is intentional: real
providers have not been selected/configured, and the client has not
authorized any paid usage.

Because config/campaigns.yaml's real google_sheet_id fields are correctly
empty (no real Sheet has been provided yet), this script overlays clearly
-fake DEMO_SHEET_* ids on in-memory copies of the loaded campaigns purely
so the mocked writer has somewhere to "write" — nothing is written back to
config/campaigns.yaml, and leadgen/campaigns/validate.py's real startup
gate is still exercised first, against the real (currently incomplete)
config, before the demo copies are substituted.

Run: python scripts/run_pipeline_demo.py
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config
from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.campaigns.validate import ConfigValidationError, validate_campaign_config
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.observability.run_log import format_summary
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.base import RawLead, SourcingResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult


# --- mock providers (local only, zero cost, zero real API calls) -----------


class DemoSourceAdapter:
    """Stands in for a real data-provider/scraping adapter. Fixed synthetic
    leads chosen to exercise the confirmed behaviors."""

    def fetch(self) -> SourcingResult:
        leads = [
            # 1. Candle company buyer, US -> confirmed multi-campaign
            #    overlap: candle specialist + every broad domain.
            RawLead(
                source="demo_source", source_record_id="rec-1",
                first_name="Ada", last_name="Lovelace", email="ada@examplecandleco.com",
                company_name="Example Candle Co", industry="Candles & Home Fragrance",
                country="US", job_title="Buyer",
            ),
            # 2. Soap company founder, US -> executive title tier,
            #    soap specialist + broad domains.
            RawLead(
                source="demo_source", source_record_id="rec-2",
                first_name="Sam", last_name="Rivera", email="sam@examplesoapco.com",
                company_name="Example Soap Co", industry="Soap & Bath",
                country="US", job_title="Founder",
            ),
            # 3. Vape company, US, but an HR title -> confirmed irrelevant-
            #    role exclusion should disqualify every matching campaign.
            RawLead(
                source="demo_source", source_record_id="rec-3",
                first_name="Jordan", last_name="Lee", email="jordan@examplevapeco.com",
                company_name="Example Vape Co", industry="Vape & E-Cigarette",
                country="US", job_title="HR Manager",
            ),
            # 4. CBD company outside the US -> ruled out at Phase 1 by every
            #    campaign's geography_in; must never reach enrichment or
            #    verification (proves the zero-cost short-circuit).
            RawLead(
                source="demo_source", source_record_id="rec-4",
                first_name="Taylor", last_name="Kim", email="taylor@examplecbdco.co.uk",
                company_name="Example CBD Co", industry="CBD & Wellness",
                country="United Kingdom", job_title="Procurement Manager",
            ),
            # 5. Suppressed lead (added to the suppression list below) ->
            #    must never reach routing or export.
            RawLead(
                source="demo_source", source_record_id="rec-5",
                first_name="Morgan", last_name="Diaz", email="morgan@blockedcompany.com",
                company_name="Blocked Company", industry="Retail & FMCG",
                country="US", job_title="Purchasing Manager",
            ),
        ]
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=leads)


class MockEnrichmentProvider:
    """Local, deterministic, zero-cost stand-in for a real enrichment API —
    just derives a domain from the company name already on the lead. Never
    makes a network call."""

    def fetch(self, lead, fields):
        result_fields = {}
        if "company_domain" in fields and lead.company_name:
            slug = lead.company_name.lower().replace(" ", "")
            result_fields["company_domain"] = f"{slug}.example.com"
        return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields=result_fields)


class MockVerificationProvider:
    """Local, deterministic, zero-cost stand-in for a real verification
    API — treats any syntactically-plausible email as deliverable. Never
    makes a network call. NOT a substitute for real verification; a real
    provider must be selected/configured before any real export."""

    def verify(self, email: str) -> VerificationCallResult:
        if email and "@" in email:
            return VerificationCallResult(provider_status="available", raw_status="MOCK_DELIVERABLE")
        return VerificationCallResult(provider_status="available", raw_status="MOCK_UNDELIVERABLE")


class EmptyContentStore:
    """No real campaign templates exist yet (confirmed: no special
    personalization requirement) — every lookup returns nothing, so
    campaign_prep completes with empty personalization rather than
    fabricated copy."""

    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass  # older Python / non-reconfigurable stream; em dashes may not render

    config_dir = REPO_ROOT / "config"
    _, real_campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")

    # Exercise the real startup gate against the REAL config first (CLAUDE.md
    # §20) — this is expected to report the missing google_sheet_id values;
    # that is correct behavior, not a bug, and is printed for visibility
    # before the demo substitutes fake sheet ids to let the rest of the
    # workflow run.
    real_result = validate_campaign_config(real_campaigns, pipeline_config)
    print("=== Startup validation against the REAL config/campaigns.yaml ===")
    if real_result.is_valid:
        print("valid — real Google Sheet IDs are configured")
    else:
        print(f"{len(real_result.errors)} error(s) found (expected: no real Sheet IDs yet):")
        for error in real_result.errors:
            print(f"  - {error}")
    print()

    # DEMO ONLY: overlay fake sheet ids so the mocked writer has somewhere
    # to "write" to. Never persisted to config/campaigns.yaml.
    demo_campaigns = [
        replace(c, google_sheet_id=f"DEMO_SHEET_{c.campaign_id}") for c in real_campaigns
    ]
    try:
        validate_campaign_config(demo_campaigns, pipeline_config)
    except ConfigValidationError as exc:  # pragma: no cover - safety net
        print("Demo config still invalid after substituting sheet ids:", exc)
        return

    # In-memory only cost policy for the two mock providers used below.
    # Never written to config/cost_policy.yaml — that file continues to
    # authorize zero real providers. cost_tier: free is accurate here
    # because these mocks make no real network call and cost nothing.
    demo_cost_policy = CostPolicyConfig(
        providers={
            "mock_enrichment": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
            "mock_verification": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        }
    )

    db_path = REPO_ROOT / "data" / "demo_run.db"
    conn = connect(db_path)
    init_db(conn)

    suppression_email = "morgan@blockedcompany.com"
    from leadgen.suppression import suppression_list
    suppression_list.add_email(conn, suppression_email, reason="demo: existing customer")

    sheet_writer = InMemorySheetWriter()

    run = run_pipeline(
        conn,
        source_adapters=[DemoSourceAdapter()],
        campaigns=demo_campaigns,
        pipeline_config=pipeline_config,
        cost_policy=demo_cost_policy,
        data_policy=data_policy,
        enrichment_provider_name="mock_enrichment",
        enrichment_provider=MockEnrichmentProvider(),
        verification_provider_name="mock_verification",
        verification_provider=MockVerificationProvider(),
        verification_status_mapping={"MOCK_DELIVERABLE": "verified", "MOCK_UNDELIVERABLE": "invalid"},
        content_store=EmptyContentStore(),
        sheet_writer=sheet_writer,
        dry_run=False,  # writes only ever land in the in-memory mock writer
    )

    print("=== Run summary ===")
    print(format_summary(run))
    print()

    print("=== Per-lead outcome ===")
    for lead in repository.list_leads(conn):
        if lead.status == "duplicate":
            continue
        print(f"- {lead.first_name} {lead.last_name} <{lead.email}> [{lead.status}]")
        if lead.suppressed:
            print(f"    suppressed: {lead.suppression_reason}")
        for assignment in repository.list_current_assignments(conn, lead.lead_id):
            campaign = next((c for c in demo_campaigns if c.campaign_id == assignment.campaign_id), None)
            name = campaign.campaign_name if campaign else assignment.campaign_id
            print(f"    {name}: {assignment.assignment_status}")

    print()
    print("=== Mocked Google Sheets (in-memory only — nothing real was written) ===")
    for (sheet_id, tab), rows in sheet_writer.rows.items():
        print(f"- {sheet_id} / {tab}: {len(rows)} row(s)")
        for row in rows:
            print(f"    {row['first_name']} {row['last_name']} <{row['email']}> -> {row['campaign_name']}")

    conn.close()


if __name__ == "__main__":
    main()
