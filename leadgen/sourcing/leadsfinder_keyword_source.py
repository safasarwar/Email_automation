# KEYWORD leads-finder source adapter (2026-09-11, redesigned 2026-09-18) —
# the sourcing method the client used manually for soap (camp-08) and
# e-liquid (camp-05), wired into the daily 08:00 deficit cycle for the 4
# SPECIALIST campaigns (05 e-liquid, 06 cigarette/tobacco, 07 candle, 08 soap).
#
# It searches the pipelinelabs/leads-finder Actor (config/apify_actors.yaml)
# by PRODUCT KEYWORD + COMPANY NAME across the USA, exactly as the client's
# manual runs did:
#
#   companyKeywordIncludes = campaign.leadsfinder_keywords.company_keyword_includes
#   companyNameIncludes    = campaign.leadsfinder_keywords.company_name_includes
#   companyMatchMode       = "any"
#   emailStatusIncludes    = ["verified"]        # Apollo/Lusha/ZoomInfo's
#                                                 # "verified" - NOT ours
#   personLocationCountryIncludes = ["United States"]
#   personLocationStateIncludes   = [<one US state>]   # the "slice"
#   personTitleIncludes           = <campaign buyer titles>
#   totalResults                  -> bounded batch size
#
# 2026-09-18 REDESIGN (real production findings, confirmed by live probes —
# see scripts/run_diagnostic_*_20260917/18.py):
#   1. The Actor does NOT paginate off `customOffset`. It keeps its OWN
#      per-account "saved search" cursor per exact filter combination that
#      advances on every real call; `customOffset` had no reliable effect,
#      and even `resetProgress` + `customOffset` is NOT deterministic (the
#      same call twice returned different leads). So this adapter no longer
#      sends customOffset at all.
#   2. When that saved search reaches the end, the Actor returns a single
#      self-describing diagnostic row (status "end_of_saved_search") instead
#      of leads. This adapter detects it and reports `slice_exhausted`.
#   3. The daily pass therefore controls coverage ITSELF, by splitting each
#      campaign's search into per-US-state SLICES (disjoint sub-pools, each
#      its own saved search) and tracking, in SQLite, which slices are
#      exhausted (leadgen/storage/repository.py leadsfinder_keyword_slices).
#      `resetProgress` is used ONLY when every slice has been exhausted and
#      the cycle wraps around (any re-surfaced lead is caught by the
#      project's own two-pass dedup, CLAUDE.md §12).
#   4. A buyer-title filter (`personTitleIncludes`, built from the campaign's
#      own ICP title lists) is applied at the source so the Actor returns
#      people who can actually score for the campaign, instead of the ~90%
#      of random employees (HR/IT/accounting) that previously failed the ICP
#      title tier and wasted credits (CLAUDE.md §11A minimum-necessary data).
#
# It behaves as a plain SourceAdapter (leadgen/sourcing/base.py): fetch()
# returns RawLeads. Every one is stamped with the campaign's single
# canonical industry (evidence-based — the keyword/name filter is exactly
# that industry) and country "United States". It DELIBERATELY does NOT
# populate email_verification_* — an Actor emailStatus of "verified" /
# "deliverable" is NOT this project's VERIFIED state (CLAUDE.md §12A);
# every email flows through the unmodified verification chain (which now
# includes EmailAwesome after Hunter + Abstract).
#
# COST: the same real Apify account + tracked free_budget pool as every
# other apify_* entry (config/cost_policy.yaml). The caller
# (scripts/run_location_sourcing_cycle.py) gates each call on the tracked
# monthly budget pool and passes a small, deficit-sized max_items -
# paid/overage spend stays structurally impossible.

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.base import RawLead, SourcingResult
from leadgen.sourcing.domain_exclusion import normalize_exclusion_domain

# Same status convention as apify_company_discovery.py / apify_contact_
# discovery.py — 201 (not 200) is run-sync-get-dataset-items' documented
# success code.
_STATUS_BY_CODE = {
    201: ProviderStatus.AVAILABLE,
    401: ProviderStatus.UNAUTHORIZED,
    402: ProviderStatus.QUOTA_EXHAUSTED,
    429: ProviderStatus.QUOTA_EXHAUSTED,
    400: ProviderStatus.INVALID_REQUEST,
    404: ProviderStatus.INVALID_REQUEST,
    422: ProviderStatus.INVALID_REQUEST,
}


def _classify(status_code: int) -> ProviderStatus:
    if status_code in _STATUS_BY_CODE:
        return _STATUS_BY_CODE[status_code]
    if status_code == 408 or 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE


def _clean(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.replace("\xa0", " ").split()).strip()
    return text or None


# Real-captured 2026-09-17 diagnostic row (the Actor's saved-search cursor
# for this exact filter combination has nothing new left to return):
#   {"recordType": "diagnostic", "rowType": "diagnostic",
#    "status": "end_of_saved_search",
#    "summary": "NOT CHARGED: No new leads returned because saved-search
#                 cursor is already at the end.", "totalMatchesInSearch": N,
#    "c - whatToDo": ["Turn ON \"Reset saved progress\"...", ...]}
# It never has an "email" field, so the per-item loop already harmlessly
# drops it as "no usable email"; this constant is only used to DETECT the
# exhausted state so the pass can hop to the next slice.
_DIAGNOSTIC_RECORD_TYPE = "diagnostic"
_END_OF_SAVED_SEARCH_STATUS = "end_of_saved_search"


def _is_end_of_saved_search(item: dict) -> bool:
    return (
        isinstance(item, dict)
        and item.get("recordType") == _DIAGNOSTIC_RECORD_TYPE
        and item.get("status") == _END_OF_SAVED_SEARCH_STATUS
    )


# Confirmed 2026-10-27 from the Actor's published input schema (GET
# /v2/acts/<actor>/builds/default inputSchema): enum ["broad", "phrase",
# "exact"], default "broad".
VALID_KEYWORD_MODES = frozenset({"broad", "phrase", "exact"})


class ApifyRunner:
    """Structural type — leadgen/sourcing/apify_company_discovery.py's
    RealApifyRunner already satisfies this."""

    def run(self, actor_id: str, actor_input: dict, *, max_items: int, max_total_charge_usd: float) -> ApifyRunResult: ...


class KeywordLeadsFinderSource:
    """SourceAdapter (leadgen/sourcing/base.py). One bounded keyword search
    against the pipelinelabs/leads-finder Actor for ONE specialist campaign
    and ONE slice (a single US state, or the whole USA when `state` is
    None)."""

    NAME = "apify_keyword_leads_finder"

    def __init__(
        self,
        runner: ApifyRunner,
        *,
        actor_id: str,
        field_map: dict[str, str],
        company_keyword_includes: list[str],
        company_name_includes: list[str],
        canonical_industry: str,
        campaign_id: str,
        country: str = "United States",
        state: str | None = None,
        title_includes: list[str] | None = None,
        reset_progress: bool = False,
        max_items: int = 10,
        max_total_charge_usd: float = 1.0,
        company_keyword_mode: str | None = None,
        company_domain_excludes: list[str] | None = None,
        seniority_includes: list[str] | None = None,
        function_excludes: list[str] | None = None,
        company_domain_includes: list[str] | None = None,
    ):
        # 2026-11-06: the Actor's companyDomainIncludes (published input schema:
        # "Includes only companies with these website domains", strict match) -
        # search for contacts ONLY at companies already vetted elsewhere (e.g.
        # free Overture discovery + a relevant homepage). None/empty = not sent.
        self.company_domain_includes = sorted(
            {d for d in (normalize_exclusion_domain(v) for v in (company_domain_includes or [])) if d})
        # 2026-10-30 ("business relevance, not job titles"): the Actor's
        # documented seniorityIncludes / functionExcludes (published input
        # schema enums) as an alternative to a fixed title list - any
        # decision-level person, minus irrelevant departments. Sent with
        # roleMatchMode "all" (schema: "any" would OR the role filters into a
        # very large set). None = not sent = previous behaviour.
        self.seniority_includes = list(seniority_includes or [])
        self.function_excludes = list(function_excludes or [])
        # 2026-10-28: the Actor's companyDomainExcludes (published input
        # schema: "Excludes companies with these website domains"). None/
        # empty = not sent = previous behaviour. Lets a caller leave out
        # companies already in the database, which are otherwise returned -
        # and charged per lead - again (76% of keyword results were known).
        self.company_domain_excludes = sorted(
            {d for d in (normalize_exclusion_domain(v) for v in (company_domain_excludes or [])) if d})
        # 2026-10-27: the Actor's companyKeywordMode (published input schema
        # enum: broad | phrase | exact, default broad). None = not sent = the
        # Actor's default, exactly the previous behaviour.
        if company_keyword_mode is not None and company_keyword_mode not in VALID_KEYWORD_MODES:
            raise ValueError(f"companyKeywordMode must be one of {sorted(VALID_KEYWORD_MODES)}, got {company_keyword_mode!r}")
        self.company_keyword_mode = company_keyword_mode
        self.runner = runner
        self.actor_id = actor_id
        self.field_map = field_map
        self.company_keyword_includes = list(company_keyword_includes)
        self.company_name_includes = list(company_name_includes)
        self.canonical_industry = canonical_industry
        self.campaign_id = campaign_id
        self.country = country
        self.state = state
        self.title_includes = list(title_includes or [])
        self.reset_progress = reset_progress
        self.max_items = max(int(max_items), 1)
        self.max_total_charge_usd = max_total_charge_usd
        # How many items the last fetch() actually returned (real leads
        # only - a diagnostic row is not counted).
        self.items_returned = 0
        # True if the last fetch() came back as the Actor's
        # "end_of_saved_search" diagnostic: this slice has nothing new left.
        self.slice_exhausted = False
        # 2026-10-17: the last fetch()'s ProviderStatus (None before any
        # call). Anything other than AVAILABLE means NO search happened (a
        # budget/quota refusal, or a transport/service failure) - callers
        # must never record or report that as an empty search.
        self.last_status: ProviderStatus | None = None
        # 2026-10-29: every company domain the last fetch() returned (all real
        # items, with or without an email) and how many of them were on the
        # exclusion list - > 0 means the Actor did not honour the filter.
        self.returned_domains: set[str] = set()
        self.excluded_domain_hits = 0
        # results at a domain OUTSIDE company_domain_includes (when given) -
        # > 0 means the Actor did not honour the include filter.
        self.outside_include_hits = 0

    def _actor_input(self) -> dict:
        actor_input: dict = {
            "totalResults": self.max_items,
            "companyMatchMode": "any",
            "emailStatusIncludes": ["verified"],
            "personLocationCountryIncludes": [self.country],
        }
        if self.state:
            actor_input["personLocationStateIncludes"] = [self.state]
        if self.title_includes:
            actor_input["personTitleIncludes"] = self.title_includes
        if self.seniority_includes:
            actor_input["seniorityIncludes"] = self.seniority_includes
        if self.function_excludes:
            actor_input["functionExcludes"] = self.function_excludes
        if self.seniority_includes or self.function_excludes:
            actor_input["roleMatchMode"] = "all"
        if self.company_keyword_includes:
            actor_input["companyKeywordIncludes"] = self.company_keyword_includes
            if self.company_keyword_mode:
                actor_input["companyKeywordMode"] = self.company_keyword_mode
        if self.company_name_includes:
            actor_input["companyNameIncludes"] = self.company_name_includes
        if self.company_domain_includes:
            actor_input["companyDomainIncludes"] = self.company_domain_includes
            actor_input["companyDomainMatchMode"] = "strict"
        if self.company_domain_excludes:
            actor_input["companyDomainExcludes"] = self.company_domain_excludes
            # Published input schema: "strict" = exact domain (the default);
            # "contains" would also drop unrelated domains containing the text.
            # Sent explicitly so exact matching never depends on a default.
            actor_input["companyDomainMatchMode"] = "strict"
        if self.reset_progress:
            actor_input["resetProgress"] = True
        return actor_input

    def fetch(self) -> SourcingResult:
        self.slice_exhausted = False
        self.items_returned = 0
        self.returned_domains = set()
        self.excluded_domain_hits = 0
        self.outside_include_hits = 0
        try:
            result = self.runner.run(
                self.actor_id, self._actor_input(),
                max_items=self.max_items, max_total_charge_usd=self.max_total_charge_usd,
            )
        except OSError:
            self.last_status = ProviderStatus.UNAVAILABLE
            return SourcingResult(status=ProviderStatus.UNAVAILABLE, leads=[])

        status = _classify(result.status_code)
        self.last_status = status
        if status != ProviderStatus.AVAILABLE:
            return SourcingResult(status=status, leads=[])

        items = result.items or []
        self.slice_exhausted = bool(items) and all(_is_end_of_saved_search(it) for it in items)

        first_key = self.field_map.get("first_name")
        last_key = self.field_map.get("last_name")
        title_key = self.field_map.get("job_title")
        email_key = self.field_map.get("email")
        company_key = self.field_map.get("company_name")
        domain_key = self.field_map.get("company_domain")
        source_id_key = self.field_map.get("source_record_id")

        excluded = set(self.company_domain_excludes)
        included = set(self.company_domain_includes)
        leads: list[RawLead] = []
        for item in items:
            if not isinstance(item, dict) or item.get("error"):
                continue  # a real non-lead payload (plan/error row) - never fabricated
            if item.get("recordType") == _DIAGNOSTIC_RECORD_TYPE:
                continue  # the Actor's own diagnostic row - never a lead
            self.items_returned += 1
            domain = normalize_exclusion_domain(item.get(domain_key)) if domain_key else None
            if domain:
                self.returned_domains.add(domain)
                if domain in excluded:
                    self.excluded_domain_hits += 1
                if included and domain not in included:
                    self.outside_include_hits += 1
            email = _clean(item.get(email_key)) if email_key else None
            if not email:
                continue  # nothing usable - never fabricated
            leads.append(RawLead(
                source=self.NAME,
                source_record_id=_clean(item.get(source_id_key)) if source_id_key else email,
                first_name=_clean(item.get(first_key)) if first_key else None,
                last_name=_clean(item.get(last_key)) if last_key else None,
                email=email,
                company_name=_clean(item.get(company_key)) if company_key else None,
                company_domain=_clean(item.get(domain_key)) if domain_key else None,
                # Evidence-based: the keyword/name filter IS this industry.
                industry=self.canonical_industry,
                country=self.country,
                job_title=_clean(item.get(title_key)) if title_key else None,
                # NO email_verification_* - the Actor's own emailStatus
                # ("verified"/"deliverable") is NOT this project's VERIFIED
                # state; every email goes through the verification chain.
                raw_payload={
                    "keyword_leads_finder_campaign": self.campaign_id,
                    "keyword_leads_finder_state": self.state,
                    "actor_email_status": item.get("emailStatus"),
                },
            ))
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=leads)
