"""ONE-TIME CONTROLLED REAL-HUNTER SMOKE TEST — authorized 2026-09-04.

Validates the real end-to-end path with REAL Hunter Discover/Domain
Search/Email Finder calls, for a small, deliberately capped scope:

    United States -> California -> Los Angeles (config/location_coverage.yaml)
    4 of 13 currently-mapped canonical industries (config/hunter_industry_mapping.yaml):
        Cosmetics & Beauty, Food & Beverage, Tobacco & Smoking, Soap & Bath

This is NOT a reusable entrypoint. It is not scheduled, not referenced by
scripts/run_location_sourcing_cycle.py, and must not be re-run for a larger
batch without a fresh, separate authorization. It intentionally does not
mark Los Angeles "completed" in location_coverage (see NOTE below) — the
production entrypoint (scripts/run_location_sourcing_cycle.py) remains the
only place that does, and it remains NOT YET ACTIVATED.

SAFETY DESIGN
--------------
- Reuses the REAL, unmodified production building blocks: campaigns.yaml,
  location_coverage.yaml, hunter_industry_mapping.yaml,
  leadgen.sourcing.hunter_location_source.build_hunter_industry_scoped_adapter
  (the exact per-industry adapter builder the production path uses),
  leadgen.pipeline.run_pipeline (completely unmodified), the real
  GoogleSheetsWriter. No pipeline module is edited for this test.
- A SCRIPT-LOCAL _CappedDiscoveryProvider wraps each real
  HunterDiscoverProvider to cap how many of ITS OWN Discover results feed
  the rest of the pipeline (Domain Search/Email Finder, which consume
  limited quota; Discover itself does not — config/cost_policy.yaml
  quota_pools: []). This caps the blast radius without touching any
  reusable module or campaign/routing logic.
- enrichment_provider/verification_provider are "must never be called"
  guards: every prior real Hunter integration test proved Hunter's
  Discover+Domain Search chain supplies company_domain/industry/country/
  job_title/name/email/verification inline, with zero enrichment calls
  needed. Using a raising guard here means any unexpected gap is a loud
  failure, never a silent blocked_by_cost_policy that continues on
  incomplete data.
- NOTE on coverage completion: leadgen.pipeline.run_location_sourcing_cycle
  is NOT used here, deliberately. It always marks the location "completed"
  once ANY pipeline run finishes — correct for a full production cycle, but
  wrong for this deliberately-narrow 4-of-13-industry test: marking Los
  Angeles "completed" now would prevent the other 9 currently-mapped (and
  11 unmapped) industries from ever being sourced later, since there is
  only one configured city and no next state to advance to. This script
  instead calls select_next_sourcing_location() (to get the real location
  row and correctly transition it to in_progress) and
  record_location_coverage_stats() (to persist real statistics,
  accumulating as usual) directly — reusing the same, unmodified
  functions run_location_sourcing_cycle() itself calls — but skips
  mark_location_completed().

Run: python scripts/run_real_hunter_smoke_test_20260904.py
"""

from __future__ import annotations

import dataclasses
import os
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import (
    load_campaigns,
    load_cost_policy,
    load_data_policy,
    load_hunter_industry_mapping,
    load_location_coverage_config,
    load_pipeline_config,
)
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.quota_policy import evaluate_provider_quota, pools_for_provider
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.company_discovery import plan_industry_scoped_sourcing
from leadgen.sourcing.contact_discovery import title_tiers_from_campaigns
from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter
import leadgen.sourcing.hunter_location_source as hunter_location_source
from leadgen.sourcing.location_coverage import record_location_coverage_stats, select_next_sourcing_location
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult

# The deliberate, small test scope. Do not widen without a fresh authorization.
SELECTED_INDUSTRIES = ["Cosmetics & Beauty", "Food & Beverage", "Tobacco & Smoking", "Soap & Bath"]
CAP_PER_INDUSTRY = 3  # max companies per industry allowed past Discover into Domain Search/Email Finder


class _MustNotBeCalledEnrichment:
    def fetch(self, lead, fields):
        raise AssertionError(
            f"REAL smoke test: enrichment was unexpectedly required (missing fields: {fields}) for "
            f"lead {lead.lead_id} — Hunter's Discover+Domain Search chain was expected to supply "
            "everything inline. Stopping rather than silently continuing on an unverified assumption."
        )


class _MustNotBeCalledVerification:
    def verify(self, email):
        raise AssertionError(
            f"REAL smoke test: verification was unexpectedly required for {email!r} — Hunter's Domain "
            "Search inline verification was expected to already be fresh. Stopping rather than silently "
            "continuing on an unverified assumption."
        )


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _CappedDiscoveryProvider:
    """Wraps a real CompanyDiscoveryProvider and truncates its results to
    at most `cap` companies. SCRIPT-LOCAL safety net for this one smoke
    test only — never part of the reusable pipeline. The real Discover
    call still runs in full (it is free/unmetered regardless of result
    count); only how many of its results proceed into quota-consuming
    Domain Search/Email Finder calls is capped."""

    def __init__(self, inner, cap: int):
        self.inner = inner
        self.cap = cap
        self.real_result_count: int | None = None

    def discover(self):
        result = self.inner.discover()
        self.real_result_count = len(result.companies)
        if len(result.companies) > self.cap:
            return dataclasses.replace(result, companies=result.companies[: self.cap])
        return result


def _capped_adapter(location, hunter_client, tiers, conn, cost_policy, *, canonical_industry, hunter_values):
    real_adapter = hunter_location_source.build_hunter_industry_scoped_adapter(
        location, hunter_client, tiers, conn, cost_policy,
        canonical_industry=canonical_industry, hunter_industry_values=hunter_values,
    )
    capped_provider = _CappedDiscoveryProvider(real_adapter.config.company_discovery_provider, CAP_PER_INDUSTRY)
    capped_config = dataclasses.replace(real_adapter.config, company_discovery_provider=capped_provider)
    return HunterSourceAdapter(conn, capped_config), capped_provider


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== REAL Hunter smoke test starting: {now_iso()} ===")
    print(f"Scope: California -> Los Angeles, industries={SELECTED_INDUSTRIES}, cap={CAP_PER_INDUSTRY}/industry")
    print()

    config_dir = REPO_ROOT / "config"

    # --- §3 pre-flight 1-3: load config -----------------------------------
    try:
        _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
        pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
        cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
        data_policy = load_data_policy(config_dir / "data_policy.yaml")
        location_config = load_location_coverage_config(config_dir / "location_coverage.yaml")
        industry_mapping = load_hunter_industry_mapping(config_dir / "hunter_industry_mapping.yaml")
    except Exception as exc:
        print(f"FATAL: could not load configuration: {exc}")
        return 2

    print("=== Startup validation (CLAUDE.md §20) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"])
        print("valid")
    except ConfigValidationError as exc:
        print(f"FATAL: {len(exc.errors)} configuration error(s) — refusing to run:")
        for error in exc.errors:
            print(f"  - {error}")
        return 2

    print(f"Location config: country={location_config.country!r} state={location_config.starting_state!r} "
          f"city={location_config.states[0].cities[0]!r}")

    # --- §3 pre-flight 4: confirm the selected industries are mapped ------
    plan = plan_industry_scoped_sourcing(campaigns, industry_mapping.mapping)
    mapped_dict = dict(plan.mapped)
    missing = [i for i in SELECTED_INDUSTRIES if i not in mapped_dict]
    if missing:
        print(f"FATAL: selected industries not mapped: {missing}")
        return 2
    print(f"Confirmed mapped: {len(mapped_dict)} of {len(mapped_dict) + len(plan.unmapped)} canonical industries "
          f"total; all {len(SELECTED_INDUSTRIES)} selected industries are mapped:")
    for industry in SELECTED_INDUSTRIES:
        print(f"  {industry} -> {mapped_dict[industry]}")

    # --- §3 pre-flight 5: derived title hierarchy --------------------------
    tiers = title_tiers_from_campaigns(campaigns)
    print(f"Title hierarchy: primary={len(tiers.primary)} secondary={len(tiers.secondary)} "
          f"executive={len(tiers.executive)} keywords (derived from real campaigns.yaml)")

    # --- §3 pre-flight 6/7: structural safety confirmations ----------------
    import inspect
    import leadgen.campaigns.router as router_module

    router_source = inspect.getsource(router_module)
    assert "_has_no_approved_title_match" in router_source, "mandatory-title gate not found in router.py"
    assert not hasattr(hunter_location_source, "build_hunter_source_adapter_for_location"), \
        "unsafe location-only builder has returned"
    assert not hasattr(hunter_location_source, "build_hunter_source_adapters_for_location"), \
        "unsafe location-only builder has returned"
    print("Confirmed: mandatory-title gate present in router.py")
    print("Confirmed: no location-only fallback builder exists in hunter_location_source.py")

    # --- §3 pre-flight 8/9/10: quota + cost policy, read-only --------------
    db_path = REPO_ROOT / "data" / "leadgen.db"
    try:
        conn = connect(db_path)
        init_db(conn)
        repository.sync_campaigns(conn, campaigns)
    except Exception as exc:
        print(f"FATAL: could not open/prepare the database at {db_path}: {exc}")
        return 2

    print()
    print("=== Cost/quota pre-flight (existing persisted mechanism, no /account refresh) ===")
    max_domain_search_calls = len(SELECTED_INDUSTRIES) * CAP_PER_INDUSTRY
    for provider_name in ("hunter_discover", "hunter_domain_search", "hunter_email_finder"):
        decision_cost = cost_policy.providers.get(provider_name)
        if decision_cost is None or not (decision_cost.enabled and decision_cost.approved and decision_cost.cost_tier == "free"):
            print(f"FATAL: {provider_name} is not enabled/approved/free in cost_policy.yaml — refusing to run.")
            conn.close()
            return 2
        account, pools = pools_for_provider(provider_name, cost_policy)
        quota = evaluate_provider_quota(conn, provider_name, cost_policy)
        print(f"  {provider_name}: cost_tier=free approved=true pools={pools} quota_allowed={quota.allowed} "
              f"details={quota.details}")
        if not quota.allowed:
            print(f"FATAL: {provider_name} quota check failed ({quota.reason}) — refusing to run.")
            conn.close()
            return 2

    print(f"Estimated max real operations this test: {len(SELECTED_INDUSTRIES)} Discover (unmetered) + up to "
          f"{max_domain_search_calls} Domain Search + up to {max_domain_search_calls} Email Finder fallback "
          f"(only if Domain Search yields no email) — all cost_tier=free, paid_usage_authorized=false "
          f"everywhere in cost_policy.yaml. Zero paid operations possible.")

    api_key = os.environ.get("HUNTER_API_KEY")
    if not api_key:
        print("FATAL: HUNTER_API_KEY not set — refusing to run.")
        conn.close()
        return 2

    # --- Build the 4 capped, industry-scoped real adapters -----------------
    location = select_next_sourcing_location(conn, location_config)
    if location is None:
        print("FATAL: select_next_sourcing_location() returned None — nothing configured to source.")
        conn.close()
        return 2
    print()
    print(f"Selected location row: {location.country} / {location.state} / {location.city_or_area} "
          f"(status={location.coverage_status})")

    client = HunterClient(api_key, RequestsHttpTransport())
    capped_providers: dict[str, _CappedDiscoveryProvider] = {}
    adapters = []
    for industry in SELECTED_INDUSTRIES:
        adapter, capped = _capped_adapter(
            location, client, tiers, conn, cost_policy,
            canonical_industry=industry, hunter_values=mapped_dict[industry],
        )
        adapters.append(adapter)
        capped_providers[industry] = capped

    credentials_path = os.environ["GOOGLE_SHEETS_CREDENTIALS_FILE"]
    sheet_writer = GoogleSheetsWriter(credentials_path)

    print()
    print("=== Running the REAL, unmodified pipeline (run_pipeline) against 4 real Discover operations ===")
    try:
        run = run_pipeline(
            conn,
            source_adapters=adapters,
            campaigns=campaigns,
            pipeline_config=pipeline_config,
            cost_policy=cost_policy,
            data_policy=data_policy,
            enrichment_provider_name="must_not_be_called",
            enrichment_provider=_MustNotBeCalledEnrichment(),
            verification_provider_name="must_not_be_called",
            verification_provider=_MustNotBeCalledVerification(),
            verification_status_mapping={},
            content_store=_EmptyContentStore(),
            sheet_writer=sheet_writer,
            dry_run=False,  # explicit LIVE per §8 - real export gated by the pipeline's own hard gates
        )
    except Exception:
        print()
        print("!!! The real run raised an exception mid-batch. Full traceback: !!!")
        traceback.print_exc()
        print()
        print("Persisting whatever coverage statistics are available so far, then stopping.")
        run = None

    print()
    print("=== Real Discover result sizes (before the script-local cap) ===")
    for industry, capped in capped_providers.items():
        print(f"  {industry}: Hunter returned {capped.real_result_count} companies, "
              f"{min(capped.real_result_count or 0, CAP_PER_INDUSTRY)} proceeded past the cap")

    if run is not None:
        counts = run.counts or {}
        print()
        print("=== run_pipeline() counts ===")
        for key, value in counts.items():
            print(f"  {key}: {value}")

        discovered = counts.get("discovered", 0)
        duplicates = counts.get("duplicates", 0)
        exportable = sum((counts.get("assigned") or {}).values())
        record_location_coverage_stats(
            conn, location,
            businesses_discovered=discovered,
            canonical_leads_created=max(discovered - duplicates, 0),
            duplicates=duplicates,
            suppressed=counts.get("suppressed", 0),
            unmatched=counts.get("unmatched", 0),
            exportable=exportable,
            run_id=run.run_id,
        )
        print()
        print("Coverage statistics recorded (location NOT marked completed - see module docstring).")
    else:
        print("No run.counts available (the run did not complete) — coverage stats not recorded this pass.")

    print()
    print("=== Final location coverage row ===")
    final = repository.list_location_coverage_for_state(conn, location.country, location.state)[0]
    print(f"  status={final.coverage_status} businesses_discovered={final.businesses_discovered} "
          f"canonical_leads_created={final.canonical_leads_created} duplicates={final.duplicates} "
          f"suppressed={final.suppressed} unmatched={final.unmatched} exportable={final.exportable}")

    print()
    print("=== Post-run quota observation (still the same persisted mechanism, no refresh) ===")
    for provider_name in ("hunter_domain_search", "hunter_email_finder"):
        quota = evaluate_provider_quota(conn, provider_name, cost_policy)
        print(f"  {provider_name}: {quota.details}")

    conn.close()
    print()
    print(f"=== Done: {now_iso()} ===")
    return 0 if run is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
