"""ONE-TIME MANUAL TEST - 2026-09-09. Two real, isolated steps, both
capped/small-cost, neither touching Task Scheduler or the scheduled 07:00/
08:00 cycles:

STEP 1: widen the business-license name="candle" search (malonestar~city-
business-license-leads, see scripts/run_apify_business_license_actor_test_
20260909.py) to LA/SF/NYC/Seattle in addition to the 10 already-found real
Chicago businesses.

STEP 2: for every DISTINCT real company name found across all 5 cities,
call the EXISTING, already-approved ApifyContactDiscoveryProvider
(leadgen/sourcing/apify_contact_discovery.py, config/cost_policy.yaml:
apify_contact_discovery, enabled/approved, cost_tier free_budget) via the
EXISTING leadgen.sourcing.contact_discovery.discover_contact() function,
company_domain intentionally empty (this provider searches by company
NAME only - see its own module docstring; a domain-first gate is a
property of HunterSourceAdapter specifically, not of this provider).

Any real candidate found is run through the COMPLETE, UNMODIFIED
downstream pipeline (leadgen.pipeline.run_pipeline()) via a tiny custom
SourceAdapter that just yields these pre-discovered RawLeads - dedup,
candidate-campaign eligibility, email selection, the FULL email
verification hard gate (CLAUDE.md 12A), suppression, ICP scoring/routing
(title-tier gate, minimum_score - CLAUDE.md 14), and export idempotency
all apply completely unchanged. Nothing here lowers or bypasses any
qualification standard - it only supplies a different, real company-name
list to the front of the SAME real chain.

A real, honest wrinkle: ApifyContactDiscoveryProvider echoes back
whatever `company_domain` it was called with (it does not extract one
from its own results) - since we call it with domain="" (no domain
known), a found candidate's company_domain would be empty. Where a real
email was found, this script derives company_domain from the email's own
domain (real evidence, not a guess) - UNLESS that domain is a common
free/personal email provider (gmail.com etc.), in which case it is left
unresolved and that company is skipped rather than misattributing a
personal inbox as the company's own domain.

Run: python scripts/run_candle_license_to_contact_test_20260909.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import scripts.run_location_sourcing_cycle as sourcing_wiring  # noqa: E402

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config  # noqa: E402
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.provider_status import ProviderStatus  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import finalize_interrupted_runs  # noqa: E402
from leadgen.pipeline import run_pipeline  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport as ApifyHttpTransport, refresh_apify_budget_pool  # noqa: E402
from leadgen.sourcing.apify_contact_discovery import ApifyContactDiscoveryProvider  # noqa: E402
from leadgen.sourcing.apify_company_discovery import RealApifyRunner  # noqa: E402
from leadgen.sourcing.base import RawLead, SourcingResult  # noqa: E402
from leadgen.sourcing.contact_discovery import discover_contact, title_tiers_from_campaigns  # noqa: E402
from leadgen.sourcing.email_discovery import find_email_for_contact  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

LICENSE_ACTOR_ID = "malonestar~city-business-license-leads"
LICENSE_MAX_TOTAL_CHARGE_USD = 0.10  # per city - real hard cap
CITIES = ["chicago", "los_angeles", "san_francisco", "new_york_city", "seattle"]

CONTACT_MAX_ITEMS = 3
CONTACT_MAX_TOTAL_CHARGE_USD = 0.20  # per company lookup - real hard cap, small/isolated per the user's request

_FREE_EMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com", "icloud.com",
    "live.com", "msn.com", "protonmail.com", "yandex.com", "gmx.com",
}


def _fetch_license_names(client: ApifyClient) -> dict[str, list[str]]:
    """STEP 1 - returns {city: [distinct business_name, ...]}. Real,
    capped, name='candle' only (never NAICS - see config/
    la_naics_industry_mapping.yaml's own documented reason candles have
    no dedicated NAICS code)."""
    by_city: dict[str, list[str]] = {}
    for city in CITIES:
        actor_input = {
            "cities": [city], "name": "candle", "since": "2015-01-01",
            "onlyNewLicenses": False, "onlyActiveLicenses": True, "maxResults": 20,
        }
        response = client.run_actor_sync_get_dataset_items(
            LICENSE_ACTOR_ID, actor_input, max_items=20, max_total_charge_usd=LICENSE_MAX_TOTAL_CHARGE_USD,
        )
        names: list[str] = []
        if response.status_code == 201 and isinstance(response.json_body, list):
            for item in response.json_body:
                name = item.get("business_name")
                if name and name not in names:
                    names.append(name)
        by_city[city] = names
        print(f"  {city}: {len(names)} distinct real business(es) matching name contains 'candle'")
        for n in names:
            print(f"    - {n}")
    return by_city


class _PrecomputedLeadsAdapter:
    """Yields already-discovered, already-processed-through-real-contact-
    discovery RawLeads - the rest of run_pipeline() (dedup, eligibility,
    enrichment, verification, routing, export) is completely unmodified."""

    def __init__(self, raw_leads: list[RawLead]):
        self.raw_leads = raw_leads

    def fetch(self) -> SourcingResult:
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.raw_leads)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== candle license-name -> Apify contact-discovery test: {now_iso()} ===")

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")

    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"])
        print("Startup validation: valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s):")
        for error in exc.errors:
            print(f"  - {error}")
        return 2

    apify_token = leadgen_config.apify_api_token()
    if not apify_token:
        print("FATAL: APIFY_API_TOKEN not configured.")
        return 2

    apify_client = ApifyClient(apify_token, ApifyHttpTransport())

    print("\n=== STEP 1: widening business-license name search to all 5 cities ===")
    by_city = _fetch_license_names(apify_client)
    all_names: list[str] = []
    for city, names in by_city.items():
        for n in names:
            if n not in all_names:
                all_names.append(n)
    print(f"\nTotal distinct real candle-name businesses across all 5 cities: {len(all_names)}")

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: the location-sourcing lock is currently held ({exc}) - refusing to start, not bypassing it.")
        return 0

    try:
        return _main_locked(campaigns, pipeline_config, cost_policy, data_policy, apify_client, all_names)
    finally:
        lock.release()


def _main_locked(campaigns, pipeline_config, cost_policy, data_policy, apify_client, all_names) -> int:
    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)

    interrupted = finalize_interrupted_runs(conn)
    if interrupted:
        print(f"Finalized {len(interrupted)} previously-interrupted run(s): {interrupted}")

    refresh_apify_budget_pool(conn, apify_client)
    quota = repository.get_quota_pool(conn, "apify", "monthly_usage_usd_x100")
    if quota is not None:
        print(f"\nApify monthly budget: used ${quota.used/100:.2f} of ${quota.limit_value/100:.2f} before this step")

    apify_runner = RealApifyRunner(apify_client)
    # Full ACTIVE campaign union (matches real production wiring exactly -
    # scripts/run_location_sourcing_cycle.py's _build_location_source_
    # adapter_factory()) - contact discovery runs before candidate
    # campaigns are known, so it is never scoped to just one campaign's
    # own title list.
    tiers = title_tiers_from_campaigns(campaigns)

    apify_contact_provider = ApifyContactDiscoveryProvider(
        apify_runner,
        actor_id="pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo",
        actor_input_template={
            "personTitleIncludes": list(tiers.primary) + list(tiers.secondary) + list(tiers.executive),
            "personLocationCountryIncludes": ["United States"],
        },
        field_map={"first_name": "firstName", "last_name": "lastName", "job_title": "title", "email": "email"},
        company_name_filter_key="companyNameIncludes",
        max_items=CONTACT_MAX_ITEMS, max_total_charge_usd=CONTACT_MAX_TOTAL_CHARGE_USD,
    )

    print(f"\n=== STEP 2: real Apify contact discovery for {len(all_names)} distinct company name(s) ===")
    raw_leads: list[RawLead] = []
    for name in all_names:
        candidate = discover_contact(
            conn, name, "",  # no known domain - this provider searches by name only
            [(ApifyContactDiscoveryProvider.NAME, apify_contact_provider)],
            tiers, cost_policy, run_id=None,
        )
        if candidate is None:
            print(f"  {name!r}: no real contact found")
            continue

        candidate = find_email_for_contact(
            conn, candidate, "no_real_enrichment_email_finder_configured",
            _NoopEmailFinder(), cost_policy, run_id=None,
        )
        if not candidate.email:
            print(f"  {name!r}: contact found ({candidate.first_name} {candidate.last_name}, {candidate.job_title!r}) but no email")
            continue

        email_domain = candidate.email.split("@")[-1].lower() if "@" in candidate.email else None
        if not email_domain or email_domain in _FREE_EMAIL_DOMAINS:
            print(f"  {name!r}: real contact+email found but no attributable company domain "
                  f"(email domain={email_domain!r}) - skipped, not fabricated")
            continue

        from dataclasses import replace
        candidate = replace(candidate, company_domain=email_domain)
        print(f"  {name!r}: REAL candidate - {candidate.first_name} {candidate.last_name}, "
              f"{candidate.job_title!r}, {candidate.email}, domain={email_domain}")

        from leadgen.sourcing.contact_discovery import contact_candidate_to_raw_lead
        raw_lead = contact_candidate_to_raw_lead(candidate, source_record_id=email_domain)
        raw_lead = replace(raw_lead, country="United States", industry="Candles & Home Fragrance")
        raw_leads.append(raw_lead)

    print(f"\nReal candidates with an attributable email+domain, entering the full pipeline: {len(raw_leads)}")

    exported_before = repository.count_current_exported_assignments_for_campaign(conn, "camp-07", since_iso=None)

    if raw_leads:
        credentials_path = leadgen_config.google_sheets_credentials_file()
        sheet_writer = GoogleSheetsWriter(credentials_path)
        verification_provider_name, verification_provider, verification_status_mapping = (
            sourcing_wiring._build_verification_provider(conn, cost_policy)
        )
        run = run_pipeline(
            conn,
            source_adapters=[_PrecomputedLeadsAdapter(raw_leads)],
            campaigns=campaigns,  # full real active campaign list - multi-campaign eligibility (CLAUDE.md §3)
            pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
            enrichment_provider_name="no_real_enrichment_provider_configured",
            enrichment_provider=sourcing_wiring._NotConfiguredEnrichmentProvider(),
            verification_provider_name=verification_provider_name,
            verification_provider=verification_provider,
            verification_status_mapping=verification_status_mapping,
            content_store=sourcing_wiring._EmptyContentStore(),
            sheet_writer=sheet_writer,
            dry_run=False,
        )
        print(f"\n=== Pipeline run summary (run_id={run.run_id}) ===")
        print(json.dumps(run.counts, indent=2))

    exported_after = repository.count_current_exported_assignments_for_campaign(conn, "camp-07", since_iso=None)
    print(f"\ncamp-07 total real exported leads BEFORE: {exported_before}  AFTER: {exported_after}")
    print(f"Net new real camp-07 exports from this test: {exported_after - exported_before}")

    quota_after = repository.get_quota_pool(conn, "apify", "monthly_usage_usd_x100")
    if quota_after is not None:
        print(f"Apify monthly budget AFTER: used ${quota_after.used/100:.2f} of ${quota_after.limit_value/100:.2f}")

    conn.close()
    return 0


class _NoopEmailFinder:
    """find_email_for_contact() only calls this when the candidate has no
    email yet - ApifyContactDiscoveryProvider always supplies one when it
    returns a candidate at all, so this is structurally never invoked, but
    is defined (never silently skipped) per CLAUDE.md §7."""

    def find_email(self, first_name, last_name, company_domain):
        raise AssertionError("unexpected: ApifyContactDiscoveryProvider candidate had no email")


if __name__ == "__main__":
    raise SystemExit(main())
