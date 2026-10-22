#!/usr/bin/env python3
"""Check that this machine can read Jira's worklogs the way the V2 connector needs, and print only counts. Reads, never writes.

Needs JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN in .env (Cloud), or JIRA_API_TOKEN alone with --auth bearer (Data Center).
Prints no token, no name and no issue text. Each line says whether one assumption the connector makes held on your Jira.

  uv run python scripts/worklog_check_jira.py --project PROJ --timezone Asia/Colombo --days 14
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

from worklog.http import HttpError
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import SourceError
from worklog.sources.jira import JiraSettings, build_jira_source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check read access to Jira worklogs; prints counts only.")
    parser.add_argument("--project", action="append", required=True, help="a project key to read; repeat for several")
    parser.add_argument("--timezone", default="Asia/Colombo")
    parser.add_argument("--days", type=int, default=14, help="how many days back to read")
    parser.add_argument("--auth", choices=["basic", "bearer"], default="basic")
    parser.add_argument("--api-version", default=None, help="3 for Cloud (default), 2 for Data Center")
    parser.add_argument("--since-unit", choices=["ms", "s"], default="ms")
    args = parser.parse_args(argv)

    base_url = os.environ.get("JIRA_BASE_URL", "").strip()
    if not base_url:
        print("JIRA_BASE_URL is not set (put it in .env).")
        return 2
    settings = JiraSettings(
        base_url=base_url,
        project_keys=tuple(args.project),
        timezone=args.timezone,
        auth_mode=args.auth,
        api_version=args.api_version or ("2" if args.auth == "bearer" else "3"),
        since_unit=args.since_unit,
    )
    try:
        jira = build_jira_source(settings, EnvSecretProvider())
    except MissingSecretError as exc:
        print(exc)
        return 2

    last_day = date.today()  # noqa: DTZ011 -- a check run by hand on the operator's own clock
    first_day = last_day - timedelta(days=args.days)
    print(f"Reading worklogs for {', '.join(args.project)} from {first_day} to {last_day} (since unit: {args.since_unit}).")
    try:
        result = jira.read("check", first_day, last_day)
    except SourceError as exc:
        print(f"FAILED: {exc}")
        return 1
    except HttpError as exc:
        print(f"FAILED: {exc}")
        return 1

    people = {e.identity for e in result.entries}
    days = {e.work_date for e in result.entries}
    print(f"OK: read {len(result.entries)} worklog(s) from {len(people)} person(s) over {len(days)} day(s).")
    print(f"Records that could not be used: {len(result.problems)}.")
    if not result.entries:
        print("No worklogs came back. If you expected some, check: the project key, that time tracking is on, that this account can see the")
        print("worklogs. (Jira expects 'since' in milliseconds, which is the default and was confirmed on DT3's Jira, so the unit is unlikely to be the cause.)")
    print("Not checked here: worklogs this account is not allowed to see are left out by Jira without an error.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
