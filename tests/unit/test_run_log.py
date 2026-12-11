"""P1's own record of its scheduled runs, for DEB (PL-13, PL-14).

Each live runner keeps two small tables in the shared live database, named after the runner, because
two runners share that file and DEB reads a table whole. A run is the slot it was due for ("the daily
digest due today at 17:30"), not the moment it ran, so a digest that goes out late by catch-up is the
same run as the one that was due. Stand-in databases in a temporary folder; the live file is never used.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from p1.config.schema import ChannelConfig
from p1.run_log import RunLog, due_day

COLOMBO_EVENING = datetime(2026, 12, 6, 12, 5, tzinfo=timezone.utc)  # 17:35 in Colombo


def make_config(**overrides) -> ChannelConfig:
    defaults = {
        "channel_id": "19:stand-in@thread.tacv2",
        "display_name": "Stand-in",
        "roster": ["alice"],
        "update_window_start": time(9, 0),
        "update_window_end": time(16, 0),
        "timezone": "Asia/Colombo",
        "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "daily_digest_time": time(17, 30),
        "weekly_digest_day": "Fri",
        "weekly_digest_time": time(17, 45),
        "channel_owner_id": "alice",
    }
    defaults.update(overrides)
    return ChannelConfig(**defaults)


@pytest.fixture
def db(tmp_path: Path) -> str:
    return str(tmp_path / "live.db")


def rows(db: str, table: str) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()


def test_each_runner_has_its_own_three_tables_named_after_it(db):
    RunLog(db, "p1-agent-test").create()
    RunLog(db, "teams-agent-test").create()

    with closing(sqlite3.connect(db)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    assert names == {
        "p1_agent_test_runs", "p1_agent_test_run_errors", "p1_agent_test_run_starts",
        "teams_agent_test_runs", "teams_agent_test_run_errors", "teams_agent_test_run_starts",
    }


def test_creating_the_tables_again_changes_nothing(db):
    log = RunLog(db, "p1-agent-test")
    log.create()
    log.record("digest", make_config(), now=COLOMBO_EVENING)

    log.create()

    assert len(rows(db, "p1_agent_test_runs")) == 1


def test_a_runner_name_that_is_not_a_plain_name_is_refused_so_it_cannot_reach_a_query():
    with pytest.raises(ValueError, match="not a plain name"):
        RunLog("unused.db", "p1; drop table x")


@pytest.mark.parametrize(
    ("kind", "job", "due_hour_minute"),
    [("digest", "daily-digest", "17:30"), ("weekly", "weekly-rollup", "17:45"), ("nudge", "nudge-and-escalation", "16:00")],
)
def test_a_run_is_recorded_for_the_slot_it_was_due_in_the_channels_own_time(db, kind, job, due_hour_minute):
    log = RunLog(db, "p1-agent-test")
    log.create()

    log.record(kind, make_config(), now=COLOMBO_EVENING)

    [(name, due, ran)] = rows(db, "p1_agent_test_runs")
    assert name == job
    assert due == f"2026-12-06T{due_hour_minute}:00+05:30"
    assert datetime.fromisoformat(ran) == COLOMBO_EVENING


def test_the_slot_follows_the_channels_calendar_day_not_utc(db):
    log = RunLog(db, "p1-agent-test")
    log.create()
    just_after_midnight_in_colombo = datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc)  # 00:30 on the 7th there

    log.record("digest", make_config(), now=just_after_midnight_in_colombo)

    assert rows(db, "p1_agent_test_runs")[0][1] == "2026-12-07T17:30:00+05:30"


def test_the_same_slot_recorded_twice_is_one_run(db):
    log = RunLog(db, "p1-agent-test")
    log.create()

    log.record("digest", make_config(), now=COLOMBO_EVENING)
    log.record("digest", make_config(), now=COLOMBO_EVENING.replace(hour=13))

    assert len(rows(db, "p1_agent_test_runs")) == 1


def test_a_failed_run_is_recorded_with_why_and_it_is_short(db):
    log = RunLog(db, "p1-agent-test")
    log.create()

    log.record("digest", make_config(), failure=RuntimeError("timed out " + "x" * 900), now=COLOMBO_EVENING)

    assert rows(db, "p1_agent_test_runs") == []
    [(name, due, detail, at)] = rows(db, "p1_agent_test_run_errors")
    assert (name, due) == ("daily-digest", "2026-12-06T17:30:00+05:30")
    assert detail.startswith("RuntimeError: timed out")
    assert len(detail) <= 300
    assert datetime.fromisoformat(at) == COLOMBO_EVENING


def test_recording_never_raises_and_says_so_when_the_database_cannot_be_written(tmp_path):
    said: list[str] = []
    log = RunLog(str(tmp_path / "no" / "such" / "folder" / "live.db"), "p1-agent-test", log=said.append)

    log.record("digest", make_config(), now=COLOMBO_EVENING)  # must not raise

    assert any("could not be recorded" in line for line in said)


def test_a_kind_it_does_not_know_is_a_mistake_in_the_code_and_is_not_hidden(db):
    log = RunLog(db, "p1-agent-test")
    log.create()

    with pytest.raises(KeyError):
        log.record("ingest", make_config(), now=COLOMBO_EVENING)


# --- when a run began (ADR-032 in DEB): a third table, written as the run starts -----------

LATER = datetime(2026, 12, 6, 12, 6, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("kind", "job", "due_hour_minute"),
    [("digest", "daily-digest", "17:30"), ("weekly", "weekly-rollup", "17:45"), ("nudge", "nudge-and-escalation", "16:00")],
)
def test_a_start_is_recorded_for_the_slot_with_the_moment_it_began(db, kind, job, due_hour_minute):
    log = RunLog(db, "p1-agent-test")
    log.create()

    log.start(kind, make_config(), now=COLOMBO_EVENING)

    [(name, due, began)] = rows(db, "p1_agent_test_run_starts")
    assert name == job
    assert due == f"2026-12-06T{due_hour_minute}:00+05:30"
    assert datetime.fromisoformat(began) == COLOMBO_EVENING
    assert rows(db, "p1_agent_test_runs") == []  # a start is not a finished run


def test_a_slot_that_begins_again_has_one_start_the_latest(db):
    log = RunLog(db, "p1-agent-test")
    log.create()

    log.start("digest", make_config(), now=COLOMBO_EVENING)
    log.start("digest", make_config(), now=LATER)

    [(_job, _due, began)] = rows(db, "p1_agent_test_run_starts")
    assert datetime.fromisoformat(began) == LATER


def test_the_start_of_one_runner_is_not_the_start_of_the_other(db):
    first, second = RunLog(db, "p1-agent-test"), RunLog(db, "teams-agent-test")
    first.create()
    second.create()

    first.start("digest", make_config(), now=COLOMBO_EVENING)

    assert rows(db, "teams_agent_test_run_starts") == []


def test_a_start_does_not_disturb_the_finished_row_that_follows(db):
    log = RunLog(db, "p1-agent-test")
    log.create()

    log.start("digest", make_config(), now=COLOMBO_EVENING)
    log.record("digest", make_config(), now=LATER)

    assert len(rows(db, "p1_agent_test_run_starts")) == 1
    assert len(rows(db, "p1_agent_test_runs")) == 1


def test_starting_never_raises_and_says_so_when_the_database_cannot_be_written(tmp_path):
    said: list[str] = []
    log = RunLog(str(tmp_path / "no" / "such" / "folder" / "live.db"), "p1-agent-test", log=said.append)

    log.start("digest", make_config(), now=COLOMBO_EVENING)  # must not raise

    assert any("start" in line and "could not be recorded" in line for line in said)


def test_a_database_made_before_starts_gets_the_table_when_created_again(db):
    with closing(sqlite3.connect(db)) as conn:  # what the runner made before this change
        conn.execute(
            "CREATE TABLE p1_agent_test_runs (job_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, "
            "ran_at TEXT NOT NULL, PRIMARY KEY (job_id, scheduled_for))"
        )
        conn.execute("INSERT INTO p1_agent_test_runs VALUES ('daily-digest', 'due', 'ran')")
        conn.commit()

    RunLog(db, "p1-agent-test").create()

    assert rows(db, "p1_agent_test_runs") == [("daily-digest", "due", "ran")]
    assert rows(db, "p1_agent_test_run_starts") == []


def test_a_kind_it_does_not_know_is_not_hidden_when_starting_either(db):
    log = RunLog(db, "p1-agent-test")
    log.create()

    with pytest.raises(KeyError):
        log.start("ingest", make_config(), now=COLOMBO_EVENING)


# ------------------------------------------------ the day a run was due, which a late or retried run keeps


def test_a_run_can_be_recorded_for_a_day_other_than_the_one_it_is_recorded_on(db):
    log = RunLog(db, "p1-agent-test")
    log.create()
    after_midnight = datetime(2026, 12, 11, 4, 42, tzinfo=timezone.utc)  # 10:12 on the 11th in Colombo

    log.record("digest", make_config(), now=after_midnight, day=date(2026, 12, 10))
    log.start("digest", make_config(), now=after_midnight, day=date(2026, 12, 10))

    [(_job, due, ran)] = rows(db, "p1_agent_test_runs")
    [(_job2, start_due, began)] = rows(db, "p1_agent_test_run_starts")
    assert due == start_due == "2026-12-10T17:30:00+05:30"
    assert datetime.fromisoformat(ran) == datetime.fromisoformat(began) == after_midnight  # when it ran is still the clock


@pytest.mark.parametrize(
    ("kind", "local", "expected"),
    [
        ("digest", datetime(2026, 12, 10, 17, 30, tzinfo=ZoneInfo("Asia/Colombo")), date(2026, 12, 10)),  # at the time
        ("digest", datetime(2026, 12, 10, 19, 32, tzinfo=ZoneInfo("Asia/Colombo")), date(2026, 12, 10)),  # two hours late
        ("digest", datetime(2026, 12, 11, 0, 5, tzinfo=ZoneInfo("Asia/Colombo")), date(2026, 12, 10)),  # past midnight: still the 10th
        ("digest", datetime(2026, 12, 11, 17, 29, tzinfo=ZoneInfo("Asia/Colombo")), date(2026, 12, 10)),  # a minute before the next
        ("weekly", datetime(2026, 12, 11, 17, 46, tzinfo=ZoneInfo("Asia/Colombo")), date(2026, 12, 11)),
    ],
)
def test_the_day_a_run_was_due_is_that_of_the_latest_slot_at_or_before_now(kind, local, expected):
    assert due_day(kind, make_config(), local.astimezone(timezone.utc)) == expected


def test_the_day_a_run_was_due_is_read_in_the_channels_own_time_not_utc():
    just_after_midnight_in_colombo = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)  # 00:30 on the 11th there

    assert due_day("digest", make_config(), just_after_midnight_in_colombo) == date(2026, 12, 10)
