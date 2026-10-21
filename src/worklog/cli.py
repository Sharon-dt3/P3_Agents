"""The command behind scripts/run_worklog_worker.py. It lives here, not in the script, so it can be tested without loading .env.

  --check                          load every project, build its sources, print what would run, and exit. Reads no records and posts nothing.
  --once --project P --kind K --date D
                                   run one daily or weekly job now, print the result and the report. In shadow mode (the default) nothing is posted.
  (neither)                        make up missed runs, then run the scheduler until stopped.

The publisher is `shadow` unless asked otherwise: reports are written to a local file and nothing leaves the machine.
"""

from __future__ import annotations

import argparse
import logging
import time as time_module
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path

from spine.approval.proposals import ProposalStore

from p1.storage.db import init_db
from worklog.publishers import SHADOW, TEAMS, build_publisher
from worklog.runner import (
    DAILY,
    DEFAULT_CATCH_UP_HOURS,
    WEEKLY,
    ProjectRuntime,
    RunLedger,
    Worker,
)
from worklog.secrets import EnvSecretProvider, SecretProvider
from worklog.wiring import load_projects, try_build_sources


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the work-record report worker for every project in a folder.")
    parser.add_argument("--projects-dir", default="config/projects", help="the folder of project files")
    parser.add_argument("--only", action="append", default=None, metavar="PROJECT_ID", help="run only this project (repeat for several); the others in the folder are left alone")
    parser.add_argument("--db", default="data/worklog.db", help="the database for proposals and the run ledger")
    parser.add_argument("--publisher", choices=[SHADOW, TEAMS], default=SHADOW, help="shadow writes to a file; teams uses P1's Teams publisher")
    parser.add_argument("--shadow-file", default="data/logs/worklog_shadow.log")
    parser.add_argument("--catch-up-hours", type=float, default=DEFAULT_CATCH_UP_HOURS)
    parser.add_argument("--no-catch-up", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="check the projects and exit")
    mode.add_argument("--once", action="store_true", help="run one job now")
    parser.add_argument("--project", help="with --once: the project id")
    parser.add_argument("--kind", choices=[DAILY, WEEKLY], help="with --once: daily or weekly")
    parser.add_argument("--date", help="with --once: the day to report on, like 2026-10-12 (the last day, for weekly)")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    secrets: SecretProvider | None = None,
    base_dir: str | Path | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    block: bool = True,
    print_fn: Callable[[str], None] = print,
) -> int:
    args = build_parser().parse_args(argv)
    base = Path(base_dir) if base_dir else Path.cwd()
    secrets = secrets or EnvSecretProvider()

    loaded = load_projects(base / args.projects_dir)
    for error in loaded.errors:
        print_fn(f"SKIPPED {error}")
    if not loaded.projects:
        print_fn("No usable project files, so there is nothing to run.")
        return 2

    projects = loaded.projects
    if args.only:
        known = {c.project_id for c in projects}
        unknown = [p for p in args.only if p not in known]
        if unknown:
            print_fn(f"No project {', '.join(map(repr, unknown))}; the projects are {', '.join(sorted(known)) or 'none'}.")
            return 2
        projects = [c for c in projects if c.project_id in set(args.only)]

    runtimes = []
    for config in projects:
        source, problem = try_build_sources(config, secrets, base_dir=base)
        runtimes.append(ProjectRuntime(config, source, problem))

    if args.check:
        worker_lines = Worker.describe_runtimes(runtimes)
        for line in worker_lines:
            print_fn(line)
        return 0 if all(rt.source is not None for rt in runtimes) and not loaded.errors else 1

    db_path = base / args.db
    db_path.parent.mkdir(parents=True, exist_ok=True)
    init_db(db_path)
    try:
        publisher = build_publisher(args.publisher, shadow_path=base / args.shadow_file)
    except (RuntimeError, ValueError) as exc:
        print_fn(f"could not set up the publisher: {exc}")
        return 2
    ledger = RunLedger(db_path, now=now_fn())
    worker = Worker(runtimes, publisher=publisher, db_path=db_path, ledger=ledger, catch_up_hours=args.catch_up_hours, now_fn=now_fn)

    if args.once:
        if not (args.project and args.kind and args.date):
            print_fn("--once needs --project, --kind and --date.")
            return 2
        known = {rt.config.project_id for rt in runtimes}
        if args.project not in known:
            print_fn(f"No project {args.project!r}; the projects are {', '.join(sorted(known))}.")
            return 2
        try:
            day = date.fromisoformat(args.date)
        except ValueError:
            print_fn(f"--date must look like 2026-10-12, got {args.date!r}.")
            return 2
        result = worker.execute(args.project, args.kind, day)
        print_fn(f"{result.status}: {result.detail}")
        if result.proposal_id:
            print_fn(f"proposal: {result.proposal_id}" + ("  (incomplete: some records could not be read)" if result.incomplete else ""))
            print_fn(ProposalStore(db_path).get(result.proposal_id).payload["content"])
        return 0 if result.status != "failed" else 1

    for line in worker.describe():
        print_fn(line)
    print_fn(f"Publisher: {args.publisher}" + ("  (reports are written to a file, nothing is posted)" if args.publisher == SHADOW else ""))
    if ledger.just_armed:
        print_fn("Catch-up: armed now. From here on, a run missed while this is stopped is made up at the next start.")
    elif not args.no_catch_up:
        made_up = worker.catch_up()
        for makeup, result in made_up:
            print_fn(f"Catch-up: {makeup.project_id} {makeup.kind} for {makeup.day} ({makeup.late_hours:.1f}h late): {result.status}")
        if not made_up:
            print_fn("Catch-up: nothing was missed.")
    scheduler = worker.scheduler()
    scheduler.start()
    print_fn("Worker running. Ctrl-C to stop.")
    if not block:
        scheduler.shutdown(wait=False)
        return 0
    try:
        while True:
            time_module.sleep(3600)
    except KeyboardInterrupt:
        print_fn("Stopping.")
    finally:
        scheduler.shutdown(wait=False)
    return 0


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
