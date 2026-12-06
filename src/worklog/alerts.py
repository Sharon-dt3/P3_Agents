"""Alerts: tell a person when a report that should have appeared has not, and why.

Without this, a run that fails posts nothing and says so only in a log file, so a silent day looks the same as a quiet one. Three situations raise an alert:

  * a run failed (a source could not be read, a project could not start, something unexpected broke): reported at once, with the reason;
  * a run was due and nothing happened (the worker is stopped, or never got to it): reported once it is more than `missed_after_minutes` late;
  * a report is stuck: waiting for a decision, or approved and not sent, for more than `approval_overdue_hours`.

What an alert carries: the project, which report, the day, when it was due and a short reason with web addresses removed. Never a person's
name, a number of hours, or any report text. That is why an alert needs no approval: it says nothing about anyone's work.

Each problem is announced once. A problem is a fixed fact (this run, at this time, did not happen), so its key never changes, and a problem
that is fixed simply stops being found. Every alert is written to a local alert file. It is also posted to Teams only when the worker was
started with the Teams publisher and the project names an `alerts.channel`.

A stopped worker cannot announce that it is stopped, so the same check runs on its own: `run_worklog_worker.py --health` needs no credentials
and can be scheduled from another machine that can see the same database.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from spine.approval.kill_switch import kill_switch_pressed
from spine.approval.proposals import APPROVED, PENDING

from worklog import approval
from worklog.audit import scrub
from worklog.config import ProjectConfig

logger = logging.getLogger(__name__)

RUN_FAILED = "run_failed"
RUN_MISSED = "run_missed"
WAITING = "waiting_for_approval"
NOT_SENT = "approved_not_sent"
MAX_POST_ATTEMPTS = 6  # a Teams post that keeps failing is tried for about an hour, then left to the log


@dataclass(frozen=True)
class Alert:
    key: str
    kind: str
    project_id: str
    text: str


@dataclass(frozen=True)
class Outcome:
    """What was done for one alert on this pass. Alerts already delivered earlier are not listed again."""

    alert: Alert
    logged: bool  # written to the local alert file now
    posted: bool | None  # True posted, False tried and failed, None not attempted (no Teams, or no alerts channel)
    note: str = ""


def _clock(moment: datetime, config: ProjectConfig) -> str:
    return f"{moment.astimezone(ZoneInfo(config.timezone)).strftime('%Y-%m-%d %H:%M')} ({config.timezone})"


def _run_command(config: ProjectConfig, kind: str, day: str) -> str:
    return f"scripts/run_worklog_worker.py --once --project {config.project_id} --kind {kind} --date {day}"


def failed_alert(config: ProjectConfig, kind: str, day: str, due: datetime, reason: str) -> Alert:
    text = (
        f"**Work-record agent: the {kind} report for {config.project_id} did not run**\n"
        f"It was due {_clock(due, config)}. Nothing was posted.\n"
        f"Reason: {scrub(reason)}\n"
        f"It is tried again the next time the worker starts. To try it now: {_run_command(config, kind, day)}"
    )
    return Alert(f"{RUN_FAILED}:{config.project_id}:{kind}:{due.isoformat()}", RUN_FAILED, config.project_id, text)


def missed_alert(config: ProjectConfig, kind: str, day: str, due: datetime, late: timedelta) -> Alert:
    hours, minutes = divmod(int(late.total_seconds() // 60), 60)
    how_late = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"
    text = (
        f"**Work-record agent: the {kind} report for {config.project_id} has not run**\n"
        f"It was due {_clock(due, config)} and nothing has happened {how_late} later, so nothing was posted.\n"
        "The worker may be stopped, or this project may not be able to start. Check that the worker is running.\n"
        f"When it starts it makes this run up if it is still inside the catch-up window. To run it now: {_run_command(config, kind, day)}"
    )
    return Alert(f"{RUN_MISSED}:{config.project_id}:{kind}:{due.isoformat()}", RUN_MISSED, config.project_id, text)


def _created(report: approval.ReportSummary) -> datetime:
    moment = datetime.fromisoformat(report.created_at)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def approval_alerts(db_path: str | Path, configs: Iterable[ProjectConfig], now: datetime) -> list[Alert]:
    """Reports that have been stuck longer than their project allows: waiting for a decision, or approved and never sent."""
    by_project = {c.project_id: c for c in configs}
    alerts: list[Alert] = []
    for status, kind in ((PENDING, WAITING), (APPROVED, NOT_SENT)):
        for report in approval.list_reports(db_path, status=status):
            config = by_project.get(report.project_id)
            if config is None:
                continue
            age = now - _created(report)
            if age < timedelta(hours=config.approval_overdue_hours):
                continue
            short = report.proposal_id[:8]
            hours = int(age.total_seconds() // 3600)
            if kind == WAITING:
                headline = f"**Work-record agent: a {report.kind} report for {config.project_id} is waiting for approval**"
                body = f"The report for {report.day} was prepared {hours} hours ago. Nobody has approved or rejected it, so it has not been posted."
            else:
                headline = f"**Work-record agent: an approved {report.kind} report for {config.project_id} was not sent**"
                body = f"The report for {report.day} was approved but the send did not go through ({hours} hours ago). Approve it again to retry."
            text = f"{headline}\n{body}\nDecide on the approvals page, or with scripts/worklog_approve.py (report id {short})."
            alerts.append(Alert(f"{kind}:{report.proposal_id}", kind, config.project_id, text))
    return alerts


class AlertStore:
    """What the alert system remembers, in the same database as the reports: why each failed run failed, when each project was first seen,
    and which alerts were already delivered."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = str(db_path)
        with closing(sqlite3.connect(self._path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS worklog_run_errors (job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (job_id, scheduled_for))")
            conn.execute("CREATE TABLE IF NOT EXISTS worklog_projects (project_id TEXT PRIMARY KEY, first_seen TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS worklog_alerts (alert_key TEXT PRIMARY KEY, kind TEXT NOT NULL, project_id TEXT NOT NULL, raised_at TEXT NOT NULL, "
                "logged_at TEXT, posted_at TEXT, post_attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)"
            )
            conn.commit()

    def _run(self, sql: str, args: tuple[Any, ...] = ()) -> None:
        with closing(sqlite3.connect(self._path)) as conn:
            conn.execute(sql, args)
            conn.commit()

    def _one(self, sql: str, args: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
        with closing(sqlite3.connect(self._path)) as conn:
            return conn.execute(sql, args).fetchone()

    def record_failure(self, job_id: str, scheduled_for: datetime, detail: str, at: datetime) -> None:
        self._run(
            "INSERT OR REPLACE INTO worklog_run_errors (job_id, scheduled_for, detail, at) VALUES (?, ?, ?, ?)",
            (job_id, scheduled_for.isoformat(), scrub(detail), at.isoformat()),
        )

    def failure_for(self, job_id: str, scheduled_for: datetime) -> str | None:
        row = self._one("SELECT detail FROM worklog_run_errors WHERE job_id = ? AND scheduled_for = ?", (job_id, scheduled_for.isoformat()))
        return row[0] if row else None

    def first_seen(self, project_id: str, now: datetime) -> datetime:
        """When this project was first loaded. A project added today is not 'late' for a run that was due before it existed."""
        self._run("INSERT OR IGNORE INTO worklog_projects (project_id, first_seen) VALUES (?, ?)", (project_id, now.isoformat()))
        row = self._one("SELECT first_seen FROM worklog_projects WHERE project_id = ?", (project_id,))
        return datetime.fromisoformat(row[0]) if row else now

    def state(self, key: str) -> tuple[bool, bool, int] | None:
        """(written to the local file, posted to Teams, post attempts) for an alert, or None if it was never seen."""
        row = self._one("SELECT logged_at, posted_at, post_attempts FROM worklog_alerts WHERE alert_key = ?", (key,))
        return None if row is None else (row[0] is not None, row[1] is not None, int(row[2]))

    def see(self, alert: Alert, now: datetime) -> None:
        self._run(
            "INSERT OR IGNORE INTO worklog_alerts (alert_key, kind, project_id, raised_at) VALUES (?, ?, ?, ?)",
            (alert.key, alert.kind, alert.project_id, now.isoformat()),
        )

    def mark_logged(self, key: str, now: datetime) -> None:
        self._run("UPDATE worklog_alerts SET logged_at = ? WHERE alert_key = ?", (now.isoformat(), key))

    def mark_posted(self, key: str, now: datetime) -> None:
        self._run("UPDATE worklog_alerts SET posted_at = ?, post_attempts = post_attempts + 1, last_error = NULL WHERE alert_key = ?", (now.isoformat(), key))

    def mark_post_failed(self, key: str, error: str) -> None:
        self._run("UPDATE worklog_alerts SET post_attempts = post_attempts + 1, last_error = ? WHERE alert_key = ?", (scrub(error), key))

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self._path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM worklog_alerts ORDER BY raised_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


class AlertDelivery:
    """Writes each new alert to a local file and, in Teams mode, posts it to the project's alerts channel. Safe to call as often as you like."""

    def __init__(self, store: AlertStore, log_path: str | Path, publisher: Any | None = None) -> None:
        self._store = store
        self._log = Path(log_path)
        self._publisher = publisher

    @property
    def posts_to_teams(self) -> bool:
        return self._publisher is not None

    def deliver(self, alerts: Iterable[Alert], channels: dict[str, str | None], now: datetime) -> list[Outcome]:
        outcomes: list[Outcome] = []
        for alert in alerts:
            self._store.see(alert, now)
            logged_before, posted_before, attempts = self._store.state(alert.key) or (False, False, 0)
            logged_now = False
            if not logged_before:
                self._write_local(alert, now)
                self._store.mark_logged(alert.key, now)
                logged_now = True
            channel = channels.get(alert.project_id)
            posted: bool | None = None
            note = ""
            if self._publisher is not None and channel and not posted_before and attempts < MAX_POST_ATTEMPTS and kill_switch_pressed():
                # DEB's kill switch (PL-04): it is in the alert file, and no try is counted, so all six are left for later.
                note = "the kill switch is pressed, so it is in the alert file only and will be posted once it is released"
            elif self._publisher is not None and channel and not posted_before and attempts < MAX_POST_ATTEMPTS:
                try:
                    self._publisher.post_channel_message(channel, alert.text)
                except Exception as exc:  # noqa: BLE001 -- any failure to post is recorded and retried; the alert is already in the local file
                    detail = scrub(f"{type(exc).__name__}: {exc}")
                    self._store.mark_post_failed(alert.key, detail)
                    logger.error("worklog alert %s could not be posted to Teams (attempt %d of %d): %s", alert.kind, attempts + 1, MAX_POST_ATTEMPTS, detail)
                    posted, note = False, f"could not be posted to Teams: {detail}"
                else:
                    self._store.mark_posted(alert.key, now)
                    posted = True
            elif self._publisher is not None and not channel and logged_now:
                note = "no alerts channel is set for this project, so it is in the alert file only"
            if logged_now or posted is not None:
                outcomes.append(Outcome(alert, logged_now, posted, note))
        return outcomes

    def _write_local(self, alert: Alert, now: datetime) -> None:
        self._log.parent.mkdir(parents=True, exist_ok=True)
        stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds")
        with self._log.open("a", encoding="utf-8") as handle:
            handle.write(f"\n===== {stamp} ALERT {alert.kind} {alert.project_id} =====\n{alert.text}\n")
        logger.warning("worklog alert %s for project %s: %s", alert.kind, alert.project_id, alert.text.splitlines()[0].strip("*"))
