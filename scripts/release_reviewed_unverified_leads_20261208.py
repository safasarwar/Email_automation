"""Releases client-approved website-reviewed leads that are NOT yet verified
(2026-12-08: needs-review leads surfaced by the 2026-12-07 re-verify step).

Input: data/audits/website_review_decisions_20261208_unverified.txt
    lead_id | campaign | what the website shows

The 2026-12-02 release script only handles verified leads. These leads are
temporarily unverified (no verifier ever gave a real answer), so after the
review they go through the pipeline's own re-verification path instead:

  1. records a QUALIFIED qualification_review per listed campaign
     (append-only; a review only resolves NEEDS_REVIEW, never an automatic
     REJECTED) and stores the recomputed per-campaign decision exactly as the
     export gate computes it (qualification.current_decision);
  2. runs exactly these leads through retry_temporarily_unverified_leads():
     FREE verification (paid BounceVerify leg removed and de-authorized in
     memory, as scripts/run_reverify_stuck_leads.py) -> authoritative routing
     -> outreach selection -> preparation -> export, with every existing gate
     (verification, suppression, cross-campaign, qualification).

Each lead must still be 'normalized', unsuppressed, temporarily unverified,
and its email domain must match the reviewed company domain - otherwise it
is skipped and reported.

Default: read-only plan (no network, no writes). --apply performs 1-2 LIVE.
Holds the outreach and sourcing run locks.

Usage: .venv/Scripts/python.exe scripts/release_reviewed_unverified_leads_20261208.py [--apply]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.pipeline import is_temporarily_unverified, retry_temporarily_unverified_leads  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.verification.qualification import QUALIFIED, current_decision, record_review  # noqa: E402

REVIEWER = "Claude website review (client-approved, 2026-12-08)"
DECISIONS = REPO_ROOT / "data" / "audits" / "website_review_decisions_20261208_unverified.txt"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_{name}", REPO_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse(path: Path) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            lead_id, cid, shows = [p.strip() for p in line.split("|", 2)]
            out.setdefault(lead_id, []).append((cid, shows))
    return out


def _problem(lead) -> str | None:
    if lead is None:
        return "lead_not_found"
    if lead.status != "normalized":
        return f"status_is_{lead.status}"
    if lead.suppressed:
        return "suppressed"
    if not is_temporarily_unverified(lead):
        return "not_temporarily_unverified"
    email_domain = (lead.email or "").rsplit("@", 1)[-1].lower()
    company = (lead.company_domain or "").lower().removeprefix("www.")
    if email_domain != company:
        return f"email_domain_mismatch({email_domain} vs {company})"
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--decisions", default=str(DECISIONS))
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    reverify = _load("run_reverify_stuck_leads")
    cost_policy = reverify._free_only_policy(load_cost_policy(config_dir / "cost_policy.yaml"))
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"], cost_policy=cost_policy)
    except ConfigValidationError as exc:
        print(f"FATAL: configuration invalid - nothing processed: {exc.errors}")
        return 2
    decisions = parse(Path(args.decisions))
    for pairs in decisions.values():
        for cid, _ in pairs:
            if cid not in campaigns_by_id:
                print(f"FATAL: unknown campaign {cid} in decisions file")
                return 2

    cycle = _load("run_location_sourcing_cycle")
    outreach = _load("run_outreach_cycle")
    locks, held = [RunLock(outreach._LOCK_PATH), RunLock(cycle._LOCK_PATH)], []
    try:
        for lock in locks:
            lock.acquire()
            held.append(lock)
    except RunLockHeld as exc:
        print(f"NOTE: a scheduled cycle is running ({exc}) - try again later. Nothing processed.")
        for lock in held:
            lock.release()
        return 0

    results: dict[str, dict] = {}
    try:
        conn = connect(REPO_ROOT / "data" / "leadgen.db")
        init_db(conn)
        ready = []
        for lead_id, pairs in decisions.items():
            lead = repository.get_lead(conn, lead_id)
            rec = {"lead_id": lead_id, "domain": lead.company_domain if lead else None,
                   "email": lead.email if lead else None, "campaigns": [c for c, _ in pairs]}
            results[lead_id] = rec
            problem = _problem(lead)
            if problem:
                rec["result"] = "skipped_" + problem
                continue
            if not args.apply:
                rec["result"] = "would_review_and_reverify"
                continue
            qualified = []
            for cid, shows in pairs:
                dup = conn.execute("SELECT 1 FROM qualification_reviews WHERE lead_id=? AND campaign_id=? "
                                   "AND decision=? AND reviewed_by=?", (lead_id, cid, QUALIFIED, REVIEWER)).fetchone()
                if not dup:
                    record_review(conn, lead_id=lead_id, campaign_id=cid, decision=QUALIFIED,
                                  reason="company website shows it makes its own products for this campaign",
                                  evidence=f"https://{lead.company_domain}/ - {shows}", reviewed_by=REVIEWER)
                d = current_decision(conn, lead, campaigns_by_id[cid])
                if d.outcome == QUALIFIED and lead.business_evidence:
                    ev = dict(lead.business_evidence)
                    ev["qualification"] = {**(ev.get("qualification") or {}), cid: d.to_dict()}
                    lead = replace(lead, business_evidence=ev, updated_at=now_iso())
                    repository.update_lead(conn, lead)
                    qualified.append(cid)
            conn.commit()
            rec["qualified_after_review"] = qualified
            if qualified:
                ready.append(lead_id)
            else:
                rec["result"] = "not_released_review_did_not_qualify"

        if args.apply and ready:
            provider_name, provider, mapping = cycle._build_verification_provider(
                conn, cost_policy, pipeline_config.verification_mode)
            if hasattr(provider, "bounceverify_provider"):
                provider.bounceverify_provider = None  # free verifiers only
            sheet_writer = cycle.GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
            run = retry_temporarily_unverified_leads(
                conn, lead_ids=ready, campaigns=campaigns, pipeline_config=pipeline_config, cost_policy=cost_policy,
                verification_provider_name=provider_name, verification_provider=provider,
                verification_status_mapping=mapping, content_store=cycle._EmptyContentStore(),
                sheet_writer=sheet_writer, dry_run=False)
            print(f"run {run.run_id}: {run.counts}")
            for lead_id in ready:
                lead = repository.get_lead(conn, lead_id)
                exported = [r[0] for r in conn.execute(
                    "SELECT campaign_id FROM export_records WHERE lead_id=? AND status='exported' AND run_id=?",
                    (lead_id, run.run_id))]
                rec = results[lead_id]
                rec.update(verification=lead.email_verification_status, status_after=lead.status,
                           exported_to=exported)
                rec["result"] = ("exported" if exported else
                                 f"not_exported_verification_{lead.email_verification_status}"
                                 if lead.email_verification_status != "verified" else "verified_not_exported")
        conn.close()
    finally:
        for lock in held:
            lock.release()

    summary: dict[str, int] = {}
    for r in results.values():
        print(json.dumps(r, ensure_ascii=False))
        summary[r["result"]] = summary.get(r["result"], 0) + 1
    print(json.dumps({"applied": args.apply, "summary": summary}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
