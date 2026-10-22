#!/usr/bin/env python3
"""A read-only summary of everything that happened in Jira over a period, today included. Prints it and saves it. Writes nothing to Jira and posts nothing.

  uv run python scripts/jira_activity_report.py                       # this week so far, Monday to today
  uv run python scripts/jira_activity_report.py --today               # today only
  uv run python scripts/jira_activity_report.py --from 2026-10-01 --to 2026-10-22
  uv run python scripts/jira_activity_report.py --only RSA --only CNP

Needs JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN in .env. The report names real people, so it is saved under data/ (git-ignored).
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

from worklog.http import HttpClient
from worklog.jira_activity import JiraActivityReader, render_activity
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import SourceError
from worklog.sources.jira import JiraSettings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarise what happened in Jira over a period (read-only).")
    parser.add_argument("--from", dest="first", help="first day, like 2026-10-19 (default: this week's Monday)")
    parser.add_argument("--to", dest="last", help="last day (default: today)")
    parser.add_argument("--today", action="store_true", help="today only")
    parser.add_argument("--only", action="append", default=[], metavar="KEY", help="limit to this project key (repeat for several)")
    parser.add_argument("--timezone", default="Asia/Colombo")
    parser.add_argument("--out", help="where to save the report (default: data/live/reports/jira_activity_<last day>.md)")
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
    base_url = os.environ.get("JIRA_BASE_URL", "").strip()
    if not base_url:
        print("JIRA_BASE_URL is not set (put it in .env).")
        return 2
    secrets = EnvSecretProvider()
    try:
        client = HttpClient(base_url, auth=(secrets.get("JIRA_EMAIL"), secrets.get("JIRA_API_TOKEN")))
    except MissingSecretError as exc:
        print(exc)
        return 2
    settings = JiraSettings(base_url=base_url, project_keys=(), timezone=args.timezone)
    try:
        summary = JiraActivityReader(client, settings).read(first_day, last_day, now=now, only=tuple(args.only))
    except SourceError as exc:
        print(f"FAILED, nothing summarised: {exc}")
        return 1
    text = render_activity(summary)
    out = Path(args.out) if args.out else _REPO_ROOT / "data" / "live" / "reports" / f"jira_activity_{last_day.isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"(saved to {out})")
    return 0


if __name__ == "__main__":
    load_dotenv(_REPO_ROOT / ".env")  # only when run as a command, so importing this file in a test never reads real credentials
    raise SystemExit(main())
