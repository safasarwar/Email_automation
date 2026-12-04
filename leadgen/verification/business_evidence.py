# Business-relevance evidence for weak-provenance leads (2026-10-30).
#
# Client direction: qualify on the BUSINESS - a genuine operating company
# whose products plausibly need the campaign's packaging - not on a contact's
# job title, and never on a company-name/keyword match alone (2026-10-29 real
# case: "Soap on a Rope" matched the soap campaign by name and turned out to
# be a window and pressure washing company).
#
# For a lead found by keyword/industry search (router._WEAK_INDUSTRY_
# EVIDENCE_SOURCES), this reads the company's OWN homepage once - the
# existing, free, robots.txt-respecting classifier (leadgen/verification/
# homepage_evidence.py, config/homepage_classifier.yaml) - and stores the
# outcome on the lead (Lead.business_evidence). The router's evidence gate
# (router.business_evidence_problem) then accepts only "relevant": industry
# product terms + a product/shop signal + no service evidence.
#
# Gated by config/cost_policy.yaml homepage_evidence_live_qualification (free,
# but still an explicit switch). A TEMPORARY failure (HTTP 429, 5xx, timeout)
# is never evidence; the fetcher re-requests that site only after its backoff
# and within its attempt limit (homepage_evidence.TRANSIENT_FETCH_STATUSES,
# config/homepage_classifier.yaml fetch.retry_*), so a rate-limited site is
# not hammered. 2026-10-30: the earlier immediate retry after a pause - and
# dropping the cached failure before every check - is gone for that reason.

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import Lead
from leadgen.verification.homepage_evidence import TRANSIENT_FETCH_STATUSES

PROVIDER_NAME = "homepage_evidence_live_qualification"
CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "homepage_classifier.yaml"
TRANSIENT_STATUSES = TRANSIENT_FETCH_STATUSES


def needs_business_evidence(lead: Lead, campaigns, sources) -> bool:
    """Weak-provenance source, OR a title matching no requiring campaign's
    preferred titles (router.business_evidence_problem) - and not already
    judged for this industry/domain."""
    from leadgen.campaigns.router import _WEAK_INDUSTRY_EVIDENCE_SOURCES
    from leadgen.common.text_matching import any_keyword_matches

    requiring = [c for c in campaigns if c.active and c.require_business_evidence]
    if not requiring:
        return False
    weak = any(s.source in _WEAK_INDUSTRY_EVIDENCE_SOURCES for s in sources)
    untitled = any(
        not (lead.job_title and any_keyword_matches(
            [*c.icp_rules.title_keywords_primary, *c.icp_rules.title_keywords_secondary,
             *c.icp_rules.title_keywords_executive], lead.job_title))
        for c in requiring)
    if not (weak or untitled or any(c.require_business_evidence_for_all for c in requiring)):
        return False
    ev = lead.business_evidence or {}
    from leadgen.verification.qualification import config_for_campaigns

    qconf = config_for_campaigns(requiring)
    decided = ev.get("qualification") or {}
    return not (ev.get("industry") == lead.industry and ev.get("domain") == (lead.company_domain or "").lower()
                and ev.get("status") not in TRANSIENT_STATUSES
                and ev.get("qualification_version") == qconf.version
                and (ev.get("status") != "ok" or ev.get("extract_version", 1) >= 2)
                and all(c.campaign_id in decided for c in requiring))


def gather_business_evidence(conn: sqlite3.Connection, lead: Lead, campaigns, cost_policy, *, fetcher=None,
                             run_id: str | None = None) -> Lead:
    """Returns the lead with business_evidence set (and persisted) when it is
    needed and permitted; otherwise unchanged. Never raises for a network
    problem - an unconfirmed result simply fails the router's gate."""
    sources = repository.list_lead_sources(conn, lead.lead_id)
    if not needs_business_evidence(lead, campaigns, sources):
        return lead
    decision = evaluate_provider(PROVIDER_NAME, cost_policy)
    if not decision.allowed:
        errors_module.record_error(conn, stage="business_evidence", error_type="blocked_by_cost_policy",
                                   provider=PROVIDER_NAME, lead_id=lead.lead_id, message=decision.reason,
                                   retryable=False, run_id=run_id)
        return lead
    from leadgen.verification.homepage_evidence import HomepageFetcher, classify, load_classifier_config

    config = load_classifier_config(CONFIG_PATH)
    fetcher = fetcher or HomepageFetcher(conn, config)
    domain = (lead.company_domain or "").lower()
    ev = fetcher.fetch(domain)  # a temporary failure in backoff comes back cached - no request
    c = classify(ev, industry=lead.industry, campaign_vocabulary=None, config=config)
    # 2026-11-19: the authoritative per-campaign decision (QUALIFIED /
    # REJECTED / NEEDS_REVIEW) - see leadgen/verification/qualification.py.
    from leadgen.verification.qualification import apply_review, config_for_campaigns, qualify, review_override

    requiring = [x for x in campaigns if x.active and x.require_business_evidence]
    qconf = config_for_campaigns(requiring)
    qualification = {
        x.campaign_id: apply_review(qualify(ev, x.campaign_id, qconf),
                                    review_override(conn, lead.lead_id, x.campaign_id)).to_dict()
        for x in requiring}
    evidence = {
        "outcome": c.outcome, "reason": c.reason, "industry": lead.industry, "domain": domain, "status": ev.status,
        "title": ev.title[:200], "description": (ev.meta_description or ev.og_description)[:300],
        "industry_hits": c.industry_hits, "product_hits": c.product_hits, "service_hits": c.service_hits,
        "business_type": c.business_type,
        "checked_at": ev.fetched_at or now_iso(), "attempts": ev.attempts, "retry_after": ev.retry_after,
        "extract_version": ev.extract_version, "qualification_version": qconf.version,
        "qualification": qualification,
    }
    lead = replace(lead, business_evidence=evidence, updated_at=now_iso())
    repository.update_lead(conn, lead)
    return lead

