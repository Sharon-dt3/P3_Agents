"""The two commands behind scripts/timesheet_activity_report.py and scripts/worklog_check_graph.py. They live here so they can be tested without loading .env.

  preview   build the timesheet activity report for a day, a week or a range from a project file, print it and save it. Read-only; nothing is proposed or posted.
  check     step by step, can the app read the timesheets? Sign in, open each person's OneDrive, list their timesheets, download one, read it. Prints counts and hours,
            never a name, task or timesheet text, and never a secret.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from worklog.config import (
    TIMESHEET_ACTIVITY,
    ConfigError,
    ProjectConfig,
    load_project_config,
)
from worklog.graph import (
    GraphAuth,
    GraphAuthError,
    GraphClient,
    GraphError,
    GraphNotFound,
    GraphPermissionError,
)
from worklog.secrets import EnvSecretProvider, MissingSecretError, SecretProvider
from worklog.sources import SourceError, TemplateError, load_template
from worklog.sources.excel import ExcelTimesheetSource
from worklog.wiring import _app_secret, _resolve, build_sources

DEFAULT_PROJECT_FILE = "data/live/projects/timesheet-activity.yaml"


def _load(path: Path, print_fn: Callable[[str], None]) -> ProjectConfig | None:
    try:
        config = load_project_config(path)
    except ConfigError as exc:
        print_fn(f"cannot use {path}: {exc}")
        return None
    if config.report != TIMESHEET_ACTIVITY or config.timesheets is None:
        print_fn(f"{path} is not a timesheet_activity project file (its report is {config.report!r}).")
        return None
    return config


def preview(
    argv: list[str] | None = None,
    *,
    secrets: SecretProvider | None = None,
    base_dir: str | Path | None = None,
    transport: httpx.BaseTransport | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    print_fn: Callable[[str], None] = print,
) -> int:
    parser = argparse.ArgumentParser(description="Preview the timesheet activity report (read-only).")
    parser.add_argument("--project-file", default=DEFAULT_PROJECT_FILE, help="a project file with `report: timesheet_activity`")
    parser.add_argument("--from", dest="first", help="first day, like 2026-10-19 (default: this week's Monday)")
    parser.add_argument("--to", dest="last", help="last day (default: today)")
    parser.add_argument("--today", action="store_true", help="today only")
    parser.add_argument("--out", help="where to save it (default: data/live/reports/timesheet_activity_<last day>.md)")
    args = parser.parse_args(argv)
    base = Path(base_dir) if base_dir else Path.cwd()
    config = _load(base / args.project_file, print_fn)
    if config is None:
        return 2
    now = now_fn()
    today = now.astimezone(ZoneInfo(config.timezone)).date()
    try:
        last_day = date.fromisoformat(args.last) if args.last else today
        first_day = today if args.today else (date.fromisoformat(args.first) if args.first else last_day - timedelta(days=last_day.weekday()))
    except ValueError as exc:
        print_fn(f"dates must look like 2026-10-19: {exc}")
        return 2
    if first_day > last_day:
        print_fn("--from is after --to")
        return 2
    from worklog.timesheet_job import build_timesheet_content

    try:
        reader = build_sources(config, secrets or EnvSecretProvider(), base_dir=base, transport=transport)
        text, _, _ = build_timesheet_content(config, reader, first_day, last_day, now)  # type: ignore[arg-type]
    except (MissingSecretError, ConfigError, TemplateError) as exc:
        print_fn(f"cannot start: {exc}")
        return 2
    except SourceError as exc:
        print_fn(f"FAILED, nothing summarised: {exc}")
        return 1
    out = Path(args.out) if args.out else base / "data" / "live" / "reports" / f"timesheet_activity_{last_day.isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print_fn(text)
    print_fn(f"(saved to {out})")
    return 0


def check(
    argv: list[str] | None = None,
    *,
    secrets: SecretProvider | None = None,
    base_dir: str | Path | None = None,
    transport: httpx.BaseTransport | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    print_fn: Callable[[str], None] = print,
) -> int:
    parser = argparse.ArgumentParser(description="Check that the app can read people's timesheets from OneDrive; prints counts only.")
    parser.add_argument("--project-file", default=DEFAULT_PROJECT_FILE)
    parser.add_argument("--limit", type=int, default=5, help="how many people to try (default 5)")
    parser.add_argument("--days", type=int, default=35, help="how many days back to count rows and hours over")
    args = parser.parse_args(argv)
    base = Path(base_dir) if base_dir else Path.cwd()
    config = _load(base / args.project_file, print_fn)
    if config is None:
        return 2
    graph = config.timesheets.graph if config.timesheets else None
    if graph is None:
        print_fn("This project file reads a folder on this machine, not OneDrive: there is no Graph connection to check.")
        return 2
    secrets = secrets or EnvSecretProvider()
    print_fn(f"1. Secrets: looking for {graph.client_id_secret}, {graph.client_secret_secret} and {graph.tenant_id_secret} (or AZURE_TENANT_ID).")
    try:
        tenant = _app_secret(secrets, graph.tenant_id_secret, "AZURE_TENANT_ID")
        auth = GraphAuth(tenant, secrets.get(graph.client_id_secret), secrets.get(graph.client_secret_secret), transport=transport, now=lambda: now_fn().timestamp())
    except MissingSecretError as exc:
        print_fn(f"   MISSING: {exc}")
        return 2
    print_fn("   all three are set.")
    try:
        auth.token()
    except GraphAuthError as exc:
        print_fn(f"2. Sign-in as the app: REFUSED. {exc}")
        return 1
    except GraphError as exc:
        print_fn(f"2. Sign-in as the app: FAILED. {exc}")
        return 1
    print_fn(f"2. Sign-in as the app: OK (token valid for about {auth.seconds_left() // 60} minutes).")
    client = GraphClient(auth, transport=transport)
    try:
        template = load_template(_resolve(base, config.timesheets.template))
    except TemplateError as exc:
        print_fn(f"   the layout file cannot be used: {exc}")
        return 2
    import re

    pattern = re.compile(config.timesheets.name_pattern)
    source = ExcelTimesheetSource([])
    today = now_fn().astimezone(ZoneInfo(config.timezone)).date()
    people = graph.people[: max(1, args.limit)]
    print_fn(f"3. OneDrive of {len(people)} of {len(graph.people)} people (folder: {graph.folder or 'searching the whole OneDrive'}); counting rows over the last {args.days} days.")
    worst = 0
    for number, person in enumerate(people, start=1):
        label = f"   {number}. {person.email}:"
        try:
            files = client.timesheets(person.email, folder=graph.folder, name_pattern=pattern, search_text=graph.search_text)
        except GraphNotFound as exc:
            print_fn(f"{label} NOT FOUND ({exc})")
            worst = max(worst, 1)
            continue
        except GraphPermissionError as exc:
            print_fn(f"{label} PERMISSION REFUSED. {exc}")
            return 1
        except GraphError as exc:
            print_fn(f"{label} FAILED. {exc}")
            worst = max(worst, 1)
            continue
        if not files:
            print_fn(f"{label} the OneDrive opens, but no timesheet file matches {pattern.pattern!r}.")
            worst = max(worst, 1)
            continue
        try:
            data = client.download(files[0])
            rows, problems = source.read_bytes(files[0].name, data, template, today - timedelta(days=args.days), today)
        except (GraphError, SourceError) as exc:
            print_fn(f"{label} {len(files)} file(s) found; the newest could not be read: {exc}")
            worst = max(worst, 1)
            continue
        hours = sum(e.minutes for e in rows) / 60
        print_fn(f"{label} {len(files)} file(s); the newest is {len(data) // 1024} KB, {len(rows)} row(s) and {hours:g}h in the period, {len(problems)} row(s) it could not read.")
        worst = max(worst, 1 if problems else 0)
    if worst == 0:
        print_fn("Done. Everyone checked can be read, so the report can include them.")
    else:
        print_fn("Done. Anything marked NOT FOUND, PERMISSION REFUSED or FAILED needs fixing before the report can include that person.")
    return worst
