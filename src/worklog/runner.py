"""The generic worker: one process that serves every project in config/projects/, each on its own timezone, with nothing hard-coded to a project.

What it does for each project that can start:
  * a daily report at the project's daily time on its working days, for that day;
  * a weekly report on the project's weekly day and time, for Monday through that day;
  * after a stop, a make-up of the latest run each job missed (see RunLedger and Worker.make_ups).

What keeps one project from harming another:
  * a project whose sources cannot be built (a missing secret, a bad template) is kept in the list with its reason. Its jobs run and report that
    reason as a failure, in the log and in the result, and post nothing. The other projects are not touched.
  * a job that raises unexpectedly is caught, logged with its project, and reported as a failure. APScheduler keeps running.

Make-up rules, taken from how P2 does it so the two agents behave the same way:
  * only runs scheduled after the ledger was first created are made up, so installing this never backfills history;
  * only the latest missed run of each job, and only within the look-back (default 72 hours);
  * a run more than six hours late is proposed for a person to approve and is never auto-approved, whatever the project allows;
  * a run that failed is not recorded as done, so the next start tries it again.

Alerts (see worklog.alerts): a run that fails is remembered with its reason and announced at once; a run that is due and never happens is
announced after a grace period; a report nobody decides on is announced after a day. A health job re-checks every few minutes, and the same
check can be run alone (see health_alerts) so a stopped worker is still noticed.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from spine.config.calendar import WEEKDAY_NAMES, is_working_day
from spine.scheduling.scheduler import ScheduleSpec, add_scheduled_jobs

from worklog import activity_job, job, timesheet_job
from worklog import alerts as alerting
from worklog.config import (
    AZURE_DEVOPS_ACTIVITY,
    JIRA_ACTIVITY,
    TIMESHEET_ACTIVITY,
    ProjectConfig,
)
from worklog.job import JobResult, Publisher
from worklog.readiness_export import EXPORT_TIME, ReadinessExporter
from worklog.sources.base import WorkRecordSource

logger = logging.getLogger(__name__)

DAILY = "daily"
WEEKLY = "weekly"
DEFAULT_CATCH_UP_HOURS = 72
HEALTH_CHECK_MINUTES = 10
HOLD_AFTER_HOURS = 6
RETRY_MINUTES = 10  # how often a running worker looks for a report that is due and not done: it failed, or the machine slept through its time
READINESS_START_DELAY = timedelta(seconds=30)  # a worker that starts with no recent readiness file writes one this long after it starts
RETRY_GRACE = timedelta(minutes=5)  # a report this fresh is left to its own scheduled run, which may still be under way
DONE_STATUSES = frozenset(
    {job.PUBLISHED, job.AWAITING_APPROVAL, job.REJECTED_STATUS, job.ALREADY_PUBLISHED, job.SKIPPED_NON_WORKING_DAY}
)


def job_id(project_id: str, kind: str) -> str:
    return f"worklog_{kind}:{project_id}"


def _fire_days(config: ProjectConfig) -> list[str]:
    """The days the daily job fires: each working day, or the day after each one when reports are made the next day."""
    shift = config.day_offset
    return [WEEKDAY_NAMES[(WEEKDAY_NAMES.index(d) + shift) % 7] for d in config.working_days]


def _clock(text: str) -> time:
    hour, minute = (int(part) for part in text.split(":"))
    return time(hour, minute)


class RunLedger:
    """Which scheduled runs have happened, kept in the database next to the proposals. It is created, and "armed", the first time it is used."""

    def __init__(self, db_path: str | Path, *, now: datetime) -> None:
        self._path = str(db_path)
        with closing(sqlite3.connect(self._path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS worklog_runs (job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, ran_at TEXT NOT NULL, PRIMARY KEY (job_id, scheduled_for))")
            conn.execute("CREATE TABLE IF NOT EXISTS worklog_run_starts (job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, started_at TEXT NOT NULL, PRIMARY KEY (job_id, scheduled_for))")
            conn.execute("CREATE TABLE IF NOT EXISTS worklog_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            row = conn.execute("SELECT value FROM worklog_meta WHERE key = 'armed_at'").fetchone()
            if row is None:
                conn.execute("INSERT INTO worklog_meta (key, value) VALUES ('armed_at', ?)", (now.isoformat(),))
                self.armed_at = now
                self.just_armed = True
            else:
                self.armed_at = datetime.fromisoformat(row[0])
                self.just_armed = False
            conn.commit()

    def has_run(self, job: str, scheduled_for: datetime) -> bool:
        with closing(sqlite3.connect(self._path)) as conn:
            row = conn.execute("SELECT 1 FROM worklog_runs WHERE job_id = ? AND scheduled_for = ?", (job, scheduled_for.isoformat())).fetchone()
        return row is not None

    def begin(self, job: str, scheduled_for: datetime, started_at: datetime) -> None:
        """Note that a run has begun, for DEB (how long it took, and a run still going). A slot run again has one start, the
        latest. Writing it must never be the reason a report is not made, so a failure is logged and nothing is raised."""
        try:
            with closing(sqlite3.connect(self._path)) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO worklog_run_starts (job_id, scheduled_for, started_at) VALUES (?, ?, ?)",
                    (job, scheduled_for.isoformat(), started_at.isoformat()),
                )
                conn.commit()
        except (sqlite3.Error, OSError) as error:
            logger.warning("worklog start of %s could not be recorded: %s: %s", job, type(error).__name__, error)

    def record(self, job: str, scheduled_for: datetime, ran_at: datetime) -> None:
        with closing(sqlite3.connect(self._path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO worklog_runs (job_id, scheduled_for, ran_at) VALUES (?, ?, ?)",
                (job, scheduled_for.isoformat(), ran_at.isoformat()),
            )
            conn.commit()


@dataclass
class ProjectRuntime:
    config: ProjectConfig
    source: WorkRecordSource | None
    problem: str | None = None  # why the sources could not be built, when source is None


@dataclass(frozen=True)
class MakeUp:
    project_id: str
    kind: str
    day: date
    scheduled_for: datetime
    late_hours: float


class Worker:
    def __init__(
        self,
        runtimes: list[ProjectRuntime],
        *,
        publisher: Publisher,
        db_path: str | Path,
        ledger: RunLedger,
        catch_up_hours: float = DEFAULT_CATCH_UP_HOURS,
        now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        alert_delivery: alerting.AlertDelivery | None = None,
    ) -> None:
        self._runtimes = {rt.config.project_id: rt for rt in runtimes}
        self._publisher = publisher
        self._db_path = db_path
        self._ledger = ledger
        self._catch_up_hours = catch_up_hours
        self._now = now_fn
        self._alert_store = alerting.AlertStore(db_path)
        self._alert_delivery = alert_delivery
        self._one_at_a_time = threading.RLock()  # a scheduled run and a retry never make the same report side by side
        self._first_seen = {pid: self._alert_store.first_seen(pid, now_fn()) for pid in self._runtimes}

    @property
    def runtimes(self) -> list[ProjectRuntime]:
        return list(self._runtimes.values())

    @staticmethod
    def scheduled_for(config: ProjectConfig, kind: str, day: date) -> datetime:
        text = config.daily_report_time if kind == DAILY else config.weekly_report_time
        return datetime.combine(day + timedelta(days=config.day_offset), _clock(text), tzinfo=ZoneInfo(config.timezone))

    def execute(self, project_id: str, kind: str, day: date, *, allow_auto_approve: bool = True) -> JobResult:
        """Run one job for one project and day, and record it as done if it was. Never raises for a project's own problems."""
        with self._one_at_a_time:
            return self._execute(project_id, kind, day, allow_auto_approve=allow_auto_approve)

    def _execute(self, project_id: str, kind: str, day: date, *, allow_auto_approve: bool) -> JobResult:
        runtime = self._runtimes[project_id]
        config = runtime.config
        self._ledger.begin(job_id(project_id, kind), self.scheduled_for(config, kind, day), self._now())
        if runtime.source is None:
            result = JobResult(project_id, day.isoformat(), job.FAILED, f"cannot run, nothing was posted: {runtime.problem}")
        else:
            try:
                if config.report in (JIRA_ACTIVITY, TIMESHEET_ACTIVITY, AZURE_DEVOPS_ACTIVITY):
                    jobs = (activity_job.run_activity_daily, activity_job.run_activity_weekly) if config.report in (JIRA_ACTIVITY, AZURE_DEVOPS_ACTIVITY) else (timesheet_job.run_timesheet_daily, timesheet_job.run_timesheet_weekly)
                    run = jobs[0] if kind == DAILY else jobs[1]
                    result = run(config, runtime.source, day, publisher=self._publisher, db_path=self._db_path, allow_auto_approve=allow_auto_approve, now=self._now())
                elif kind == DAILY:
                    result = job.run_daily_report(
                        config, runtime.source, day, publisher=self._publisher, db_path=self._db_path, allow_auto_approve=allow_auto_approve
                    )
                else:
                    result = job.run_weekly_report(
                        config, runtime.source, day, publisher=self._publisher, db_path=self._db_path, allow_auto_approve=allow_auto_approve
                    )
            except Exception:
                logger.exception("worklog %s %s for project %s raised", kind, day, project_id)
                result = JobResult(project_id, day.isoformat(), job.FAILED, "an unexpected error stopped this run; nothing was posted (see the log)")
        logger.info("worklog %s %s project=%s status=%s: %s", kind, day, project_id, result.status, result.detail)
        if result.status in DONE_STATUSES:
            self._ledger.record(job_id(project_id, kind), self.scheduled_for(config, kind, day), self._now())
        elif result.status == job.FAILED:
            self._alert_store.record_failure(job_id(project_id, kind), self.scheduled_for(config, kind, day), result.detail, self._now())
        return result

    def fire(self, project_id: str, kind: str, *, allow_auto_approve: bool = True) -> JobResult:
        """What the scheduler calls at the project's time: today in the project's own timezone."""
        config = self._runtimes[project_id].config
        today = self._now().astimezone(ZoneInfo(config.timezone)).date()
        result = self.execute(project_id, kind, today - timedelta(days=config.day_offset), allow_auto_approve=allow_auto_approve)
        if result.status == job.FAILED:
            self.check_health()  # a failure is announced now, not at the next scheduled check
        return result

    def project_ids(self) -> list[str]:
        return list(self._runtimes)

    def run_cycle(self, project_ids: list[str] | None = None, day: date | None = None) -> list[tuple[str, str, JobResult]]:
        """A full cycle (DEB's "run once"): the daily and the weekly report of each project, once, for what is due by now.
        Without a day it is what the scheduler would have run today in each project's own timezone. A report whose
        time has not come waits, so a cycle never makes a half-day report that would take the real one's place. Each
        report keeps its own rules (approval, a non-working day), so a cycle never does more than the schedule."""
        now = self._now()
        results = []
        for project_id in project_ids or self.project_ids():
            runtime = self._runtimes[project_id]
            for kind in (DAILY, WEEKLY):
                waiting = self._waiting_until(runtime.config, kind, day, now) if runtime.source is not None else None
                results.append((project_id, kind, self._cycle_result(project_id, kind, day, waiting, now)))
        return results

    def _cycle_result(self, project_id: str, kind: str, day: date | None, waiting: str | None, now: datetime) -> JobResult:
        config = self._runtimes[project_id].config
        if waiting is not None:
            return JobResult(project_id, (day or self._today(config)).isoformat(), job.NOT_DUE, waiting)
        if day is not None:
            return self.execute(project_id, kind, day)  # a day somebody chose is taken as asked
        late_hours = (now - self.scheduled_for(config, kind, self._today(config))).total_seconds() / 3600
        return self.fire(project_id, kind, allow_auto_approve=late_hours <= HOLD_AFTER_HOURS)  # as a catch-up holds a late report for a person

    def _today(self, config: ProjectConfig) -> date:
        """The day the scheduler is reporting on right now: today in the project's timezone, less its offset."""
        return self._now().astimezone(ZoneInfo(config.timezone)).date() - timedelta(days=config.day_offset)

    def _waiting_until(self, config: ProjectConfig, kind: str, day: date | None, now: datetime) -> str | None:
        """Why a report is not due, or None when it is. Without a chosen day the weekly report also waits for its own
        day, as the schedule does; a day someone chose is taken as asked, as long as its time has come."""
        target = day or self._today(config)
        if day is None and kind == WEEKLY and WEEKDAY_NAMES[(target + timedelta(days=config.day_offset)).weekday()] != config.weekly_report_day:
            return f"not due until {config.weekly_report_day} {config.weekly_report_time} ({config.timezone})"
        due = self.scheduled_for(config, kind, target)
        if due > now:
            return f"not due until {due:%a %H:%M} ({config.timezone})"
        return None

    def _latest_due(self, config: ProjectConfig, kind: str, now: datetime, floor: datetime) -> tuple[date, datetime] | None:
        zone = ZoneInfo(config.timezone)
        day = now.astimezone(zone).date()
        oldest = floor.astimezone(zone).date()
        while day >= oldest:
            fires = is_working_day(day, config) if kind == DAILY else WEEKDAY_NAMES[(day + timedelta(days=config.day_offset)).weekday()] == config.weekly_report_day
            if fires:
                due = self.scheduled_for(config, kind, day)
                if due <= now:
                    return (day, due) if due >= floor else None
            day -= timedelta(days=1)
        return None

    def make_ups(self, now: datetime | None = None) -> list[MakeUp]:
        """The runs that were due while the worker was stopped, latest one per job, newer than the ledger and inside the look-back."""
        now = now or self._now()
        floor = max(now - timedelta(hours=self._catch_up_hours), self._ledger.armed_at)
        out: list[MakeUp] = []
        for runtime in self._runtimes.values():
            for kind in (DAILY, WEEKLY):
                found = self._latest_due(runtime.config, kind, now, floor)
                if found is None:
                    continue
                day, due = found
                if self._ledger.has_run(job_id(runtime.config.project_id, kind), due):
                    continue
                out.append(MakeUp(runtime.config.project_id, kind, day, due, (now - due).total_seconds() / 3600))
        return sorted(out, key=lambda m: (m.scheduled_for, m.project_id, m.kind))

    def catch_up(self, now: datetime | None = None, *, grace: timedelta = timedelta(0)) -> list[tuple[MakeUp, JobResult]]:
        """Make every report that is due and not done (see make_ups) and was due at least `grace` ago. One made more than HOLD_AFTER_HOURS late
        waits for a person."""
        done = []
        for makeup in self.make_ups(now):
            if timedelta(hours=makeup.late_hours) < grace:
                continue
            with self._one_at_a_time:
                if self._ledger.has_run(job_id(makeup.project_id, makeup.kind), makeup.scheduled_for):
                    continue  # its scheduled run finished while this one waited
                result = self.execute(makeup.project_id, makeup.kind, makeup.day, allow_auto_approve=makeup.late_hours <= HOLD_AFTER_HOURS)
            done.append((makeup, result))
        return done

    def retry_missed(self, now: datetime | None = None) -> list[tuple[MakeUp, JobResult]]:
        """What a running worker does on a timer: catch up on any report that failed or was slept through. A report that keeps failing is tried
        again each time. Never raises: the next try must still happen."""
        try:
            done = self.catch_up(now, grace=RETRY_GRACE)
        except Exception:
            logger.exception("worklog: looking for missed reports raised")
            return []
        for makeup, result in done:
            logger.info("worklog retry %s %s for %s (%.1fh late): %s", makeup.project_id, makeup.kind, makeup.day, makeup.late_hours, result.status)
        return done

    def health_alerts(self, now: datetime | None = None) -> list[alerting.Alert]:
        """Every problem found right now: runs that failed or never happened, and reports nobody has decided on. Sends nothing."""
        now = now or self._now()
        found: list[alerting.Alert] = []
        for runtime in self._runtimes.values():
            config = runtime.config
            floor = max(self._ledger.armed_at, self._first_seen[config.project_id])
            for kind in (DAILY, WEEKLY):
                due_run = self._latest_due(config, kind, now, floor)
                if due_run is None:
                    continue
                day, due = due_run
                jid = job_id(config.project_id, kind)
                if self._ledger.has_run(jid, due):
                    continue
                reason = self._alert_store.failure_for(jid, due)
                if reason is not None:
                    found.append(alerting.failed_alert(config, kind, day.isoformat(), due, reason))
                elif now - due >= timedelta(minutes=config.alert_after_minutes):
                    found.append(alerting.missed_alert(config, kind, day.isoformat(), due, now - due))
        found.extend(alerting.approval_alerts(self._db_path, [rt.config for rt in self._runtimes.values()], now))
        return found

    def check_health(self, now: datetime | None = None) -> list[alerting.Outcome]:
        """Find the problems and announce the ones not announced before. Never raises: a broken alert must not stop the worker."""
        now = now or self._now()
        try:
            problems = self.health_alerts(now)
            if self._alert_delivery is None:
                return []
            channels = {rt.config.project_id: rt.config.alert_channel_id for rt in self._runtimes.values()}
            return self._alert_delivery.deliver(problems, channels, now)
        except Exception:
            logger.exception("worklog health check failed")
            return []

    def scheduler(self, *, retry_missed: bool = True, readiness: ReadinessExporter | None = None) -> BackgroundScheduler:
        """A scheduler with a daily and a weekly job per project, each in its project's timezone, and (unless `retry_missed` is off) the timer that
        retries what failed or was slept through. With `readiness`, also the daily export for DEB's data-readiness panel (see add_readiness_export).
        Not started: the caller starts it."""
        scheduler = BackgroundScheduler()
        configs = [rt.config for rt in self._runtimes.values()]
        add_scheduled_jobs(
            scheduler,
            configs,
            lambda c: ScheduleSpec(job_id(c.project_id, DAILY), c.timezone, _fire_days(c), [], _clock(c.daily_report_time)),
            self.fire,
            lambda c: {"project_id": c.project_id, "kind": DAILY},
        )
        add_scheduled_jobs(
            scheduler,
            configs,
            lambda c: ScheduleSpec(job_id(c.project_id, WEEKLY), c.timezone, [c.weekly_report_day], [], _clock(c.weekly_report_time)),
            self.fire,
            lambda c: {"project_id": c.project_id, "kind": WEEKLY},
        )
        scheduler.add_job(self.check_health, "interval", minutes=HEALTH_CHECK_MINUTES, id="worklog_health", coalesce=True, max_instances=1)
        if retry_missed:
            scheduler.add_job(
                self.retry_missed, "interval", minutes=RETRY_MINUTES, id="worklog_retry", coalesce=True, max_instances=1,
                misfire_grace_time=HOLD_AFTER_HOURS * 3600,  # after a sleep it runs at once, not at the next interval
            )
        if readiness is not None:
            self.add_readiness_export(scheduler, readiness)
        return scheduler

    def add_readiness_export(self, scheduler: BackgroundScheduler, exporter: ReadinessExporter) -> None:
        """The export runs on its own job, apart from every report: daily at EXPORT_TIME in the Azure DevOps project's timezone (and, if the machine was asleep
        then, as soon as it wakes), and shortly after a start that finds no recent file. It shares nothing with the report jobs but the sign-in's connection."""
        scheduler.add_job(
            exporter.export, "cron", hour=EXPORT_TIME.hour, minute=EXPORT_TIME.minute, timezone=exporter.timezone, id="worklog_readiness",
            coalesce=True, max_instances=1, misfire_grace_time=18 * 3600,
        )
        now = self._now()
        if exporter.is_stale(now):
            scheduler.add_job(exporter.export, "date", run_date=now + READINESS_START_DELAY, id="worklog_readiness_start", misfire_grace_time=HOLD_AFTER_HOURS * 3600)

    def describe(self) -> list[str]:
        return self.describe_runtimes(list(self._runtimes.values()))

    @staticmethod
    def describe_runtimes(runtimes: list[ProjectRuntime]) -> list[str]:
        lines = []
        for rt in runtimes:
            c = rt.config
            state = "sources ready" if rt.source is not None else f"CANNOT START: {rt.problem}"
            lines.append(f"{c.project_id} ({c.timezone}): {state}")
            if c.report == TIMESHEET_ACTIVITY and c.timesheets is not None:
                where = f"the OneDrive of {len(c.timesheets.graph.people)} people" if c.timesheets.graph else f"the folder {c.timesheets.local_folder}"
                lines.append(f"  Timesheet activity report from {where}: daily at {c.daily_report_time} on {', '.join(c.working_days)}; weekly on {c.weekly_report_day} at {c.weekly_report_time}")
            elif c.report == AZURE_DEVOPS_ACTIVITY and c.azure_devops is not None:
                named = list(c.azure_devops.projects) or ([c.azure_devops.project] if c.azure_devops.project else [])
                scope = f"projects {', '.join(named)}" if named else "every project the Azure DevOps token can see"
                lines.append(f"  Azure DevOps activity report for {scope}: daily at {c.daily_report_time} on {', '.join(c.working_days)}; weekly on {c.weekly_report_day} at {c.weekly_report_time}")
            elif c.report == JIRA_ACTIVITY:
                scope = f"projects {', '.join(c.jira.project_keys)}" if c.jira and c.jira.project_keys else "every project the Jira account can see"
                lines.append(f"  Jira activity report for {scope}: daily at {c.daily_report_time} on {', '.join(c.working_days)}; weekly on {c.weekly_report_day} at {c.weekly_report_time}")
            elif c.report_for == "previous_day":
                lines.append(f"  reports are made the day after, about the day that has just ended in every timezone: daily at {c.daily_report_time} on {', '.join(_fire_days(c))}; weekly on {c.weekly_report_day} at {c.weekly_report_time}; sources: {', '.join(c.sources)}")
            else:
                lines.append(f"  daily at {c.daily_report_time} on {', '.join(c.working_days)}; weekly on {c.weekly_report_day} at {c.weekly_report_time}; sources: {', '.join(c.sources)}")
            where = "the alert file only" if not c.alert_channel_id else f"the alert file and Teams channel {c.alert_channel_id} (when started with --publisher teams)"
            lines.append(f"  alerts go to {where}; a missed run is reported after {c.alert_after_minutes} minutes, a report nobody decides on after {c.approval_overdue_hours} hours")
            if not c.require_approval:
                lines.append("  NO APPROVAL NEEDED: reports are posted as soon as they are made (one that is more than 6 hours late still waits for a person)")
            zones = sorted({p.timezone for p in c.people if p.timezone and p.timezone != c.timezone})
            if zones:
                lines.append(f"  people also work in: {', '.join(zones)}")
        return lines
