#!/usr/bin/env python
"""Preview old public vacancies and usage rows. No changes without --apply."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.store.retention import JOB_DAYS, USAGE_DAYS, retain


def main() -> int:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description=f"Unreferenced expired public jobs over {JOB_DAYS} days old and settled usage over {USAGE_DAYS} days old."
    )
    parser.add_argument("--apply", action="store_true", help="Delete across all accounts. Back up first and stop web and worker.")
    args = parser.parse_args()
    try:
        counts = retain(apply=args.apply)
    except RuntimeError as exc:
        parser.exit(1, f"Retention refused. {exc}\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, "Retention refused. Check database availability, schema and file permissions.\n")
    print(json.dumps({"mode": "applied" if args.apply else "preview", **counts}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
