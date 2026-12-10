#!/usr/bin/env python3
"""Write the facts DEB's data-readiness panel counts (PL-15): every Jira issue's owner, estimate, remaining work, resolution date and last change, and the time logged by
person and day. Reads Jira only; writes one file in this folder (default data/readiness.db) and posts nothing.

  uv run python scripts/export_readiness.py                      # the Jira in data/live/projects/jira-activity.yaml, every issue type, 28 days of time
  uv run python scripts/export_readiness.py --days 14 --kind Task --kind Bug

Needs JIRA_EMAIL and JIRA_API_TOKEN (read-only) in .env; the site and timezone come from the project file. A run that cannot read Jira writes nothing and leaves the
last file where it was. Prints counts only: no name and no title.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

from worklog.config import ConfigError, load_project_config
from worklog.readiness_export import (
    DEFAULT_KINDS,
    DEFAULT_WINDOW_DAYS,
    JiraReadinessReader,
    write_readiness_database,
)
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import SourceError
from worklog.wiring import build_activity_reader

DEFAULT_CONFIG = _REPO_ROOT / "data" / "live" / "projects" / "jira-activity.yaml"
DEFAULT_OUT = _REPO_ROOT / "data" / "readiness.db"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the issue facts DEB's data-readiness panel counts (read-only).")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="the project file that names the Jira site and timezone")
    parser.add_argument("--days", type=int, default=DEFAULT_WINDOW_DAYS, help=f"how many days of time logged to write, ending today (default {DEFAULT_WINDOW_DAYS})")
    parser.add_argument("--kind", action="append", default=[], metavar="TYPE", help=f"only this issue type (repeat for several); default: {' and '.join(DEFAULT_KINDS) or 'every type'}")
    parser.add_argument("--all-kinds", action="store_true", help="every issue type")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="where to write the file (default: data/readiness.db)")
    args = parser.parse_args(argv)
    if not 7 <= args.days <= 120:
        print("--days must be between 7 and 120")
        return 2
    if args.all_kinds and args.kind:
        print("--all-kinds and --kind cannot be used together")
        return 2
    kinds = () if args.all_kinds else (tuple(args.kind) or DEFAULT_KINDS)

    load_dotenv(_REPO_ROOT / ".env")
    try:
        settings = load_project_config(args.config).jira
    except (ConfigError, OSError) as exc:
        print(f"the project file could not be read: {exc}")
        return 2
    if settings is None:
        print("the project file has no jira section")
        return 2
    try:
        reader = JiraReadinessReader.of(build_activity_reader(settings, EnvSecretProvider()))
    except MissingSecretError as exc:
        print(exc)
        return 2
    try:
        data = reader.read_readiness(now=datetime.now(timezone.utc), window_days=args.days, kinds=kinds)
    except SourceError as exc:
        print(f"FAILED, nothing written (the last file, if any, is unchanged): {exc}")
        return 1
    write_readiness_database(Path(args.out), data)
    projects = sorted({i.project for i in data.items})
    print(f"Wrote {len(data.items)} issues ({', '.join(kinds) or 'every type'}) in {len(projects)} project(s) and {len(data.effort)} days of time, as of {data.exported_at:%Y-%m-%d %H:%M} UTC, to {args.out}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
