"""READ-ONLY live sanity check (2026-09-18) of the redesigned keyword query
shape (state slice + buyer-title filter) using the real adapter and the real
actor, 5 leads for camp-08/California. No pipeline run, no DB write. Shows
the returned people so the title/state filters can be eyeballed.

Run: python scripts/run_diagnostic_slice_live_check_20260918.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import yaml  # noqa: E402

from leadgen import config as leadgen_config  # noqa: E402
import scripts.run_location_sourcing_cycle as wiring  # noqa: E402
from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport  # noqa: E402
from leadgen.sourcing.apify_company_discovery import RealApifyRunner  # noqa: E402
from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource  # noqa: E402

_, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
camp = next(c for c in campaigns if c.campaign_id == "camp-08")
kw = camp.leadsfinder_keywords
with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
    actor_id = yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]["actor_id"]

runner = RealApifyRunner(ApifyClient(leadgen_config.apify_api_token(), RequestsHttpTransport()))
src = KeywordLeadsFinderSource(
    runner, actor_id=actor_id, field_map=wiring._KEYWORD_LEADS_FINDER_FIELD_MAP,
    company_keyword_includes=kw.company_keyword_includes, company_name_includes=kw.company_name_includes,
    canonical_industry=kw.stamp_industry, campaign_id="camp-08", state="California",
    title_includes=wiring._campaign_buyer_titles(camp), max_items=5,
)
result = src.fetch()
print(f"status={result.status.value} slice_exhausted={src.slice_exhausted} items_returned={src.items_returned}")
for lead in result.leads:
    print(f"  {lead.company_name!r:36} | {lead.job_title!r:40} | {lead.email}")
