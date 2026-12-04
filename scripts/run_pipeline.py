"""The REAL pipeline entrypoint (as opposed to scripts/run_pipeline_demo.py,
which is deliberately all-mock). Wires the actual production dependencies:

    config/campaigns.yaml + config/pipeline.yaml + config/cost_policy.yaml
    + config/data_policy.yaml (real, checked-in config)
    leadgen.export.google_sheets_gspread.GoogleSheetsWriter (real Google
        Sheets API, credentials from GOOGLE_SHEETS_CREDENTIALS_FILE in .env)
    leadgen.pipeline.run_pipeline (unmodified orchestrator)

into one script a human runs directly: `python scripts/run_pipeline.py
[--dry-run|--live]`.

CLAUDE.md §20 startup validation runs FIRST, against the REAL config,
before anything else — today that means it will legitimately report 7
active campaigns missing a google_sheet_id (only Campaign 1's real Sheet
has been created/shared/reviewed so far) and refuse to run at all. That is
correct, expected behavior, not a bug: "STOP BEFORE PROCESSING LEADS" is
the whole point of that gate. Once a human adds the remaining 7 real
google_sheet_id values to config/campaigns.yaml, this SAME script starts
working for those campaigns too — no code change required here.

Sourcing: no lead-source provider has been approved for real use yet
(config/cost_policy.yaml keeps every hunter_* entry disabled — a
deliberate, separate human decision, not something this script grants
itself). This script only wires a source adapter if cost policy already
approves one; otherwise it runs with zero sources, which is a safe,
structurally valid (if practically empty) run rather than an error, so
that startup validation and the export layer can still be exercised for
real the moment they're ready, independent of the sourcing decision.

Enrichment/verification providers: same story - none is approved yet, so
this script passes safe "not configured" stand-ins that cost_policy will
correctly refuse to call (never a crash, never a silently invented
result); a real run genuinely needing either fails closed with
blocked_by_cost_policy, per CLAUDE.md §12B/§12A.

Dry run: defaults to config/pipeline.yaml's dry_run_default (currently
true). Pass --live to actually write to Google Sheets once config is
complete; --dry-run forces a dry run regardless of the config default.

Run: python scripts/run_pipeline.py [--dry-run | --live]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config
from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation
from leadgen.common.ids import new_id
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
from leadgen.observability.run_log import format_summary
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.base import SourcingResult
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult


class _NoSourcesAdapter:
    """Used only when no lead source is approved yet - a structurally
    valid, empty run, never an error (CLAUDE.md §9: "the pipeline should be
    able to run with ... " down to zero configured sources; nothing
    downstream assumes at least one)."""

    def fetch(self) -> SourcingResult:
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=[])


class _NotConfiguredEnrichmentProvider:
    """Real stand-in for when no enrichment provider is approved yet.
    Structurally unreachable in practice (cost_policy.evaluate_provider()
    blocks the call before this is ever invoked, since the provider name
    below is deliberately absent from config/cost_policy.yaml) - but if it
    somehow were invoked, it fails safely rather than crashing the run or
    fabricating data."""

    def fetch(self, lead, fields):
        return EnrichmentResult(status=ProviderStatus.BLOCKED_BY_COST_POLICY, fields={})


class _NotConfiguredVerificationProvider:
    """Same reasoning as _NotConfiguredEnrichmentProvider, for email
    verification. CLAUDE.md §12A: a provider being unavailable/unconfigured
    must never be converted into a fabricated 'verified' result."""

    def verify(self, email: str) -> VerificationCallResult:
        return VerificationCallResult(provider_status="blocked_by_cost_policy", reason="no real verification provider configured yet")


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _build_source_adapters(cost_policy: CostPolicyConfig) -> list:
    """Only wires a REAL source adapter when cost policy already approves
    it - never grants approval itself (CLAUDE.md §12B). Extend this
    function, not the pipeline, when a source provider is actually
    approved for production use; it stays a no-op list until then."""
    adapters: list = []
    # Example (left commented intentionally - Hunter is not yet approved
    # for a real pipeline run; config/cost_policy.yaml's hunter_* entries
    # are still enabled: false):
    #
    # if evaluate_provider("hunter_discover", cost_policy).allowed:
    #     tiers = title_tiers_from_campaigns(campaigns)  # leadgen/sourcing/
    #     # contact_discovery.py - derives the shared title hierarchy from
    #     # the SAME config/campaigns.yaml ICP rules campaign scoring uses;
    #     # never hand-copy the primary/secondary/executive lists here.
    #     ... construct a real HunterClient + HunterSourceAdapter using
    #     tiers here ...
    if not adapters:
        adapters.append(_NoSourcesAdapter())
    return adapters


def _build_bounceverify_provider(conn, cost_policy: CostPolicyConfig, budget_workflow_run_id: str | None = None):
    """2026-10-12 TEMPORARY "BounceVerify-first" arrangement (see leadgen/
    verification/bounceverify_verify.py's own module docstring for the
    confirmed actor contract/cost and leadgen/campaigns/schema.py
    PipelineConfig.verification_mode's docstring for the full rationale).

    Reuses leadgen/sourcing/apify_client.py's select_apify_account() -
    the SAME primary/fallback/paid-third-account Apify-account selection
    the real sourcing scripts use - so this leg also benefits from the
    APIFY_API_TOKEN_1 -> APIFY_API_TOKEN_2 -> APIFY_API_TOKEN_3 fallback.
    Returns None if no token is configured at all (the "prepared but not
    activated" convention every other optional provider in this project
    already follows) - whether a real call can ever succeed is separately,
    and more strictly, gated by config/cost_policy.yaml's bounceverify_
    email_verification.paid_usage_authorized (a human-only edit, never set
    here).

    `budget_workflow_run_id` (2026-10-17, optional): see leadgen/common/
    apify_paid_budget.py's BudgetGuardedApifyRunner - wraps the real runner
    ONLY when the third (genuinely paid) account was actually selected, so
    every real BounceVerify call against it passes through that account's
    circuit breaker immediately before spending anything. Accounts 1/2 are
    completely unaffected."""
    import yaml

    from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
    from leadgen.sourcing.apify_client import THIRD_QUOTA_ACCOUNT, ApifyClient
    from leadgen.sourcing.apify_client import RequestsHttpTransport as ApifyHttpTransport
    from leadgen.sourcing.apify_client import select_apify_account
    from leadgen.sourcing.apify_company_discovery import RealApifyRunner
    from leadgen.verification.bounceverify_verify import BounceVerifyConfig, BounceVerifyProvider

    selection = select_apify_account(conn, cost_policy)
    if not selection.api_token:
        return None

    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        actors_raw = yaml.safe_load(fh)
    actor_cfg = actors_raw["email_verification_actors"]["bounceverify_email_verifier"]

    client = ApifyClient(selection.api_token, ApifyHttpTransport())
    runner = RealApifyRunner(client)
    if selection.quota_account == THIRD_QUOTA_ACCOUNT:
        budget_config = selection.cost_policy.apify_paid_budgets.get("token_3")
        if budget_config is not None:
            runner = BudgetGuardedApifyRunner(
                runner, conn, budget_config, selection.cost_policy, run_id=budget_workflow_run_id,
                workflow_name="run_pipeline", campaign_id=None, task="bounceverify_email_verification",
            )
    return BounceVerifyProvider(
        runner, BounceVerifyConfig(actor_id=actor_cfg["actor_id"], max_total_charge_usd=actor_cfg["max_total_charge_usd"]),
    )


def _build_verification_provider(
    conn, cost_policy: CostPolicyConfig, verification_mode: str = "provider_chain",
    budget_workflow_run_id: str | None = None,
):
    """Returns (provider_name, provider, status_mapping) for verify_email().

    `verification_mode` (2026-10-09, optional, defaults to the existing
    "provider_chain" behavior for every caller that omits it): when set to
    "local_only" (config/pipeline.yaml's PipelineConfig.verification_mode —
    see its own docstring for the full rationale), every real provider leg
    is omitted and the SAME ChainedVerificationProvider class is built with
    hunter_provider=abstract_provider=emailawesome_provider=mailveri_provider
    =None. That class already treats a None leg as "skip, no call, no cost"
    (leadgen/verification/chained_verification.py _try_step()) and already
    falls through to its terminal local_conservative_check step, which can
    never return `verified` - so this is not a new code path, just a
    deliberate, explicit choice of which legs to build.

    ACTIVATED 2026-09-11: hunter_email_verifier and
    abstract_api_email_verification are now enabled: true/approved: true in
    config/cost_policy.yaml (a deliberate human decision — both were already
    implemented, already real-call-confirmed working against the primary
    Hunter/Abstract accounts, and already permitted under the $0 policy).
    This function still never GRANTS that approval itself — it only builds
    the real provider objects; leadgen/common/cost_policy.py's gate (read
    from config/cost_policy.yaml) is what actually allows or refuses each
    real call, exactly as for every other provider in this project.

    EmailAwesome was ADDED 2026-09-10 (chain step after Abstract) — the
    client supplied EMAILAWESOME_API_KEY and a working curl and asked for
    it "when hunter and abstract are exhausted"; its async submit-then-poll
    contract is confirmed against real calls (see
    leadgen/verification/emailawesome_verify.py). config/cost_policy.yaml's
    emailawesome_email_verification entry is enabled: true/approved: true.

    MailVeri is deliberately EXCLUDED (mailveri_provider stays None) —
    config/cost_policy.yaml's mailveri_email_verification entry stays
    enabled: false because five independent real confirmation calls
    (2026-09-09 .. 2026-09-16) all returned HTTP 404 against its documented
    endpoint (see leadgen/verification/mailveri_verify.py's header). Passing
    None simply skips that step — re-add it only after a human obtains a
    corrected endpoint and a fresh real confirmation call succeeds.

    mx_host_lookup (2026-09-14, bounce-investigation follow-up) is always
    wired to a real DnsPythonMxHostLookup — a local DNS query, zero-cost
    (CLAUDE.md §12B), used only to attach purely additive visibility
    metadata (leadgen/verification/mx_provider.py) — never consulted by the
    export gate itself. See ChainedVerificationProvider's docstring."""
    import os

    from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
    from leadgen.verification.abstract_api_verify import AbstractApiVerificationProvider
    from leadgen.verification.abstract_api_verify import RequestsHttpTransport as AbstractHttpTransport
    from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING, ChainedVerificationProvider
    from leadgen.verification.emailawesome_verify import EmailAwesomeVerificationProvider
    from leadgen.verification.emailawesome_verify import RequestsHttpTransport as EmailAwesomeHttpTransport
    from leadgen.verification.hunter_email_verifier import HunterEmailVerifierProvider
    from leadgen.verification.local_fallback_verify import CachingMxResolver, DnsPythonMxResolver
    from leadgen.verification.mx_provider import DnsPythonMxHostLookup

    # 2026-10-09 "functional local verifier": a real MX resolver, wrapped in
    # a same-run cache (leadgen/verification/local_fallback_verify.py) - a
    # free, local DNS lookup (CLAUDE.md §12B), used by the terminal local
    # conservative check in BOTH modes below. It only ever produces a
    # REJECT or a more-specific-but-still-non-exportable signal (see that
    # module's own policy determination) - wiring it in is a pure
    # observability/diagnostic improvement, never a weakening of the gate.
    mx_resolver = CachingMxResolver(DnsPythonMxResolver())

    if verification_mode == "local_only":
        print("  Verification mode: LOCAL-ONLY (config/pipeline.yaml verification_mode=local_only) - "
              "Hunter/Abstract/EmailAwesome/MailVeri will NOT be called; only local conservative checks run "
              "(syntax, disposable-domain, role-account, real MX presence), which can never produce a "
              "'verified' result (CLAUDE.md §12A).")
        chain = ChainedVerificationProvider(
            conn, cost_policy, hunter_provider=None, abstract_provider=None,
            emailawesome_provider=None, mailveri_provider=None,
            mx_host_lookup=DnsPythonMxHostLookup(), mx_resolver=mx_resolver,
        )
        return "verification_fallback_chain", chain, CHAINED_VERIFICATION_STATUS_MAPPING

    hunter_key = os.environ.get("HUNTER_API_KEY")
    abstract_key = os.environ.get("ABSTRACT_API_KEY") or os.environ.get("ABSTRACT_API_EMAIL_VALIDATION_KEY")
    emailawesome_key = os.environ.get("EMAILAWESOME_API_KEY") or os.environ.get("emailawesome_api_key")
    hunter_provider = HunterEmailVerifierProvider(HunterClient(hunter_key, RequestsHttpTransport())) if hunter_key else None
    abstract_provider = AbstractApiVerificationProvider(abstract_key, AbstractHttpTransport()) if abstract_key else None
    emailawesome_provider = (
        EmailAwesomeVerificationProvider(emailawesome_key, EmailAwesomeHttpTransport()) if emailawesome_key else None
    )
    # 2026-10-17 strict provider priority: the PAID Apify BounceVerify actor is
    # the LAST resort in this one chain - ChainedVerificationProvider only
    # tries it once every configured provider above is genuinely exhausted
    # or unauthorized for this email (never on an inconclusive result, a
    # transient error, or an unknown quota state).
    bounceverify_provider = _build_bounceverify_provider(conn, cost_policy, budget_workflow_run_id)
    print("  Verification order: EmailAwesome -> Hunter verifier -> Abstract -> (MailVeri, disabled) -> "
          f"BounceVerify/Apify LAST RESORT ({'configured' if bounceverify_provider is not None else 'not configured'}) "
          "-> local conservative check")
    if (hunter_provider is None and abstract_provider is None and emailawesome_provider is None
            and bounceverify_provider is None):
        # No credential present - nothing real to build; stay a safe no-op
        # rather than constructing a chain with nothing in it.
        return "no_real_verification_provider_configured", _NotConfiguredVerificationProvider(), {}
    chain = ChainedVerificationProvider(
        conn, cost_policy, hunter_provider=hunter_provider, abstract_provider=abstract_provider,
        emailawesome_provider=emailawesome_provider, mailveri_provider=None,
        bounceverify_provider=bounceverify_provider,
        mx_host_lookup=DnsPythonMxHostLookup(), mx_resolver=mx_resolver,
    )
    return "verification_fallback_chain", chain, CHAINED_VERIFICATION_STATUS_MAPPING


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="force a dry run regardless of config/pipeline.yaml's default")
    mode.add_argument("--live", action="store_true", help="force a real run (writes to Google Sheets) regardless of the config default")
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")

    required_env_vars = ["GOOGLE_SHEETS_CREDENTIALS_FILE"]

    print("=== Startup validation (CLAUDE.md §20) ===")
    try:
        run_startup_validation(campaigns, pipeline_config, required_env_vars, cost_policy=cost_policy)
        print("valid - all 8 campaigns are fully configured")
    except ConfigValidationError as exc:
        print(f"{len(exc.errors)} error(s) found - refusing to process any lead until fixed:")
        for error in exc.errors:
            print(f"  - {error}")
        print()
        print("This is expected until every campaign's real google_sheet_id is filled in")
        print("config/campaigns.yaml. No code change is needed here once they are - rerun")
        print("this same script.")
        return

    dry_run = True if args.dry_run else (False if args.live else None)

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)
    init_db(conn)

    sheet_writer = GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
    # 2026-10-17: a correlation id for THIS script invocation, scoped to
    # leadgen/common/apify_paid_budget.py's per-workflow $ /call-count caps
    # (the third, paid Apify account only) - independent of the `runs`
    # table's own run_id (not yet created at this point in main()); every
    # real paid-account call made during this one invocation shares it.
    budget_workflow_run_id = new_id()
    verification_provider_name, verification_provider, verification_status_mapping = _build_verification_provider(
        conn, cost_policy, pipeline_config.verification_mode, budget_workflow_run_id,
    )

    run = run_pipeline(
        conn,
        source_adapters=_build_source_adapters(cost_policy),
        campaigns=campaigns,
        pipeline_config=pipeline_config,
        cost_policy=cost_policy,
        data_policy=data_policy,
        enrichment_provider_name="no_real_enrichment_provider_configured",
        enrichment_provider=_NotConfiguredEnrichmentProvider(),
        verification_provider_name=verification_provider_name,
        verification_provider=verification_provider,
        verification_status_mapping=verification_status_mapping,
        content_store=_EmptyContentStore(),
        sheet_writer=sheet_writer,
        dry_run=dry_run,
        required_env_vars=required_env_vars,
    )

    print()
    print("=== Run summary ===")
    print(format_summary(run))

    conn.close()


if __name__ == "__main__":
    main()
