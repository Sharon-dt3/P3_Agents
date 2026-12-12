"""Show or change how long message text is kept, for DEB.

DEB runs this in P1's folder and reads the single JSON line it prints, so the console never opens P1's
database. `save` writes one audit row (who, what, when); the runners' daily job does the deleting.

Usage:
    uv run python scripts/retention_cli.py --db-path data/p1_live.db show
    uv run python scripts/retention_cli.py --db-path data/p1_live.db preview --days=60
    uv run python scripts/retention_cli.py --db-path data/p1_live.db save --days=60 --updated-by <who>

`--days` is a number of days, or `off`. `preview` counts what that period would delete and deletes
nothing. Exit 0 when it did what was asked, 1 when it refused.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packages" / "spine" / "src"))

from p1.storage.db import DEFAULT_DB_PATH
from p1.storage.retention import DEFAULT_CACHE_DIR, RetentionConfigError, purge_expired
from p1.storage.retention_policy import MAX_RETENTION_DAYS, MIN_RETENTION_DAYS, current_setting, save_setting, validate_days


def _say(**fields: object) -> None:
    print(json.dumps(fields))


def _days(text: str) -> int | None:
    """The period asked for: a whole number of days, or None for off. Raises RetentionConfigError otherwise."""
    if text.strip().lower() == "off":
        return None
    try:
        return int(text)
    except ValueError:
        raise RetentionConfigError("Give a whole number of days, or off.") from None


def _shown(db_path: str, cache_dir: str) -> dict[str, object]:
    setting = current_setting(db_path)
    return {
        "days": None if setting is None else setting.days,
        "set": setting is not None,
        "set_by": None if setting is None else setting.set_by,
        "set_at": None if setting is None else setting.set_at,
        "min_days": MIN_RETENTION_DAYS,
        "max_days": MAX_RETENTION_DAYS,
        "now_deletable": _preview(None if setting is None else setting.days, db_path, cache_dir),
    }


def _preview(days: int | None, db_path: str, cache_dir: str) -> dict[str, int] | None:
    if days is None:
        return None
    result = purge_expired(days, db_path=db_path, cache_dir=cache_dir, dry_run=True)
    return {"messages": result.messages, "labels": result.classifications, "cached_responses": result.cache_files}


def cmd_show(args: argparse.Namespace) -> int:
    _say(ok=True, retention=_shown(args.db_path, args.cache_dir))
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    try:
        days = _days(args.days)
        validate_days(days)
    except RetentionConfigError as problem:
        _say(ok=False, said=str(problem))
        return 1
    _say(ok=True, preview=_preview(days, args.db_path, args.cache_dir), days=days)
    return 0


def cmd_save(args: argparse.Namespace) -> int:
    try:
        days = _days(args.days)
        before = current_setting(args.db_path)
        if before is not None and before.days == days:
            _say(ok=True, changed=False, said="Nothing to change: that is already the setting.", retention=_shown(args.db_path, args.cache_dir))
            return 0
        save_setting(days, args.updated_by, args.db_path)
    except RetentionConfigError as problem:
        _say(ok=False, said=str(problem))
        return 1
    said = "Deletion is off." if days is None else f"Messages are kept for {days} days; older ones are deleted each night."
    _say(ok=True, changed=True, said=said, retention=_shown(args.db_path, args.cache_dir))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db-path", default=str(DEFAULT_DB_PATH), help=f"default: {DEFAULT_DB_PATH}")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR), help=f"default: {DEFAULT_CACHE_DIR}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show", help="Print the current setting").set_defaults(run=cmd_show)
    preview = sub.add_parser("preview", help="Count what a period would delete; delete nothing")
    preview.add_argument("--days", required=True)
    preview.set_defaults(run=cmd_preview)
    save = sub.add_parser("save", help="Change the period (a number of days, or off)")
    save.add_argument("--days", required=True)
    save.add_argument("--updated-by", required=True, help="who made the change, for the audit row")
    save.set_defaults(run=cmd_save)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
