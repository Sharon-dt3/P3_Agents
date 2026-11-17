#!/usr/bin/env python3
"""A read-only summary of everything that happened in Azure DevOps over a period, today included. Prints it and saves it. Writes nothing to Azure DevOps and posts nothing.

  uv run python scripts/azure_devops_activity_report.py                       # this week so far, Monday to today
  uv run python scripts/azure_devops_activity_report.py --today               # today only
  uv run python scripts/azure_devops_activity_report.py --from 2026-10-01 --to 2026-10-22
  uv run python scripts/azure_devops_activity_report.py --project "Proj A" --project "Proj B"

Needs AZURE_DEVOPS_ORG_URL (like https://dev.azure.com/dt3) and AZURE_DEVOPS_PAT in .env. The token needs Work Items: Read, and Project and Team: Read when no --project is
given (to list the projects). Run against the real proof-of-concept organisation on 2026-11-16 and 2026-11-17: see the status note in src/worklog/azure_devops_activity.py. The report names real
people, so it is saved under data/ (git-ignored).
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

from worklog.azure_devops_activity import AzureDevOpsActivityReader
from worklog.http import HttpClient
from worklog.jira_activity import render_activity
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import AzureDevOpsSettings, SourceError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarise what happened in Azure DevOps over a period (read-only).")
    parser.add_argument("--from", dest="first", help="first day, like 2026-10-19 (default: this week's Monday)")
    parser.add_argument("--to", dest="last", help="last day (default: today)")
    parser.add_argument("--today", action="store_true", help="today only")
    parser.add_argument("--project", action="append", default=[], metavar="NAME", help="limit to this project (repeat for several); default: every project the token can see")
    parser.add_argument("--timezone", default="Asia/Colombo")
    parser.add_argument("--out", help="where to save the report (default: data/live/reports/azure_devops_activity_<last day>.md)")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo(args.timezone)).date()
    try:
        last_day = date.fromisoformat(args.last) if args.last else today
        first_day = today if args.today else (date.fromisoformat(args.first) if args.first else last_day - timedelta(days=last_day.weekday()))
    except ValueError as exc:
        print(f"dates must look like 2026-10-19: {exc}")
        return 2
    if first_day > last_day:
        print("--from is after --to")
        return 2
    organization_url = os.environ.get("AZURE_DEVOPS_ORG_URL", "").strip()
    if not organization_url:
        print("AZURE_DEVOPS_ORG_URL is not set (put it in .env, like https://dev.azure.com/yourorganisation).")
        return 2
    try:
        client = HttpClient(organization_url, auth=("", EnvSecretProvider().get("AZURE_DEVOPS_PAT")))
    except MissingSecretError as exc:
        print(exc)
        return 2
    settings = AzureDevOpsSettings(organization_url=organization_url, project="", projects=tuple(args.project), timezone=args.timezone)
    try:
        summary = AzureDevOpsActivityReader(client, settings).read(first_day, last_day, now=now)
    except SourceError as exc:
        print(f"FAILED, nothing summarised: {exc}")
        return 1
    text = render_activity(summary)
    out = Path(args.out) if args.out else _REPO_ROOT / "data" / "live" / "reports" / f"azure_devops_activity_{last_day.isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"(saved to {out})")
    return 0


if __name__ == "__main__":
    load_dotenv(_REPO_ROOT / ".env")  # only when run as a command, so importing this file in a test never reads real credentials
    raise SystemExit(main())
