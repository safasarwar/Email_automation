# Common raw-Lead shape and the adapter interface every source implements
# (CLAUDE.md §9). Every adapter normalizes into this same shape and reports
# through leadgen/common/provider_status.py — the pipeline must run with
# provider A only, provider B only, scraping only, or any combination; one
# source failing must not crash the rest. Raw results are written to
# LeadSource (leadgen/storage/models.py) for provenance before normalization
# runs.
#
# No real provider adapter (Apollo, scraping) lives here yet — only the
# shape every future one must produce, so leadgen/pipeline.py can already
# be wired against it and tested with a fake adapter.

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from leadgen.common.provider_status import ProviderStatus


@dataclass(frozen=True)
class RawLead:
    """Whatever a source adapter could determine about one lead, before any
    normalization. Fields are intentionally untrusted/unnormalized — casing,
    whitespace, formatting are normalization.py's job, not the adapter's.

    email_verification_* are optional pass-through fields for the rare
    source that verifies the email as an inherent part of discovering it
    (Hunter Domain Search / Email Finder both do — see
    leadgen/sourcing/contact_discovery.py's ContactCandidate). Values here
    must already be normalized (leadgen/verification/status.py
    VerificationStatus values, mapped by the adapter itself), never a
    provider's raw status string. leadgen/pipeline.py copies these onto the
    new Lead so email_verify.py's existing freshness check can correctly
    skip a redundant verification call — or force a real one if this
    pre-supplied result is already stale. Left None by every adapter that
    doesn't verify anything itself (i.e. every adapter before this one)."""

    source: str
    source_record_id: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    company_name: str | None = None
    company_domain: str | None = None
    industry: str | None = None
    company_size: int | None = None
    country: str | None = None
    job_title: str | None = None
    email_verification_status: str | None = None
    email_verification_provider: str | None = None
    email_verified_at: str | None = None
    email_verification_reason: str | None = None
    email_verification_request_id: str | None = None
    raw_payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SourcingResult:
    status: ProviderStatus
    leads: list[RawLead] = field(default_factory=list)


class SourceAdapter(Protocol):
    def fetch(self) -> SourcingResult: ...


@dataclass(frozen=True)
class LocationSourcingPlan:
    """What one geographic sourcing cycle will actually do, and what it
    deliberately will NOT do (2026-09-03 "remove the unsafe location-only
    fallback" requirement).

    `adapters` are the searches that will run — for industry-scoped
    campaign sourcing, exactly one per unique canonical industry that has a
    confirmed provider taxonomy mapping. An EMPTY list is a legitimate,
    explicit outcome meaning "nothing can be sourced safely at this
    location right now" — it must never be silently replaced with a
    broader (e.g. location-only) search, because a company discovered
    without an attributable industry cannot be honestly routed to
    industry-scoped campaigns.

    `sourced_scopes` / `skipped_scopes` are the canonical industry labels
    behind those two outcomes, carried so the orchestrator can record both
    explicitly (CLAUDE.md §7: no silent failures — a scope that could not
    be searched is reported, not dropped)."""

    adapters: list[SourceAdapter] = field(default_factory=list)
    sourced_scopes: list[str] = field(default_factory=list)
    skipped_scopes: list[str] = field(default_factory=list)
