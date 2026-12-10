#!/usr/bin/env python3
"""Write the facts DEB's data-readiness panel counts (PL-15): every work item's owner, estimate, remaining work, closed date and last change, and the time recorded by
person and day. Reads Azure DevOps only; writes one file in this folder (default data/readiness.db) and posts nothing.

  uv run python scripts/export_readiness.py                      # the projects in config/projects/azure-devops-activity.yaml, Task and Bug items, 28 days of time
  uv run python scripts/export_readiness.py --days 14 --kind Task --kind "User Story"
  uv run python scripts/export_readiness.py --all-kinds          # every work item type, Epics and User Stories too

Needs AZURE_DEVOPS_PAT (read-only) in .env; the organisation, projects and timezone come from the project file. A run that cannot read Azure DevOps writes
nothing and leaves the last file where it was. Prints counts only: no name and no title.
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
from worklog.http import HttpClient
from worklog.readiness_export import (
    DEFAULT_KINDS,
    DEFAULT_WINDOW_DAYS,
    AzureDevOpsReadinessReader,
    write_readiness_database,
)
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import SourceError

DEFAULT_CONFIG = _REPO_ROOT / "config" / "projects" / "azure-devops-activity.yaml"
DEFAULT_OUT = _REPO_ROOT / "data" / "readiness.db"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the work-item facts DEB's data-readiness panel counts (read-only).")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="the project file that names the organisation, projects and timezone")
    parser.add_argument("--days", type=int, default=DEFAULT_WINDOW_DAYS, help=f"how many days of time recorded to write, ending today (default {DEFAULT_WINDOW_DAYS})")
    parser.add_argument("--kind", action="append", default=[], metavar="TYPE", help=f"only this work item type (repeat for several); default: {' and '.join(DEFAULT_KINDS)}")
    parser.add_argument("--all-kinds", action="store_true", help="every work item type, including those that carry no estimate or owner in Azure DevOps (Epic, Feature, User Story)")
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
        settings = load_project_config(args.config).azure_devops
    except (ConfigError, OSError) as exc:
        print(f"the project file could not be read: {exc}")
        return 2
    if settings is None:
        print("the project file has no azure_devops section")
        return 2
    try:
        client = HttpClient(settings.organization_url, auth=("", EnvSecretProvider().get(settings.token_secret)))
    except MissingSecretError as exc:
        print(exc)
        return 2
    try:
        data = AzureDevOpsReadinessReader(client, settings).read_readiness(now=datetime.now(timezone.utc), window_days=args.days, kinds=kinds)
    except SourceError as exc:
        print(f"FAILED, nothing written (the last file, if any, is unchanged): {exc}")
        return 1
    write_readiness_database(Path(args.out), data)
    projects = sorted({i.project for i in data.items})
    print(f"Wrote {len(data.items)} work items ({', '.join(kinds) or 'every type'}) in {len(projects)} project(s) and {len(data.effort)} days of time, as of {data.exported_at:%Y-%m-%d %H:%M} UTC, to {args.out}.")
    for problem in data.problems:
        print(f"  not complete: {problem}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
