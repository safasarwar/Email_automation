"""ReachInbox -> internal suppression feedback sync (client-authorized
2026-11-16). Read-only towards ReachInbox; only ADDS internal suppression.
See leadgen/suppression/reachinbox_feedback.py for the policy.

  # from the Blocklist page's CSV export (or a copied table), dry run first:
  python scripts/run_reachinbox_feedback_sync.py --blocklist-file data/reachinbox/blocklist.csv
  python scripts/run_reachinbox_feedback_sync.py --blocklist-file data/reachinbox/blocklist.csv --apply

  # via the API - only once a human has unlocked it (LOCKED on the Starter
  # plan as of 2026-11-16) and put REACHINBOX_API_KEY in .env:
  python scripts/run_reachinbox_feedback_sync.py --api --apply

Never sends email, never changes a campaign, never removes a suppression.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.suppression.reachinbox_feedback import (  # noqa: E402
    ReachInboxReadOnlyClient, apply_events, parse_blocklist_export,
)

DB = REPO_ROOT / "data" / "leadgen.db"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--blocklist-file", type=Path)
    src.add_argument("--api", action="store_true")
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--db", type=Path, default=DB)
    args = parser.parse_args(argv)

    if args.api:
        from dotenv import load_dotenv

        load_dotenv(REPO_ROOT / ".env")
        key = os.environ.get("REACHINBOX_API_KEY", "")
        if not key:
            print("STOP: REACHINBOX_API_KEY not set (the ReachInbox API is locked on the current plan). "
                  "Use --blocklist-file with the Blocklist page's CSV export instead.")
            return 2
        events = ReachInboxReadOnlyClient(key).blocklist_events()
    else:
        if not args.blocklist_file.exists():
            print(f"STOP: {args.blocklist_file} not found")
            return 2
        events = parse_blocklist_export(args.blocklist_file.read_text(encoding="utf-8-sig"))
        if not events:
            print("STOP: no email or domain rows recognised in the file - nothing applied")
            return 2

    conn = connect(args.db)
    init_db(conn)
    result = apply_events(conn, events, apply=args.apply)
    print(json.dumps({"applied": args.apply, **asdict(result)}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
