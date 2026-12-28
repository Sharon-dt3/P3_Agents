"""The command behind scripts/run_worklog_worker.py. It lives here, not in the script, so it can be tested without loading .env.

  --check                          load every project, build its sources, print what would run, and exit. Reads no records and posts nothing.
  --once --project P --kind K --date D
                                   run one daily or weekly job now, print the result and the report. In shadow mode (the default) nothing is posted.
  --once --kind all                a full cycle (DEB's "run once"): the daily and the weekly report of every project that are due by now, once.
                                   A report whose time has not come waits, so no half-day report is made. --project limits it to one project and
                                   --date picks the day; without --date it is today in each project's timezone.
  --health                         look for problems (a run that failed or never happened, a report nobody decided on), announce new ones, and exit.
                                   Needs no credentials and reads no records, so it can run from another machine against the same database.
                                   Exits 1 while any problem is open, so a scheduler can flag it.
  (neither)                        make up missed runs, then run the scheduler until stopped. Problems are announced as they are found.

The publisher is `shadow` unless asked otherwise: reports are written to a local file and nothing leaves the machine.
--mode log-only|live is the one switch DEB uses: log-only is shadow, live is teams. The older --publisher still works.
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
from worklog import job
from worklog.alerts import AlertDelivery, AlertStore, Outcome
from worklog.publishers import SHADOW, TEAMS, build_publisher, teams_of
from worklog.readiness_export import DEFAULT_KINDS, EXPORT_TIME, ReadinessExporter
from worklog.runner import (
    DAILY,
    DEFAULT_CATCH_UP_HOURS,
    HEALTH_CHECK_MINUTES,
    RETRY_MINUTES,
    WEEKLY,
    ProjectRuntime,
    RunLedger,
    Worker,
)
from worklog.secrets import EnvSecretProvider, SecretProvider
from worklog.standard_interface import (
    DEFAULT_HEARTBEAT_FILE,
    HEARTBEAT_SECONDS,
    MODES,
    Heartbeat,
    apply_mode,
    publisher_for,
    scheduler_is_working,
)
from worklog.wiring import load_projects, try_build_sources

ALL = "all"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the work-record report worker for every project in a folder.")
    parser.add_argument("--projects-dir", default="config/projects", help="the folder of project files")
    parser.add_argument("--only", action="append", default=None, metavar="PROJECT_ID", help="run only this project (repeat for several); the others in the folder are left alone")
    parser.add_argument("--db", default="data/worklog.db", help="the database for proposals and the run ledger")
    parser.add_argument("--publisher", choices=[SHADOW, TEAMS], default=None, help="shadow writes to a file (the default); teams uses P1's Teams publisher")
    parser.add_argument("--mode", choices=sorted(MODES), help="log-only (nothing reaches Teams) or live; the one switch DEB uses. live means --publisher teams")
    parser.add_argument("--heartbeat-file", default=DEFAULT_HEARTBEAT_FILE, help="touched while the worker runs, removed when it stops")
    parser.add_argument("--shadow-file", default="data/logs/worklog_shadow.log")
    parser.add_argument("--alert-file", default="data/logs/worklog_alerts.log", help="every alert is written here; with --publisher teams it is also posted to the project's alerts channel")
    parser.add_argument("--readiness-file", default="data/readiness.db", help="where the daily readiness export for DEB's data-readiness panel is written (read-only against Jira)")
    parser.add_argument("--no-readiness-export", action="store_true", help="do not write the daily readiness export")
    parser.add_argument("--catch-up-hours", type=float, default=DEFAULT_CATCH_UP_HOURS)
    parser.add_argument("--no-catch-up", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="check the projects and exit")
    mode.add_argument("--once", action="store_true", help="run one job now")
    mode.add_argument("--health", action="store_true", help="check for problems, announce the new ones, and exit")
    parser.add_argument("--project", help="with --once: the project id")
    parser.add_argument("--kind", choices=[DAILY, WEEKLY, ALL], help="with --once: daily, weekly, or all (a full cycle)")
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
    try:
        args.publisher = publisher_for(args.mode, args.publisher)
    except ValueError as exc:
        print_fn(str(exc))
        return 2
    apply_mode(args.mode)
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

    if args.health:
        return _health(args, projects, base, now_fn, print_fn)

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
        teams = teams_of(projects)
        publisher = build_publisher(args.publisher, shadow_path=base / args.shadow_file, **({"teams": teams} if teams else {}))
    except (RuntimeError, ValueError) as exc:
        print_fn(f"could not set up the publisher: {exc}")
        return 2
    ledger = RunLedger(db_path, now=now_fn())
    delivery = AlertDelivery(AlertStore(db_path), base / args.alert_file, publisher if args.publisher == TEAMS else None)
    worker = Worker(
        runtimes, publisher=publisher, db_path=db_path, ledger=ledger, catch_up_hours=args.catch_up_hours, now_fn=now_fn, alert_delivery=delivery
    )

    if args.once and args.kind == ALL:
        return _cycle(worker, args, print_fn)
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
    automatic = [rt.config.project_id for rt in runtimes if not rt.config.require_approval]
    if automatic and args.publisher == TEAMS:
        print_fn(f"WARNING: no person approves reports for {', '.join(automatic)}; they are posted to Teams as soon as they are made.")
    print_fn(f"Publisher: {args.publisher}" + ("  (reports are written to a file, nothing is posted)" if args.publisher == SHADOW else ""))
    if ledger.just_armed:
        print_fn("Catch-up: armed now. From here on, a run missed while this is stopped is made up at the next start.")
    elif not args.no_catch_up:
        made_up = worker.catch_up()
        for makeup, result in made_up:
            print_fn(f"Catch-up: {makeup.project_id} {makeup.kind} for {makeup.day} ({makeup.late_hours:.1f}h late): {result.status}")
        if not made_up:
            print_fn("Catch-up: nothing was missed.")
    for outcome in worker.check_health():
        print_fn(_describe(outcome))
    print_fn(f"Alerts: written to {args.alert_file}" + (", and posted to the alerts channel of each project that has one" if args.publisher == TEAMS else " (nothing is posted)") + f"; checked every {HEALTH_CHECK_MINUTES} minutes.")
    heartbeat = Heartbeat(base / args.heartbeat_file)
    exporter = None if args.no_readiness_export else ReadinessExporter.from_sources((rt.source for rt in runtimes), base / args.readiness_file, now_fn=now_fn)
    scheduler = worker.scheduler(retry_missed=not args.no_catch_up, readiness=exporter)
    print_fn(f"A report that fails or is slept through is retried every {RETRY_MINUTES} minutes." if not args.no_catch_up
             else "Missed and failed reports are NOT made up or retried (--no-catch-up).")
    if exporter is not None:
        kinds = " and ".join(DEFAULT_KINDS) or "every type of"
        print_fn(f"Readiness export: {kinds} issues to {args.readiness_file} daily at {EXPORT_TIME:%H:%M} ({exporter.timezone}), and at the start when the file is missing or old. Read-only; nothing is posted.")
    scheduler.start()
    heartbeat.beat()
    print_fn("Worker running. Ctrl-C to stop.")
    if not block:
        scheduler.shutdown(wait=False)
        heartbeat.remove()
        return 0
    try:
        while True:
            time_module.sleep(HEARTBEAT_SECONDS)
            if scheduler_is_working(scheduler):
                heartbeat.beat()
    except KeyboardInterrupt:
        print_fn("Stopping.")
    finally:
        scheduler.shutdown(wait=False)
        heartbeat.remove()
    return 0


def _cycle(worker: Worker, args: argparse.Namespace, print_fn: Callable[[str], None]) -> int:
    """`--once --kind all`: every report the schedule would make, once, and a line for each; then the health check the worker runs on a timer."""
    known = worker.project_ids()
    if args.project and args.project not in known:
        print_fn(f"No project {args.project!r}; the projects are {', '.join(sorted(known))}.")
        return 2
    try:
        day = date.fromisoformat(args.date) if args.date else None
    except ValueError:
        print_fn(f"--date must look like 2026-10-12, got {args.date!r}.")
        return 2
    results = worker.run_cycle([args.project] if args.project else None, day)
    for project_id, kind, result in results:
        mark = "FAILED " if result.status == job.FAILED else ""
        print_fn(f"{mark}{result.status}: {project_id} {kind} for {result.day}: {result.detail}" + (f" (proposal {result.proposal_id})" if result.proposal_id else ""))
    announced = worker.check_health()  # the worker also does this on a timer: problems not announced before
    for outcome in announced:
        print_fn(_describe(outcome))
    print_fn(f"Health check: {len(announced)} new problem(s) announced." if announced else "Health check: no new problems.")
    failed = sum(result.status == job.FAILED for _, _, result in results)
    waiting = sum(result.status == job.NOT_DUE for _, _, result in results)
    print_fn(f"Full cycle: {len(results) - failed - waiting} ran, {waiting} not due yet." + (f" {failed} failed (see above)." if failed else ""))
    return 1 if failed else 0


def _describe(outcome: Outcome) -> str:
    alert = outcome.alert
    where = "posted to Teams" if outcome.posted else (f"NOT posted ({outcome.note})" if outcome.posted is False else "written to the alert file")
    if outcome.posted is None and outcome.note:
        where = f"written to the alert file ({outcome.note})"
    return f"ALERT {alert.kind} {alert.project_id}: {alert.text.splitlines()[0].strip('*')} -> {where}"


def _health(args: argparse.Namespace, projects: list, base: Path, now_fn: Callable[[], datetime], print_fn: Callable[[str], None]) -> int:
    db_path = base / args.db
    if not db_path.exists():
        print_fn(f"There is no database at {args.db} yet, so nothing has run and there is nothing to check.")
        return 0
    init_db(db_path)
    try:
        # the Teams publisher is built only when asked for; checking needs no source and so no credential
        alert_publisher = build_publisher(TEAMS, shadow_path=base / args.shadow_file) if args.publisher == TEAMS else None
    except (RuntimeError, ValueError) as exc:
        print_fn(f"could not set up the publisher: {exc}")
        return 2
    now = now_fn()
    runtimes = [ProjectRuntime(config, None, None) for config in projects]
    delivery = AlertDelivery(AlertStore(db_path), base / args.alert_file, alert_publisher)
    worker = Worker(
        runtimes, publisher=build_publisher(SHADOW, shadow_path=base / args.shadow_file), db_path=db_path, ledger=RunLedger(db_path, now=now), now_fn=now_fn, alert_delivery=delivery
    )
    problems = worker.health_alerts(now)
    announced = {o.alert.key: o for o in worker.check_health(now)}
    for alert in problems:
        outcome = announced.get(alert.key)
        print_fn(_describe(outcome) if outcome else f"OPEN {alert.kind} {alert.project_id}: {alert.text.splitlines()[0].strip('*')} (already announced)")
    print_fn(f"Health: {len(problems)} problem(s) open, {len(announced)} announced now." if problems else "Health: no problems found.")
    return 1 if problems else 0


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
