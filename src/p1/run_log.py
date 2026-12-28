"""P1's own record of its scheduled runs, so DEB can say what ran, what failed and what was missed.

P1 used to keep no table of its runs, only its products (a digest and when it was published), so DEB
could show no last run and could not call a run missed. Each live runner now writes three small tables in
the live database, named after the runner (two runners share the file and DEB reads a table whole):

    <runner>_runs        job_id, scheduled_for, ran_at      -- the run finished
    <runner>_run_errors  job_id, scheduled_for, detail, at  -- the run was given up on
    <runner>_run_starts  job_id, scheduled_for, started_at  -- the run began (DEB's ADR-032)

The start is what lets DEB say how long a run took and see one that is still going. A slot that begins
again (a failed digest made up by catch-up) has one start, the latest; DEB reads a start later than the
last end as a new attempt.

A run is the slot it was due for (the daily digest due today at the channel's `daily_digest_time`), not the
moment it ran, so a digest that goes out late through catch-up is the same run as the one that was due.
`job_id` is the name of the schedule in the runner's DEB manifest. A failed slot that is made up later has
both rows; DEB takes the later one.

Only the three jobs that run at a set time are recorded. The five-minute ingest poll and catch-up check
are not: a poll that does not run shows as a runner whose heartbeat went quiet, which DEB already names.

Writing the record must never be the reason a digest or nudge does not go out, so `record` catches and
says what went wrong instead of raising.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from p1.config.schema import ChannelConfig

SLOTS: dict[str, tuple[str, str]] = {
    "digest": ("daily-digest", "daily_digest_time"),
    "weekly": ("weekly-rollup", "weekly_digest_time"),
    "nudge": ("nudge-and-escalation", "update_window_end"),
}
"""What each kind of run is called in the runner's DEB manifest, and which time of the channel's config
it is due at."""

DETAIL_LENGTH = 300
_PLAIN_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


class RunLog:
    def __init__(self, db_path: str, runner: str, *, log: Callable[[str], None] = print) -> None:
        if not _PLAIN_NAME.match(runner):
            raise ValueError(f"{runner!r} is not a plain name, so it cannot name a table")
        stem = runner.replace("-", "_")
        self._db = db_path
        self._finished = f"{stem}_runs"
        self._failed = f"{stem}_run_errors"
        self._starts = f"{stem}_run_starts"
        self._say = log

    def create(self) -> None:
        """Make the three tables if they are not there. Done when the runner starts, so DEB can read
        them before the first run is recorded, and a database made before starts were kept gets its
        table."""
        with closing(sqlite3.connect(self._db)) as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._finished} "
                "(job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, ran_at TEXT NOT NULL, "
                "PRIMARY KEY (job_id, scheduled_for))"
            )
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._failed} "
                "(job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL, "
                "PRIMARY KEY (job_id, scheduled_for))"
            )
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._starts} "
                "(job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, started_at TEXT NOT NULL, "
                "PRIMARY KEY (job_id, scheduled_for))"
            )
            conn.commit()

    def record(
        self,
        kind: str,
        config: ChannelConfig,
        *,
        failure: BaseException | None = None,
        now: datetime | None = None,
        day: date | None = None,
    ) -> None:
        """Record that the run of this kind finished, or, with `failure`, that it was given up on. It is the
        run due `day`, or today's when no day is given: a run that goes on past midnight, or is retried after
        it, passes the day it was due for (`due_day`). An unknown `kind` is a mistake in the code and raises;
        nothing else does."""
        job, due = _slot(kind, config, now or datetime.now(timezone.utc), day)
        at = (now or datetime.now(timezone.utc)).isoformat()
        if failure is None:
            statement = f"INSERT OR REPLACE INTO {self._finished} (job_id, scheduled_for, ran_at) VALUES (?, ?, ?)"
            self._write(job, "run", statement, (job, due.isoformat(), at))
        else:
            statement = (
                f"INSERT OR REPLACE INTO {self._failed} (job_id, scheduled_for, detail, at) VALUES (?, ?, ?, ?)"
            )
            self._write(job, "run", statement, (job, due.isoformat(), _detail(failure), at))

    def start(
        self, kind: str, config: ChannelConfig, *, now: datetime | None = None, day: date | None = None
    ) -> None:
        """Record that the run of this kind (the one due `day`, or today's) has begun. Call it as the run
        starts, before its work. An unknown `kind` is a mistake in the code and raises; nothing else does."""
        job, due = _slot(kind, config, now or datetime.now(timezone.utc), day)
        began = (now or datetime.now(timezone.utc)).isoformat()
        statement = f"INSERT OR REPLACE INTO {self._starts} (job_id, scheduled_for, started_at) VALUES (?, ?, ?)"
        self._write(job, "start", statement, (job, due.isoformat(), began))

    def has_failed(self, kind: str, config: ChannelConfig, *, now: datetime | None = None) -> bool:
        """Whether today's run of this kind is on record as failed. False when that cannot be read."""
        job, due = _slot(kind, config, now or datetime.now(timezone.utc))
        try:
            with closing(sqlite3.connect(self._db)) as conn:
                query = f"SELECT 1 FROM {self._failed} WHERE job_id = ? AND scheduled_for = ?"
                return conn.execute(query, (job, due.isoformat())).fetchone() is not None
        except (sqlite3.Error, OSError) as error:
            self._say(f"[run-log] the {job} run could not be read -- {type(error).__name__}: {error}")
            return False

    def retry_began(self, kind: str, config: ChannelConfig, *, now: datetime | None = None) -> None:
        """A catch-up is about to try today's run. After a failure the start is left as it was, so that
        however often it is tried and fails, DEB holds one failed run and not one for each try."""
        if not self.has_failed(kind, config, now=now):
            self.start(kind, config, now=now)

    def retry_ended(
        self, kind: str, config: ChannelConfig, *, failure: BaseException | None = None, now: datetime | None = None
    ) -> None:
        """How the catch-up's try ended. A success after a failure gets its own start, so that the failure
        stays on DEB's record, shown as made up."""
        if failure is None and self.has_failed(kind, config, now=now):
            self.start(kind, config, now=now)
        self.record(kind, config, failure=failure, now=now)

    def _write(self, job: str, what: str, statement: str, values: tuple) -> None:
        try:
            with closing(sqlite3.connect(self._db)) as conn:
                conn.execute(statement, values)
                conn.commit()
        except (sqlite3.Error, OSError) as error:
            self._say(f"[run-log] the {job} {what} could not be recorded -- {type(error).__name__}: {error}")


def due_day(kind: str, config: ChannelConfig, now: datetime) -> date:
    """The day of the run of this kind that was due most recently at or before `now`, in the channel's own
    time: today's when its time has come, yesterday's when it has not (a job that begins before its time
    today can only be the one still going from yesterday). A job reads this once, when it begins, so that
    its retries, which may fall after midnight, still belong to the day it was due."""
    _, attribute = SLOTS[kind]
    local = now.astimezone(ZoneInfo(config.timezone))
    return local.date() if local.time() >= getattr(config, attribute) else local.date() - timedelta(days=1)


def _slot(kind: str, config: ChannelConfig, now: datetime, day: date | None = None):
    job, attribute = SLOTS[kind]
    zone = ZoneInfo(config.timezone)
    day = day or now.astimezone(zone).date()
    return job, datetime.combine(day, getattr(config, attribute), tzinfo=zone)


def _detail(failure: BaseException) -> str:
    return f"{type(failure).__name__}: {failure}"[:DETAIL_LENGTH]
