#!/usr/bin/env python3
"""Check that this machine can read Azure DevOps work item history the way the V2 connector needs, and print only counts. Reads, never writes.

Needs AZURE_DEVOPS_ORG_URL (for example https://dev.azure.com/yourorg) and AZURE_DEVOPS_PAT in .env. The token needs read access to Work Items.
Prints no token, no name and no work item title. Each line says what the connector found, so a wrong assumption shows up here first.

  uv run python scripts/worklog_check_azure_devops.py --project "Your Project" --timezone Asia/Colombo --days 14
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

load_dotenv(_REPO_ROOT / ".env")

from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import (
    AzureDevOpsSettings,
    SourceError,
    build_azure_devops_source,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check read access to Azure DevOps work item history; prints counts only.")
    parser.add_argument("--project", required=True, help="the project name, exactly as Azure DevOps shows it")
    parser.add_argument("--timezone", default="Asia/Colombo")
    parser.add_argument("--days", type=int, default=14, help="how many days back to read")
    parser.add_argument("--area-path", default=None, help="limit to work items under this area path")
    parser.add_argument("--auth", choices=["pat", "bearer"], default="pat")
    args = parser.parse_args(argv)

    org_url = os.environ.get("AZURE_DEVOPS_ORG_URL", "").strip()
    if not org_url:
        print("AZURE_DEVOPS_ORG_URL is not set (put it in .env, for example https://dev.azure.com/yourorg).")
        return 2
    settings = AzureDevOpsSettings(organization_url=org_url, project=args.project, timezone=args.timezone, area_path=args.area_path, auth_mode=args.auth)
    try:
        source = build_azure_devops_source(settings, EnvSecretProvider())
    except MissingSecretError as exc:
        print(exc)
        return 2

    last_day = date.today()  # noqa: DTZ011 -- a check run by hand on the operator's own clock
    first_day = last_day - timedelta(days=args.days)
    print(f"Reading Completed Work changes in {args.project} from {first_day} to {last_day}.")
    try:
        result = source.read("check", first_day, last_day)
    except SourceError as exc:
        print(f"FAILED: {exc}")
        return 1

    editors = {e.identity for e in result.entries}
    days = {e.work_date for e in result.entries}
    print(f"OK: found {len(result.entries)} edit(s) that added Completed Work, by {len(editors)} editor(s), over {len(days)} day(s).")
    print(f"Edits not counted, each shown in a report as unreadable: {len(result.problems)}.")
    for kind in ("reduced", "cannot say which days", "time of this edit", "history cannot be read", "no editor"):
        count = sum(1 for p in result.problems if kind in p.reason)
        if count:
            print(f"  - {count} x '{kind}'")
    if not result.entries:
        print("Nothing came back. If you expected hours: check the project name, the token's Work Items read access, and whether")
        print("people record time in Completed Work at all, or in a time-tracking extension (then use that instead).")
    print("Reminder: this time is DERIVED from edits. The person is whoever edited the field, and the day is the day of the edit.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
