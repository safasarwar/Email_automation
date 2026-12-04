"""DomainResolutionProvider (leadgen/sourcing/company_discovery.py protocol)
— 2026-09-07 "resolve the manual replenishment run's real blockers" task,
item 3.

REAL BLOCKER THIS FIXES: Overture Places supplies a business NAME with no
website/domain field for the great majority of small local businesses (a
confirmed, real finding from the 2026-09-07 manual replenishment run — 5
real Vape & E-Cigarette companies found, e.g. "Vape Guys", "Vape District",
all with `no_domain_available`). leadgen/sourcing/hunter_source_adapter.py's
HunterSourceAdapter.fetch() already has a real, wired `domain_resolution_provider`
slot for exactly this case — it has simply never had a real implementation
(company_discovery.py's own DomainResolutionProvider docstring: "No real
implementation of this protocol exists yet in this project"). This is that
implementation.

EVIDENCE DISCIPLINE (CLAUDE.md §26 "never invent domains" / company_
discovery.py's own DomainResolutionProvider docstring: "Must return a
domain ONLY when supported by real evidence... NEVER a guess"): this
provider NEVER constructs a domain from a company name (no
`company_name.com` guessing). It asks the ALREADY-APPROVED, ALREADY-
INTEGRATED Apify pipelinelabs Actor (config/apify_actors.yaml — the SAME
actor and SAME `company_discovery_actors.pipelinelabs_leads_finder`
field_map already used for real company discovery, reused verbatim here,
not duplicated) a company-NAME-scoped query (`companyNameIncludes`) and
returns a domain ONLY when the Actor's OWN real response — filtered by
its own name match, not any fuzzy logic added here — actually supplies one
for that company. No match, no domain field, or a transient/blocked call
all correctly return None (a legitimate "could not resolve", never a
guess) — company_discovery.py's own DomainResolutionProvider contract.

ZERO-COST: reuses Apify's EXISTING free_budget capability/account/quota
pool (config/cost_policy.yaml — same `cost_tier: free_budget`,
`paid_usage_authorized: false` as apify_company_discovery/apify_contact_
discovery) under its own new, narrowly-scoped provider_name
("apify_domain_resolution") so its usage is independently visible/
auditable and never silently pooled with the other two Apify call sites.
`max_items=1` (the smallest possible real call — only one matching record
is ever needed to read a domain) and the SAME `max_total_charge_usd` cap
convention as every other real Apify call in this project.

SELF-GATED (like leadgen/sourcing/chained_email_finder.py's
ChainedEmailFinderProvider and leadgen/verification/chained_verification.py's
ChainedVerificationProvider): leadgen/sourcing/hunter_source_adapter.py's
HunterSourceAdapter.fetch() calls `domain_resolution_provider.resolve()`
directly, with no external cost_policy/quota wrapper around that one call
site — so this class checks leadgen/common/cost_policy.py's
evaluate_provider() and leadgen/common/quota_policy.py's
evaluate_provider_quota() itself, exactly like every other real provider
call in this project, before ever calling Apify.
"""

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.quota_policy import evaluate_provider_quota
from leadgen.common.retry import is_transient_network_error
from leadgen.normalization.normalize import normalize_domain
from leadgen.sourcing.company_discovery import CompanyCandidate


def _resolve_path(item: dict, dotted_path: str):
    value = item
    for key in dotted_path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


class ApifyDomainResolutionProvider:
    """DomainResolutionProvider — see module docstring. `runner` is the same
    ApifyRunner protocol (leadgen/sourcing/apify_company_discovery.py) every
    other real Apify call in this project already uses; `field_map` should
    be config/apify_actors.yaml's own `company_discovery_actors.
    pipelinelabs_leads_finder.field_map` (the SAME confirmed `website:
    "companyDomain"` entry — no separate/duplicated actor config)."""

    NAME = "apify_domain_resolution"

    def __init__(
        self,
        conn: sqlite3.Connection,
        cost_policy: CostPolicyConfig,
        runner,
        *,
        actor_id: str,
        field_map: dict[str, str],
        company_name_filter_key: str,
        max_total_charge_usd: float = 1.0,
        run_id: str | None = None,
    ):
        self.conn = conn
        self.cost_policy = cost_policy
        self.runner = runner
        self.actor_id = actor_id
        self.field_map = field_map
        self.company_name_filter_key = company_name_filter_key
        self.max_total_charge_usd = max_total_charge_usd
        self.run_id = run_id
        # Same duck-typed convention as every other bounded-cost Apify call
        # in this project (apify_company_discovery.py/apify_contact_
        # discovery.py) — lets the quota gate check the tracked free-budget
        # pool has enough left for THIS specific bounded call.
        self.required_quota_units = round(max_total_charge_usd * 100)

    def resolve(self, candidate: CompanyCandidate) -> str | None:
        if not candidate.name:
            return None  # nothing to search by - never guess

        decision = evaluate_provider(self.NAME, self.cost_policy)
        if not decision.allowed:
            errors_module.record_error(
                self.conn, stage="domain_resolution", error_type="blocked_by_cost_policy",
                provider=self.NAME, message=decision.reason, retryable=False, run_id=self.run_id,
            )
            return None

        quota = evaluate_provider_quota(self.conn, self.NAME, self.cost_policy, min_remaining=self.required_quota_units)
        if not quota.allowed:
            errors_module.record_error(
                self.conn, stage="domain_resolution", error_type=quota.reason or "quota_unavailable",
                provider=self.NAME, message=str(quota.details), retryable=False, run_id=self.run_id,
            )
            return None

        actor_input = {self.company_name_filter_key: [candidate.name]}
        try:
            result = self.runner.run(
                self.actor_id, actor_input, max_items=1, max_total_charge_usd=self.max_total_charge_usd,
            )
        except Exception as exc:
            retryable = is_transient_network_error(exc)
            errors_module.record_error(
                self.conn, stage="domain_resolution",
                error_type=ProviderStatus.UNAVAILABLE.value if retryable else "provider_exception",
                provider=self.NAME, message=str(exc), retryable=retryable, run_id=self.run_id,
            )
            return None

        if result.status_code != 201:
            # Same success-code convention as apify_company_discovery.py/
            # apify_contact_discovery.py's own _classify_status() — 201 is
            # run-sync-get-dataset-items' documented success code. Any
            # other status (quota/auth/rate-limit/server error) is recorded
            # and treated as "could not resolve this time", never a guess.
            errors_module.record_error(
                self.conn, stage="domain_resolution", error_type="unavailable",
                provider=self.NAME, message=f"http {result.status_code}",
                retryable=(result.status_code == 408 or 500 <= result.status_code < 600),
                run_id=self.run_id,
            )
            return None

        for item in result.items or []:
            if not isinstance(item, dict) or item.get("error"):
                continue  # a real, non-lead payload - never fabricated
            website_key = self.field_map.get("website")
            raw_domain = _resolve_path(item, website_key) if website_key else None
            if not raw_domain:
                continue
            domain = normalize_domain(raw_domain)
            if domain:
                return domain  # real evidence: the Actor's own name-filtered result supplied it

        # A real, successful call that simply had no domain-bearing match
        # for this company name — a legitimate "could not resolve", not an
        # error (mirrors company_discovery.py's own DomainResolutionProvider
        # contract: "Returns None when no safe resolution exists; that is a
        # legitimate, expected outcome, not a failure").
        return None
