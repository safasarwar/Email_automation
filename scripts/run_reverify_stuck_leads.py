"""Free re-verification of already-sourced leads that are stuck only
because a verification provider was TEMPORARILY unavailable (2026-10-19).

Selects leads with leadgen.pipeline.is_temporarily_unverified() (no
external provider ever gave a real answer; at least one was temporarily
unavailable) created on/after --since, and re-runs the SAME verification ->
routing -> outreach selection -> preparation -> export tail every newly-
sourced lead goes through (leadgen.pipeline.retry_temporarily_unverified_
leads()). No sourcing, no enrichment.

FREE by construction: the paid Apify BounceVerify leg is removed from the
chain AND de-authorized in this process's in-memory policy - only the free
verifiers (EmailAwesome free tier, Hunter verifier, Abstract) can be
called. config/cost_policy.yaml is never modified. Dry run unless --live.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.pipeline import is_temporarily_unverified, retry_temporarily_unverified_leads  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402


def _free_only_policy(cost_policy):
    providers = dict(cost_policy.providers)
    if "bounceverify_email_verification" in providers:
        providers["bounceverify_email_verification"] = dataclasses.replace(
            providers["bounceverify_email_verification"], paid_usage_authorized=False)
    return dataclasses.replace(cost_policy, providers=providers)


def select_lead_ids(conn, since_iso: str, max_leads: int, until_iso: str | None = None,
                    routable_for=None, evidence_for=None) -> list[str]:
    """routable_for (2026-10-23, optional): (campaigns, pipeline_config) -
    keep only leads that would pass the CURRENT routing rules
    (router.passes_current_routing_rules, local and write-free) for at
    least one campaign they are not already exported to, so a free
    verification credit is never spent on a lead that cannot be exported.

    evidence_for (2026-12-06, optional, used with routable_for):
    (cost_policy, fetcher-or-None) - a lead whose ONLY blocker is that its
    company homepage has never been checked (router.blocked_only_by_missing_
    evidence) gets the pipeline's own free, cost-policy-gated homepage check
    (gather_business_evidence) first, then is tested again. Without this the
    step deadlocked: evidence is only gathered after a lead verifies, and a
    lead is only re-verified once it is routable, which needs evidence. At
    most max_leads homepage checks per run; a lead whose homepage then
    rejects it or needs review is still not re-verified."""
    rows = conn.execute(
        "SELECT lead_id FROM leads WHERE status = 'normalized' "
        "AND email_verification_status IN ('unknown', 'verification_failed') AND created_at >= ? "
        "AND (? IS NULL OR created_at < ?) ORDER BY created_at", (since_iso, until_iso, until_iso),
    ).fetchall()
    ids = []
    evidence_checks = 0
    for (lead_id,) in rows:
        if len(ids) >= max_leads:
            break
        lead = repository.get_lead(conn, lead_id)
        if lead is None or not is_temporarily_unverified(lead):
            continue
        if routable_for is not None and not _routable_somewhere(conn, lead, *routable_for):
            if evidence_for is None or evidence_checks >= max_leads:
                continue
            if not _blocked_only_by_missing_evidence(conn, lead, *routable_for):
                continue
            evidence_checks += 1
            lead = _gather_evidence(conn, lead, routable_for[0], *evidence_for)
            if not _routable_somewhere(conn, lead, *routable_for):
                continue
        ids.append(lead_id)
    return ids


def _not_yet_exported(conn, lead, campaigns):
    exported = {row[0] for row in conn.execute(
        "SELECT campaign_id FROM export_records WHERE lead_id = ? AND status = 'exported'", (lead.lead_id,))}
    return [c for c in campaigns if c.campaign_id not in exported]


def _routable_somewhere(conn, lead, campaigns, pipeline_config) -> bool:
    from leadgen.campaigns.router import passes_current_routing_rules

    sources = repository.list_lead_sources(conn, lead.lead_id)
    return any(passes_current_routing_rules(lead, c, sources, pipeline_config.title_tier_weights)
               for c in _not_yet_exported(conn, lead, campaigns))


def _blocked_only_by_missing_evidence(conn, lead, campaigns, pipeline_config) -> bool:
    from leadgen.campaigns.router import blocked_only_by_missing_evidence

    sources = repository.list_lead_sources(conn, lead.lead_id)
    return any(blocked_only_by_missing_evidence(lead, c, sources, pipeline_config.title_tier_weights)
               for c in _not_yet_exported(conn, lead, campaigns))


def _gather_evidence(conn, lead, campaigns, cost_policy, fetcher=None):
    from leadgen.verification.business_evidence import gather_business_evidence

    lead = gather_business_evidence(conn, lead, campaigns, cost_policy, fetcher=fetcher)
    conn.commit()
    return lead


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", required=True, help="only leads created on/after this ISO date, e.g. 2026-10-19")
    parser.add_argument("--until", default=None, help="only leads created BEFORE this ISO date (exclusive), e.g. 2026-10-19")
    parser.add_argument("--max-leads", type=int, default=50, help="hard cap on leads reconsidered this run (default 50)")
    parser.add_argument("--routable-only", action="store_true", help=(
        "only re-verify leads that would pass the CURRENT routing rules for a campaign they are not yet "
        "exported to - never spends a verification credit on a lead that could not be exported anyway. "
        "A lead blocked ONLY by a never-checked company homepage gets the free homepage check first "
        "(at most --max-leads checks per run), even in a dry run"))
    parser.add_argument("--live", action="store_true", help=(
        "really export to Google Sheets (default: dry run). NOTE: a dry run still makes the REAL (free) "
        "verification calls and saves their results - the leads are then no longer 'stuck' and a later --live "
        "run will skip them. Use a dry run only on leads you do not intend to export."))
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = _free_only_policy(load_cost_policy(config_dir / "cost_policy.yaml"))
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"], cost_policy=cost_policy)
    except ConfigValidationError as exc:
        print(f"FATAL: configuration invalid - nothing processed: {exc.errors}")
        return 2

    spec = importlib.util.spec_from_file_location("_cycle", REPO_ROOT / "scripts" / "run_location_sourcing_cycle.py")
    cycle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cycle)

    lock = RunLock(cycle._LOCK_PATH)  # never overlap a sourcing cycle writing the same leads
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: a sourcing cycle is running ({exc}) - try again later. Nothing processed.")
        return 0
    try:
        conn = connect(REPO_ROOT / "data" / "leadgen.db")
        init_db(conn)
        name, provider, mapping = cycle._build_verification_provider(conn, cost_policy, pipeline_config.verification_mode)
        if hasattr(provider, "bounceverify_provider"):
            provider.bounceverify_provider = None  # free verifiers only - no paid Apify leg at all

        since_iso = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc).isoformat()
        until_iso = datetime.fromisoformat(args.until).replace(tzinfo=timezone.utc).isoformat() if args.until else None
        lead_ids = select_lead_ids(conn, since_iso, args.max_leads, until_iso,
                                   routable_for=(campaigns, pipeline_config) if args.routable_only else None,
                                   evidence_for=(cost_policy, None) if args.routable_only else None)
        started = datetime.now(timezone.utc).isoformat()
        print(f"=== Re-verifying {len(lead_ids)} temporarily-unverified lead(s) created since {args.since}"
              f"{' and before ' + args.until if args.until else ''} "
              f"({'LIVE' if args.live else 'DRY RUN'}; free verifiers only) ===")
        if not lead_ids:
            print("Nothing to re-verify.")
            return 0

        sheet_writer = cycle.GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
        run = retry_temporarily_unverified_leads(
            conn, lead_ids=lead_ids, campaigns=campaigns, pipeline_config=pipeline_config, cost_policy=cost_policy,
            verification_provider_name=name, verification_provider=provider, verification_status_mapping=mapping,
            content_store=cycle._EmptyContentStore(), sheet_writer=sheet_writer, dry_run=not args.live,
        )
        print(f"run {run.run_id}: {run.counts}")
        statuses = {}
        for lead_id in lead_ids:
            lead = repository.get_lead(conn, lead_id)
            statuses[lead.email_verification_status] = statuses.get(lead.email_verification_status, 0) + 1
        print(f"verification results now: {statuses}")
        exports = conn.execute(
            "SELECT campaign_id, COUNT(*) FROM export_records WHERE status='exported' AND exported_at >= ? GROUP BY 1",
            (started,)).fetchall()
        print(f"exported by campaign this run: {dict(exports) or 'none'}")
        conn.close()
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
