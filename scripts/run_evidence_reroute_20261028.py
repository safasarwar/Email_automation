"""2026-10-28 evidence re-route of EXISTING verified keyword-sourced leads
(client-approved after Decision A - plural / run-together evidence terms).

For every verified, unsuppressed, freshly-verified lead from a weak-evidence
source (apify_keyword_leads_finder / apify_industry_leads_finder) that is not
under an open manual-review entry, and every active campaign it has not been
exported to (by lead_id OR by the same email) and holds no live pair for,
this classifies the pair:

  create          - passes EVERY current routing gate (Phase-1 candidacy,
                    ICP score, title tier, exclusions, the company
                    name/domain evidence rule) - router.passes_current_
                    routing_rules(), the same function outreach re-checks with;
  needs_decision_b - fails ONLY because a broad campaign has no vocabulary of
                    its own (would pass with evidence_matching.
                    broad_campaigns_use_specialist_vocabulary, still OFF);
  not_eligible    - anything else (not shown pair by pair).

Report-only by default (Markdown preview). --apply appends ONE "assigned"
campaign_assignments row per `create` pair - exactly the row route_lead()
writes for an approved candidate - and nothing else: no lead status, no
existing assignment row, export, suppression or review entry is touched.
Idempotent: a pair that already has a live row is never selected again.
No provider call, no export, no email.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.eligibility import compute_candidate_campaigns  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_pipeline_config, with_industry_evidence_terms  # noqa: E402
from leadgen.campaigns.router import _WEAK_INDUSTRY_EVIDENCE_SOURCES, passes_current_routing_rules  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.text_matching import evidence_term_matches  # noqa: E402
from leadgen.scoring.icp import score_lead  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect  # noqa: E402
from leadgen.storage.models import CampaignAssignment  # noqa: E402
from leadgen.verification.email_verify import needs_verification  # noqa: E402

RUN_ID = "evidence_reroute_20261028"
PREVIEW_PATH = REPO_ROOT / "Docs" / "reviews" / "2026-10-28_evidence_reroute_preview.md"
LIVE_STATUSES = ("assigned", "retained_for_future", "outreach_selected", "campaign_prepared", "export_pending",
                 "exported")


@dataclasses.dataclass
class Pair:
    lead_id: str
    company: str
    domain: str
    source_campaigns: list[str]
    destination: str
    verification: str
    verified_at: str
    decision: str
    evidence: str
    score: int
    title_tier: str | None
    matched_rules: list[str]


def _source_campaigns(sources) -> list[str]:
    out = []
    for s in sources:
        payload = s.raw_payload if isinstance(s.raw_payload, dict) else {}
        cid = payload.get("keyword_leads_finder_campaign") or payload.get("industry_leads_finder_campaign")
        if cid and cid not in out:
            out.append(cid)
    return out or [s.source for s in sources if s.source in _WEAK_INDUSTRY_EVIDENCE_SOURCES][:1]


def _evidence(lead, campaign) -> str:
    kw = campaign.leadsfinder_keywords
    terms = [*(kw.company_keyword_includes if kw else []), *(kw.company_name_includes if kw else []),
             *dict(campaign.industry_evidence_terms).get(lead.industry or "", ())]
    for term in terms:
        for label, value in (("name", lead.company_name), ("domain", lead.company_domain)):
            if value and evidence_term_matches(term, value):
                return f"{label} {value!r} names {term!r}"
    return ""


def plan(conn, campaigns, pipeline_config) -> list[Pair]:
    with_b = {c.campaign_id: c for c in with_industry_evidence_terms(campaigns)}
    weights = pipeline_config.title_tier_weights
    ttl = pipeline_config.email_verification_ttl_days
    open_review = {r[0] for r in conn.execute("SELECT lead_id FROM quarantine_entries WHERE resolved = 0")}
    exported_pairs = {(r[0], r[1]) for r in conn.execute(
        "SELECT lead_id, campaign_id FROM export_records WHERE status = 'exported'")}
    exported_emails = {(r[0], r[1]) for r in conn.execute(
        "SELECT er.campaign_id, lower(l.verified_email) FROM export_records er JOIN leads l ON l.lead_id = er.lead_id "
        "WHERE er.status = 'exported' AND l.verified_email IS NOT NULL")}
    placeholders = ",".join("?" for _ in _WEAK_INDUSTRY_EVIDENCE_SOURCES)
    lead_ids = [r[0] for r in conn.execute(
        f"SELECT lead_id FROM leads WHERE email_verification_status = 'verified' AND suppressed = 0 "
        f"AND status NOT IN ('duplicate', 'suppressed') AND lead_id IN "
        f"(SELECT lead_id FROM lead_sources WHERE source IN ({placeholders})) ORDER BY created_at",
        tuple(sorted(_WEAK_INDUSTRY_EVIDENCE_SOURCES)))]
    pairs: list[Pair] = []
    for lead_id in lead_ids:
        lead = repository.get_lead(conn, lead_id)
        if lead is None or lead_id in open_review or needs_verification(lead, ttl):
            continue
        email = (lead.verified_email or "").lower()
        live = {a.campaign_id for a in repository.list_current_assignments(conn, lead_id)
                if a.assignment_status in LIVE_STATUSES}
        sources = repository.list_lead_sources(conn, lead_id)
        for campaign in campaigns:
            cid = campaign.campaign_id
            if (not campaign.active or cid in live or (lead_id, cid) in exported_pairs
                    or (cid, email) in exported_emails):
                continue
            if passes_current_routing_rules(lead, campaign, sources, weights):
                decision, judged = "create", campaign
            elif passes_current_routing_rules(lead, with_b[cid], sources, weights):
                decision, judged = "needs_decision_b", with_b[cid]
            else:
                continue
            result = score_lead(lead, judged.icp_rules, judged.exclusions, weights)
            pairs.append(Pair(
                lead_id=lead_id, company=lead.company_name or "", domain=lead.company_domain or "",
                source_campaigns=_source_campaigns(sources), destination=cid,
                verification=lead.email_verification_status, verified_at=(lead.email_verified_at or "")[:10],
                decision=decision, evidence=_evidence(lead, judged), score=result.score,
                title_tier=result.title_tier_matched, matched_rules=list(result.matched_rules)))
    return pairs


def apply(conn, pairs: list[Pair], campaigns_by_id, weights) -> int:
    created = 0
    with conn:
        for p in pairs:
            if p.decision != "create":
                continue
            lead = repository.get_lead(conn, p.lead_id)
            # re-check right before writing: still verified/unsuppressed/not under review, no live pair
            if (lead is None or lead.suppressed or lead.email_verification_status != "verified"
                    or repository.has_open_quarantine_entry(conn, p.lead_id)
                    or any(a.campaign_id == p.destination and a.assignment_status in LIVE_STATUSES
                           for a in repository.list_current_assignments(conn, p.lead_id))):
                continue
            campaign = campaigns_by_id[p.destination]
            if not passes_current_routing_rules(lead, campaign, repository.list_lead_sources(conn, p.lead_id), weights):
                continue
            result = score_lead(lead, campaign.icp_rules, campaign.exclusions, weights)
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=p.lead_id, campaign_id=p.destination, assignment_status="assigned",
                score_breakdown={"score": result.score, "matched_rules": result.matched_rules,
                                 "excluded_rules": result.excluded_rules, "title_tier_matched": result.title_tier_matched,
                                 "phase": RUN_ID, "evidence": p.evidence},
                run_id=RUN_ID, created_at=now_iso()))
            created += 1
    return created


def render(pairs: list[Pair], lead_count: int) -> str:
    lines = [
        "# Evidence re-route preview, 2026-10-28", "",
        "Existing verified keyword-sourced leads x campaigns they have not been exported to. "
        "`create` = passes every current routing gate with Decision A on (plural / run-together evidence "
        "terms); `needs_decision_b` = would only pass with broad_campaigns_use_specialist_vocabulary "
        "(still off) - NOT created.", "",
        f"Leads considered: {lead_count}. Pairs shown: {len(pairs)} "
        f"(create {sum(p.decision == 'create' for p in pairs)}, "
        f"needs_decision_b {sum(p.decision == 'needs_decision_b' for p in pairs)}).", "",
        "Safe because, for every pair: email verified (free verifier, within the 30-day TTL), not suppressed, "
        "no open manual-review entry, not already exported to that campaign (by lead or by email), no live "
        "pair already, and the exact router check outreach re-runs before export passes.", "",
        "| decision | lead_id | company | domain | source campaign | destination | verified | evidence | score / title tier |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for p in sorted(pairs, key=lambda p: (p.decision, p.destination, p.company)):
        lines.append(f"| {p.decision} | `{p.lead_id}` | {p.company} | {p.domain} | {', '.join(p.source_campaigns)} | "
                     f"{p.destination} | {p.verification} {p.verified_at} | {p.evidence} | {p.score} / {p.title_tier} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="append the `create` assignments (default: preview only)")
    args = parser.parse_args()
    _, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
    pipeline_config = load_pipeline_config(REPO_ROOT / "config" / "pipeline.yaml")
    if args.apply:
        conn = connect(REPO_ROOT / "data" / "leadgen.db")
    else:
        conn = sqlite3.connect(f"file:{REPO_ROOT / 'data' / 'leadgen.db'}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    try:
        pairs = plan(conn, campaigns, pipeline_config)
        leads = len({p.lead_id for p in pairs})
        PREVIEW_PATH.write_text(render(pairs, leads), encoding="utf-8")
        print(json.dumps({"leads": leads, "create": sum(p.decision == "create" for p in pairs),
                          "needs_decision_b": sum(p.decision == "needs_decision_b" for p in pairs)}))
        print(f"preview: {PREVIEW_PATH}")
        if args.apply:
            print(f"created {apply(conn, pairs, {c.campaign_id: c for c in campaigns}, pipeline_config.title_tier_weights)} assignment(s)")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
