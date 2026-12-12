"""Run the retention purge once (also what a scheduled task runs).

    python scripts/retention.py --dry-run     # count what would go, delete nothing
    python scripts/retention.py               # delete, using P1_RETENTION_DAYS

P1_DB_PATH picks the database (default data/p1_live.db); P1_CACHE_DIR the model-response cache
(default data/cache/llm). The period is the one set in DEB, else P1_RETENTION_DAYS; with neither,
nothing is deleted.

Exit codes: 0 done (or retention not configured), 1 failed, 2 bad configuration.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packages" / "spine" / "src"))


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    from p1.storage.retention import DEFAULT_CACHE_DIR, RetentionConfigError, purge_expired
    from p1.storage.retention_policy import effective_days

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="count only; delete nothing")
    args = parser.parse_args(argv)

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    db_path = os.environ.get("P1_DB_PATH", "data/p1_live.db")
    try:
        days = effective_days(db_path)
    except RetentionConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if days is None:
        print("No retention period is set (in DEB, or P1_RETENTION_DAYS); nothing to do. The period is the data owner's decision.")
        return 0
    try:
        purge_expired(
            days,
            db_path=db_path,
            cache_dir=os.environ.get("P1_CACHE_DIR", str(DEFAULT_CACHE_DIR)),
            dry_run=args.dry_run,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"retention failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
