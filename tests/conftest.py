"""Suite-wide safety (2026-10-30): no test may reach a real company website.

The pipeline now gathers homepage evidence for keyword-sourced leads before
routing (leadgen/verification/business_evidence.py). Any test that routes such
a lead would otherwise send real HTTP requests to whatever domain its fixture
uses. The one real transport is replaced by one that fails like an
unreachable site - so the evidence is "unconfirmed" and the lead is never
qualified on it. A test that needs evidence injects its own fetcher."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_real_homepage_requests(monkeypatch):
    from leadgen.verification import homepage_evidence

    def _offline(self, url):
        raise OSError(f"network disabled in tests: {url}")

    monkeypatch.setattr(homepage_evidence.RequestsHomepageTransport, "get", _offline)
