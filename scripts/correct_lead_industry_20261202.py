"""Client-approved 2026-12-02 industry correction for website-reviewed leads.

The Kind Pen (thekindpen.com) was stamped "Tobacco & Smoking" by the data
provider, but its own website shows it is a vaporizer brand, so the client
approved correcting it to "Vape & E-Cigarette" (camp-05's industry).

Only the canonical leads.industry value changes; the provider's original
value stays in lead_sources (raw payload) for audit. Idempotent: a lead
already carrying the new value is skipped. Default is a dry run; --apply writes.

Usage: .venv/Scripts/python.exe scripts/correct_lead_industry_20261202.py [--apply]
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

# (lead_id, expected domain, expected current industry, new industry, reason)
CORRECTIONS = [
    ("cdbb379130e54de38ffb1d4b41f0718a", "thekindpen.com", "Tobacco & Smoking", "Vape & E-Cigarette",
     "website (thekindpen.com) shows an own-brand vaporizer company; client approved 2026-12-02"),
    # 2026-12-04: skincare brands stamped "Toys & Games"; client counts skincare as camp-08 body care
    # (decision 2026-12-02) and approved moving these to camp-08's industry.
    ("d37c4c600eff4344ac260b094aa6b812", "bioelements.com", "Toys & Games", "Soap & Bath",
     "website (bioelements.com) shows its own professional skin care line; client approved 2026-12-04"),
    ("b5f67bb7d867447cae9ab162bdbef421", "seacretspa.com", "Toys & Games", "Soap & Bath",
     "website (seacretspa.com) shows its own Dead Sea skin care/cosmetics; client approved 2026-12-04"),
    # 2026-12-08: European Wax Center stamped "Candles & Home Fragrance"; client approved its own skincare
    # line for camp-08 and approved moving this verified lead (Amy Mikes) to camp-08's industry.
    ("c8da4071738d416a8ce571322b6355cf", "waxcenter.com", "Candles & Home Fragrance", "Soap & Bath",
     "website (waxcenter.com) shows its own skin care product line; client approved 2026-12-08"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    for lead_id, domain, old, new, reason in CORRECTIONS:
        lead = repository.get_lead(conn, lead_id)
        if lead is None or (lead.company_domain or "").lower() != domain:
            print(f"FATAL: {lead_id} not found or domain mismatch - nothing changed")
            return 2
        if lead.industry == new:
            print(f"skip {domain}: already {new!r}")
            continue
        if lead.industry != old:
            print(f"FATAL: {domain} industry is {lead.industry!r}, expected {old!r} - nothing changed")
            return 2
        print(f"{'APPLY' if args.apply else 'DRY RUN'} {domain}: {old!r} -> {new!r} ({reason})")
        if args.apply:
            repository.update_lead(conn, replace(lead, industry=new, updated_at=now_iso()))
    if args.apply:
        conn.commit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
