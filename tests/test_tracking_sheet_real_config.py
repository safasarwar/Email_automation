"""Real tests for the 2026-09-08 real tracking-sheet configuration
(config/location_coverage.yaml's tracking_google_sheet_id, now set to the
client's real, confirmed spreadsheet ID). No real Google Sheets/Hunter/
Abstract call anywhere in this file — read-only validation against the
REAL Sheet was performed separately (scripts/
run_real_tracking_sheet_validation_20260908.py) and is reported in the
conversation's task report, not re-run here.
"""

from __future__ import annotations

from pathlib import Path

from leadgen.campaigns.loader import load_campaigns, load_location_coverage_config
from leadgen.export.location_tracking_sheet import TRACKING_SHEET_HEADERS

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def test_real_tracking_sheet_id_loads_from_config():
    config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
    assert config.tracking_google_sheet_id == "1ECNpi5T3P__eXkFA3zs1Bg6uFzSprCekuEkYEunQyIg"
    assert config.tracking_sheet_tab == "Coverage"


def test_tracking_sheet_id_does_not_collide_with_any_campaign_sheet():
    """§25/§27: the tracking sheet must remain genuinely separate from all
    8 campaign lead sheets — SQLite/coverage tracking and campaign export
    are two different destinations for two different purposes."""
    location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")

    campaign_sheet_ids = {c.google_sheet_id for c in campaigns if c.google_sheet_id}
    assert location_config.tracking_google_sheet_id not in campaign_sheet_ids


def test_all_8_campaigns_still_have_a_real_configured_sheet_id():
    """§27: existing campaign Sheet configuration is unaffected by adding
    the tracking sheet ID."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    assert len(campaigns) == 8
    for campaign in campaigns:
        assert campaign.google_sheet_id, f"{campaign.campaign_id} lost its google_sheet_id"


def test_california_still_the_starting_state_los_angeles_still_first():
    """§8/§29: geography unchanged by THIS task (the tracking sheet
    config/wiring). 2026-09-08 'USA-wide campaign-demand-driven sourcing'
    task separately, deliberately expanded real geographic coverage beyond
    Los Angeles-only (the confirmed business requirement) — California
    stays the starting state and Los Angeles stays the first city (its own
    progress/history preserved), but more real US cities/states are now
    configured after it. See tests/test_config_loader.py's test_load_
    location_coverage_config_from_real_file for that real assertion."""
    config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
    assert config.starting_state == "CA"
    assert config.states[0].state == "CA"
    assert config.states[0].cities[0] == "Los Angeles"


def test_tracking_headers_still_expose_every_required_field():
    """§7: the tracking view exposes exactly the fields requested."""
    assert TRACKING_SHEET_HEADERS == [
        "country", "state", "city_or_area", "coverage_status",
        "first_processed_at", "last_processed_at", "businesses_discovered",
        "canonical_leads_created", "duplicates", "suppressed", "unmatched",
        "exportable", "last_run_id", "notes", "synced_at",
    ]


def test_location_tracking_sheet_module_never_reads_the_tracking_sheet_back():
    """§26: SQLite remains the sole source of truth — the exporter is
    write-only (append), never a read path that could compete with SQLite."""
    import inspect

    from leadgen.export import location_tracking_sheet as module

    source = inspect.getsource(module)
    assert "def read" not in source
    assert ".get_all_records" not in source
    assert ".row_values" not in source
