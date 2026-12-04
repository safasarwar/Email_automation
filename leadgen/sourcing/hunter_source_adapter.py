# The actual integration point with leadgen/pipeline.py: composes company
# discovery -> contact discovery -> email discovery into RawLead objects,
# implementing leadgen/sourcing/base.py's SourceAdapter protocol exactly —
# so this can be passed straight into run_pipeline(source_adapters=[...])
# with ZERO further pipeline.py changes beyond the RawLead pass-through
# fields already added for this purpose.
#
# Confirmed composed flow (CLAUDE.md, this conversation):
#   Hunter Discover (company_discovery)
#     -> for each company: contact_discovery, providers tried in order
#        (HunterDomainSearchProvider PRIMARY - contact+email+verification
#        in one call; a free/local provider e.g. WebsiteTeamPageProvider
#        as fallback - name only, no email)
#     -> if the chosen contact has no email yet (only possible via the
#        free fallback), email_discovery.find_email_for_contact() tries
#        Email Finder as the confirmed SECONDARY/fallback step
#     -> contact_candidate_to_raw_lead() produces the RawLead the rest of
#        the pipeline already knows how to process unchanged
#
# NOT wired to run automatically anywhere — must be explicitly constructed
# and passed to run_pipeline() by whoever performs a real execution. No
# real Hunter call happens merely by importing or constructing this class.

from __future__ import annotations

import dataclasses
import sqlite3
from dataclasses import dataclass

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.base import RawLead, SourcingResult
from leadgen.sourcing.company_discovery import CompanyDiscoveryProvider, DomainResolutionProvider, discover_companies
from leadgen.sourcing.contact_discovery import (
    ContactDiscoveryProvider,
    TitleTierLists,
    contact_candidate_to_raw_lead,
    discover_contact,
)
from leadgen.sourcing.email_discovery import EmailFinderProvider, find_email_for_contact


@dataclass(frozen=True)
class HunterSourceAdapterConfig:
    company_discovery_provider_name: str
    company_discovery_provider: CompanyDiscoveryProvider
    contact_discovery_providers: list[tuple[str, ContactDiscoveryProvider]]
    email_finder_provider_name: str
    email_finder_provider: EmailFinderProvider
    tiers: TitleTierLists
    cost_policy: CostPolicyConfig
    # 2026-09-16 addition: a company discovered with no domain (e.g. from a
    # government business-registry source — see leadgen/sourcing/
    # la_open_data_company_discovery.py) cannot go through contact discovery
    # as-is (Hunter Domain Search and the website-scraper fallback both
    # require a real domain to search against). This optional resolver gets
    # ONE evidence-backed chance to supply one before the company is skipped
    # — never invented here, never a guess. None (the default) means no
    # resolver is configured; every company with no domain is then safely
    # skipped and recorded (see fetch() below).
    domain_resolution_provider: DomainResolutionProvider | None = None


class HunterSourceAdapter:
    def __init__(self, conn: sqlite3.Connection, config: HunterSourceAdapterConfig, *, run_id: str | None = None):
        self.conn = conn
        self.config = config
        self.run_id = run_id

    def fetch(self) -> SourcingResult:
        companies = discover_companies(
            self.conn,
            self.config.company_discovery_provider_name,
            self.config.company_discovery_provider,
            self.config.cost_policy,
            run_id=self.run_id,
        )

        # 2026-10-28: companies that already have a domain first (stable
        # order otherwise). A domain-less one needs a paid name lookup before
        # contact discovery, and only 10 of 41 such lookups ever found a
        # domain - so the run's capped calls go to the likelier leads first.
        companies = sorted(companies, key=lambda c: c.domain is None)

        raw_leads: list[RawLead] = []
        for company in companies:
            if company.domain is None:
                resolved = None
                if self.config.domain_resolution_provider is not None:
                    resolved = self.config.domain_resolution_provider.resolve(company)
                if resolved is None:
                    errors_module.record_error(
                        self.conn, stage="company_discovery", error_type="no_domain_available",
                        provider=company.source, run_id=self.run_id, retryable=False,
                        message=f"{company.name!r} has no domain and none could be safely resolved - "
                                "skipped rather than guessed",
                    )
                    continue
                company = dataclasses.replace(company, domain=resolved)

            contact = discover_contact(
                self.conn, company.name, company.domain,
                self.config.contact_discovery_providers, self.config.tiers, self.config.cost_policy,
                run_id=self.run_id,
            )
            if contact is None:
                continue  # no relevant person found via any configured method - skip this company

            contact = find_email_for_contact(
                self.conn, contact,
                self.config.email_finder_provider_name, self.config.email_finder_provider,
                self.config.cost_policy, run_id=self.run_id,
            )

            raw_lead = contact_candidate_to_raw_lead(contact, source_record_id=company.domain)
            # ContactCandidate/ContactDiscoveryProvider carry no geography
            # or industry concept (contact discovery operates per-company,
            # agnostic of how that company was found) — both come from
            # company discovery's own search filter, stamped on here
            # rather than threaded through every intermediate protocol.
            replacements = {}
            if company.country:
                replacements["country"] = company.country
            if company.industry:
                replacements["industry"] = company.industry
            if replacements:
                raw_lead = dataclasses.replace(raw_lead, **replacements)
            raw_leads.append(raw_lead)

        # Company discovery having found nothing, or every company yielding
        # no contact, is a legitimate empty result, not a failure — the
        # underlying providers already recorded any real errors themselves.
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=raw_leads)
