"""The worker writes down when each run begins, in a table of its own (DEB's ADR-032), so DEB can say
how long a run took and see one that is still going. A stand-in database in a temporary folder; the
live file is never used."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from p1.storage.db import init_db
from worklog import job
from worklog.config import parse_project_config
from worklog.runner import DAILY, WEEKLY, ProjectRuntime, RunLedger, Worker
from worklog.sources import SourceError
from worklog.testing import RecordingPublisher, make_entry, project_data

COLOMBO = ZoneInfo("Asia/Colombo")
DAY = date(2026, 10, 14)  # a Wednesday; the daily report is due at 17:30 in Colombo


def at(day, hour=0, minute=0, second=0) -> datetime:
    return datetime(2026, 10, day, hour, minute, second, tzinfo=COLOMBO)


class FixedSource:
    name = "mock"

    def __init__(self, on_fetch=None):
        self.on_fetch = on_fetch

    def fetch(self, project_id, first_day, last_day):
        if self.on_fetch:
            self.on_fetch()
        return [make_entry(day=DAY)]


class BrokenSource:
    name = "jira"

    def fetch(self, project_id, first_day, last_day):
        raise SourceError("401 unauthorized")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


def worker(db, source, *, now, publisher=None, problem=None):
    cfg = parse_project_config(project_data(project_id="a"))
    clock = {"now": now}
    w = Worker(
        [ProjectRuntime(cfg, None if problem else source, problem)],
        publisher=publisher or RecordingPublisher(),
        db_path=db,
        ledger=RunLedger(db, now=at(1)),
        now_fn=lambda: clock["now"],
    )
    return w, clock


def rows(db, table):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()


def test_the_ledger_makes_the_table_of_starts_with_the_others(db):
    RunLedger(db, now=at(1))

    with closing(sqlite3.connect(db)) as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(worklog_run_starts)")]

    assert columns == ["job_id", "scheduled_for", "started_at"]


def test_a_database_made_before_starts_were_kept_gets_the_table_and_keeps_its_runs(tmp_path):
    path = str(tmp_path / "old.db")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE worklog_runs (job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, "
            "ran_at TEXT NOT NULL, PRIMARY KEY (job_id, scheduled_for))"
        )
        conn.execute("INSERT INTO worklog_runs VALUES ('worklog_daily:a', 'due', 'ran')")
        conn.commit()

    RunLedger(path, now=at(1))

    assert rows(path, "worklog_runs") == [("worklog_daily:a", "due", "ran")]
    assert rows(path, "worklog_run_starts") == []


def test_a_run_notes_its_start_for_the_slot_it_was_due_with_the_moment_it_began(db):
    w, _ = worker(db, FixedSource(), now=at(14, 17, 31, 7))

    w.execute("a", DAILY, DAY)

    [(name, due, began)] = rows(db, "worklog_run_starts")
    assert name == "worklog_daily:a"
    assert datetime.fromisoformat(due) == at(14, 17, 30)
    assert datetime.fromisoformat(began) == at(14, 17, 31, 7)


def test_the_start_is_written_before_the_work_and_the_finish_after(db):
    seen = {}
    w, _ = worker(db, FixedSource(on_fetch=lambda: seen.update(
        starts=rows(db, "worklog_run_starts"), runs=rows(db, "worklog_runs"))), now=at(14, 17, 31))

    w.execute("a", DAILY, DAY)

    assert len(seen["starts"]) == 1 and seen["runs"] == []
    assert len(rows(db, "worklog_runs")) == 1


def test_a_failed_run_has_its_start_beside_its_failed_row(db):
    w, _ = worker(db, BrokenSource(), now=at(14, 17, 31))

    result = w.execute("a", DAILY, DAY)

    assert result.status == job.FAILED
    assert len(rows(db, "worklog_run_starts")) == 1
    assert len(rows(db, "worklog_run_errors")) == 1


def test_a_project_that_cannot_start_still_notes_that_its_run_began(db):
    w, _ = worker(db, None, now=at(14, 17, 31), problem="the secret is not set")

    w.execute("a", DAILY, DAY)

    assert len(rows(db, "worklog_run_starts")) == 1


def test_the_weekly_report_is_noted_under_its_own_job(db):
    w, _ = worker(db, FixedSource(), now=at(16, 17, 31))

    w.execute("a", WEEKLY, date(2026, 10, 16))

    assert [r[0] for r in rows(db, "worklog_run_starts")] == ["worklog_weekly:a"]


def test_the_same_slot_run_again_has_one_start_the_latest(db):
    w, clock = worker(db, BrokenSource(), now=at(14, 17, 31))
    w.execute("a", DAILY, DAY)

    clock["now"] = at(14, 18, 1)
    w.execute("a", DAILY, DAY)

    [(_job, _due, began)] = rows(db, "worklog_run_starts")
    assert datetime.fromisoformat(began) == at(14, 18, 1)


def test_a_catch_up_notes_the_slot_it_makes_up_and_when_it_really_began(db):
    w, _ = worker(db, FixedSource(), now=at(15, 8, 0, 3))

    w.catch_up()

    starts = rows(db, "worklog_run_starts")
    assert ("worklog_daily:a", at(14, 17, 30).isoformat()) == starts[0][:2]
    assert datetime.fromisoformat(starts[0][2]) == at(15, 8, 0, 3)


def test_a_report_that_is_not_due_yet_notes_no_start(db):
    w, _ = worker(db, FixedSource(), now=at(14, 12, 0))

    w.run_cycle()

    assert rows(db, "worklog_run_starts") == []


def test_a_start_that_cannot_be_written_does_not_stop_the_report(db, caplog):
    pub = RecordingPublisher()
    w, _ = worker(db, FixedSource(), now=at(14, 17, 31), publisher=pub)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE worklog_run_starts")
        conn.commit()

    with caplog.at_level(logging.WARNING):
        result = w.execute("a", DAILY, DAY)

    assert result.status == job.AWAITING_APPROVAL
    assert "start" in caplog.text and "could not be recorded" in caplog.text
