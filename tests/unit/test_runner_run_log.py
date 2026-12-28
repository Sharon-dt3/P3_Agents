"""The live runners write P1's run record (p1.run_log): the scheduled digest, the weekly roll-up and the
nudge tick each leave one row for the slot they were due for, a failure only once the retries are used
up, and a catch-up that sends a missed digest settles that slot. Both runners share the code, so every
test runs against both. A stand-in database in a temporary folder; the live file is never used.
"""

from __future__ import annotations

import importlib
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from p1.config.schema import ChannelConfig
from p1.run_log import RunLog

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

RUNNERS = [
    ("live_runner_p1_agent_test", "p1-agent-test", "p1_agent_test"),
    ("live_runner_teams_agent_test", "teams-agent-test", "teams_agent_test"),
]


def make_config() -> ChannelConfig:
    return ChannelConfig(
        channel_id="19:stand-in@thread.tacv2", display_name="Stand-in", roster=["alice"],
        update_window_start=time(9, 0), update_window_end=time(16, 0), timezone="Asia/Colombo",
        working_days=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        daily_digest_time=time(17, 30), weekly_digest_day="Fri", weekly_digest_time=time(17, 45),
        channel_owner_id="alice",
    )


@pytest.fixture(params=RUNNERS, ids=[r[1] for r in RUNNERS])
def stand(request, tmp_path, monkeypatch):
    module, name, stem = request.param
    runner = importlib.import_module(module)
    lines: list[str] = []
    monkeypatch.setattr(runner, "_log", lines.append)
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    db = str(tmp_path / "live.db")
    log = RunLog(db, name, log=lines.append)
    log.create()
    monkeypatch.setattr(runner, "_RUN_LOG", log)
    return SimpleNamespace(runner=runner, db=db, stem=stem, lines=lines)


def rows(stand, table: str) -> list[tuple]:
    with closing(sqlite3.connect(stand.db)) as conn:
        return conn.execute(f"SELECT * FROM {stand.stem}_{table} ORDER BY 1, 2").fetchall()


def ok(**_):
    return SimpleNamespace(date="2026-12-06", status="published", detail="sent")


def boom(**_):
    raise RuntimeError("Ollama request failed: timed out")


def catch_up_of(job):
    """Stands in for run_missed_publishing with an overdue digest, telling the runner what it does."""

    def run(*, started, ended, **_):
        started("digest")
        try:
            result = job()
        except Exception as exc:
            ended("digest", exc)
            raise
        ended("digest", None)
        return [("digest", result)]

    return run


def test_a_digest_that_ran_leaves_one_finished_row_for_its_slot(stand):
    stand.runner._run_with_retries("digest", ok, {"config": make_config()})

    [(job, due, _ran)] = rows(stand, "runs")
    assert job == "daily-digest"
    assert due.endswith("T17:30:00+05:30")
    assert rows(stand, "run_errors") == []


def test_the_weekly_roll_up_is_recorded_under_its_own_name(stand):
    stand.runner._run_with_retries("weekly", ok, {"config": make_config()})

    assert [r[0] for r in rows(stand, "runs")] == ["weekly-rollup"]


def test_a_job_that_gives_up_is_one_failed_row_not_one_for_each_attempt(stand):
    stand.runner._run_with_retries("digest", boom, {"config": make_config()})

    assert rows(stand, "runs") == []
    [(job, _due, detail, _at)] = rows(stand, "run_errors")
    assert job == "daily-digest"
    assert detail.startswith("RuntimeError: Ollama request failed")


def test_a_job_that_fails_and_then_succeeds_on_a_retry_is_not_recorded_as_failed(stand):
    attempts = []

    def flaky(**kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("timed out")
        return ok()

    stand.runner._run_with_retries("digest", flaky, {"config": make_config()})

    assert len(rows(stand, "runs")) == 1
    assert rows(stand, "run_errors") == []


def test_a_catch_up_that_sends_the_missed_digest_settles_its_slot(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "run_missed_publishing", catch_up_of(ok))

    stand.runner._catch_up(config=make_config())

    assert [r[0] for r in rows(stand, "runs")] == ["daily-digest"]


def test_a_catch_up_with_nothing_overdue_records_nothing(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "run_missed_publishing", lambda **kw: [])

    stand.runner._catch_up(config=make_config())

    assert rows(stand, "runs") == []


def test_a_catch_up_that_fails_before_any_job_starts_records_nothing(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "run_missed_publishing", boom)

    stand.runner._catch_up(config=make_config())

    assert rows(stand, "runs") == [] and rows(stand, "run_errors") == []


def test_a_late_digest_that_will_not_send_is_one_failed_run_however_often_it_is_tried(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "run_missed_publishing", catch_up_of(boom))

    stand.runner._catch_up(config=make_config())
    (first_start,), (first_error,) = rows(stand, "run_starts"), rows(stand, "run_errors")
    assert first_error[0] == "daily-digest" and "timed out" in first_error[2]
    stand.runner._catch_up(config=make_config())

    assert rows(stand, "run_starts") == [first_start]  # the same start, so DEB sees the same run
    assert len(rows(stand, "run_errors")) == 1 and rows(stand, "runs") == []


def test_a_late_digest_that_sends_after_failing_starts_afresh_so_the_failure_stays_on_record(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "run_missed_publishing", catch_up_of(boom))
    stand.runner._catch_up(config=make_config())
    (failed_start,) = rows(stand, "run_starts")
    monkeypatch.setattr(stand.runner, "run_missed_publishing", catch_up_of(ok))

    stand.runner._catch_up(config=make_config())

    (start,), (done,) = rows(stand, "run_starts"), rows(stand, "runs")
    assert failed_start[2] < start[2] <= done[2]


class _Store:
    def get_effective_config(self, *args, **kwargs):
        return make_config()


def _tick(stand, monkeypatch, *, nudge=lambda *a, **k: [], escalation=lambda *a, **k: []):
    monkeypatch.setattr(stand.runner, "ChannelConfigStore", _Store)
    monkeypatch.setattr(stand.runner, "run_nudge_job", nudge)
    monkeypatch.setattr(stand.runner, "run_escalation_job", escalation)
    stand.runner._run_nudges_and_escalations(publisher=None, db_path=stand.db)


def test_a_nudge_tick_that_ran_is_one_finished_row(stand, monkeypatch):
    _tick(stand, monkeypatch)

    assert [r[0] for r in rows(stand, "runs")] == ["nudge-and-escalation"]
    assert rows(stand, "run_errors") == []


def test_a_nudge_tick_whose_nudges_failed_is_a_failed_row(stand, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the people list could not be read")

    _tick(stand, monkeypatch, nudge=broken)

    [(job, _due, detail, _at)] = rows(stand, "run_errors")
    assert job == "nudge-and-escalation"
    assert "the people list could not be read" in detail
    assert rows(stand, "runs") == []


def test_a_nudge_tick_whose_escalation_failed_is_a_failed_row_too(stand, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("escalation failed")

    _tick(stand, monkeypatch, escalation=broken)

    assert [r[0] for r in rows(stand, "run_errors")] == ["nudge-and-escalation"]


def test_a_nudge_tick_that_could_not_load_its_config_records_nothing_so_deb_calls_it_missed(stand, monkeypatch):
    class _Broken:
        def get_effective_config(self, *args, **kwargs):
            raise RuntimeError("config store unreachable")

    monkeypatch.setattr(stand.runner, "ChannelConfigStore", _Broken)

    # with no config the slot's time is not known, so nothing is written; the run shows as missed
    stand.runner._run_nudges_and_escalations(publisher=None, db_path=stand.db)

    assert rows(stand, "runs") == [] and rows(stand, "run_errors") == []


def test_without_a_run_log_the_jobs_run_as_before(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "_RUN_LOG", None)

    stand.runner._run_with_retries("digest", ok, {"config": make_config()})

    assert rows(stand, "runs") == []
    assert any("published" in line for line in stand.lines)


def test_a_database_that_cannot_be_written_does_not_stop_the_digest(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "_RUN_LOG", RunLog("/no/such/folder/live.db", "p1-agent-test", log=stand.lines.append))
    sent = []

    stand.runner._run_with_retries("digest", lambda **kw: sent.append(1) or ok(), {"config": make_config()})

    assert sent == [1]
    assert any("could not be recorded" in line for line in stand.lines)


def test_the_time_it_ran_is_the_clock_time_with_its_timezone(stand):
    stand.runner._run_with_retries("digest", ok, {"config": make_config()})

    [(_job, _due, ran)] = rows(stand, "runs")
    assert datetime.fromisoformat(ran).tzinfo is not None
    assert abs((datetime.now(timezone.utc) - datetime.fromisoformat(ran)).total_seconds()) < 60


# --- when each run began (DEB's ADR-032) ---------------------------------------------------

def test_a_digest_leaves_its_start_before_its_work_and_its_finish_after(stand):
    seen = {}

    def job(**_):
        seen["starts"], seen["finished"] = rows(stand, "run_starts"), rows(stand, "runs")
        return ok()

    stand.runner._run_with_retries("digest", job, {"config": make_config()})

    [(name, due, began)] = seen["starts"]
    assert (name, due.endswith("T17:30:00+05:30")) == ("daily-digest", True)
    assert seen["finished"] == []  # when the work began, nothing had finished
    assert abs((datetime.now(timezone.utc) - datetime.fromisoformat(began)).total_seconds()) < 60
    assert len(rows(stand, "runs")) == 1


def test_the_retries_of_one_digest_are_one_start_not_one_for_each_attempt(stand, monkeypatch):
    starts = []
    monkeypatch.setattr(stand.runner._RUN_LOG, "start", lambda *a, **k: starts.append(a))

    stand.runner._run_with_retries("digest", boom, {"config": make_config()})

    assert len(starts) == 1


def test_a_job_that_gives_up_still_has_its_start_beside_the_failed_row(stand):
    stand.runner._run_with_retries("digest", boom, {"config": make_config()})

    assert len(rows(stand, "run_starts")) == 1
    assert len(rows(stand, "run_errors")) == 1


def test_the_weekly_roll_up_is_started_under_its_own_name(stand):
    stand.runner._run_with_retries("weekly", ok, {"config": make_config()})

    assert [r[0] for r in rows(stand, "run_starts")] == ["weekly-rollup"]


def test_a_catch_up_notes_its_start_just_before_the_digest_it_sends(stand, monkeypatch):
    def overdue(*, started, ended, **_):
        assert rows(stand, "run_starts") == []
        started("digest")
        assert len(rows(stand, "run_starts")) == 1 and rows(stand, "runs") == []
        ended("digest", None)
        return [("digest", ok())]

    monkeypatch.setattr(stand.runner, "run_missed_publishing", overdue)

    stand.runner._catch_up(config=make_config())

    assert [r[0] for r in rows(stand, "run_starts")] == ["daily-digest"]
    assert [r[0] for r in rows(stand, "runs")] == ["daily-digest"]


def test_a_catch_up_with_nothing_overdue_notes_no_start(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "run_missed_publishing", lambda **kw: [])

    stand.runner._catch_up(config=make_config())

    assert rows(stand, "run_starts") == []


COLOMBO = ZoneInfo("Asia/Colombo")


def the_clock_says(stand, monkeypatch, local: datetime) -> None:
    """Make the runner's clock read `local` (Colombo time), so a job begins at a known moment whatever the time of the test."""

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return local.astimezone(tz) if tz else local.replace(tzinfo=None)

    monkeypatch.setattr(stand.runner, "datetime", Fixed)


def test_a_digest_made_up_after_a_failed_one_begins_again_after_the_failure(stand, monkeypatch):
    the_clock_says(stand, monkeypatch, datetime.now(COLOMBO).replace(hour=18, minute=0))  # after the 17:30 digest time, as a digest is
    stand.runner._run_with_retries("digest", boom, {"config": make_config()})
    [(_n, _d, first)] = rows(stand, "run_starts")
    [(_n, _d, _detail, failed_at)] = rows(stand, "run_errors")

    monkeypatch.setattr(stand.runner, "run_missed_publishing", catch_up_of(ok))
    stand.runner._catch_up(config=make_config())

    [(_n, _d, second)] = rows(stand, "run_starts")
    assert second >= first
    assert datetime.fromisoformat(second) >= datetime.fromisoformat(failed_at)


def test_a_nudge_tick_notes_its_start_even_if_it_then_fails(stand, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the people list could not be read")

    _tick(stand, monkeypatch, nudge=broken)

    assert [r[0] for r in rows(stand, "run_starts")] == ["nudge-and-escalation"]
    assert len(rows(stand, "run_errors")) == 1


def test_a_nudge_tick_that_could_not_load_its_config_notes_no_start(stand, monkeypatch):
    class _Broken:
        def get_effective_config(self, *args, **kwargs):
            raise RuntimeError("config store unreachable")

    monkeypatch.setattr(stand.runner, "ChannelConfigStore", _Broken)

    stand.runner._run_nudges_and_escalations(publisher=None, db_path=stand.db)

    assert rows(stand, "run_starts") == []


def test_without_a_run_log_no_start_is_noted_and_the_job_runs(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "_RUN_LOG", None)
    ran = []

    stand.runner._run_with_retries("digest", lambda **kw: ran.append(1) or ok(), {"config": make_config()})

    assert ran == [1]


def test_a_start_that_cannot_be_written_does_not_stop_the_digest(stand, monkeypatch):
    monkeypatch.setattr(stand.runner, "_RUN_LOG", RunLog("/no/such/folder/live.db", "p1-agent-test", log=stand.lines.append))
    sent = []

    stand.runner._run_with_retries("digest", lambda **kw: sent.append(1) or ok(), {"config": make_config()})

    assert sent == [1]
    assert any("start could not be recorded" in line for line in stand.lines)


# ------------------------------------------------ a retried digest is for the day it was due, not the day it was retried


def test_a_digest_is_told_the_day_it_was_due_on_every_attempt(stand, monkeypatch):
    the_clock_says(stand, monkeypatch, datetime(2026, 12, 10, 19, 32, tzinfo=COLOMBO))  # 2 hours after 17:30
    asked: list = []

    def flaky(**kwargs):
        asked.append(kwargs["day"])
        if len(asked) < 3:
            raise RuntimeError("The read operation timed out")
        return ok()

    stand.runner._run_with_retries("digest", flaky, {"config": make_config()})

    assert asked == [date(2026, 12, 10)] * 3


def test_a_digest_that_is_retried_after_midnight_is_still_recorded_for_the_day_it_was_due(stand, monkeypatch):
    the_clock_says(stand, monkeypatch, datetime(2026, 12, 10, 19, 32, tzinfo=COLOMBO))
    stand.runner._run_with_retries("digest", ok, {"config": make_config()})

    [(job, due, _ran)] = rows(stand, "runs")
    [(start_job, start_due, _began)] = rows(stand, "run_starts")
    assert (job, due) == ("daily-digest", "2026-12-10T17:30:00+05:30")
    assert (start_job, start_due) == (job, due)


def test_a_digest_that_gives_up_is_a_failure_of_the_day_it_was_due(stand, monkeypatch):
    the_clock_says(stand, monkeypatch, datetime(2026, 12, 10, 19, 32, tzinfo=COLOMBO))
    stand.runner._run_with_retries("digest", boom, {"config": make_config()})

    [(job, due, _detail, _at)] = rows(stand, "run_errors")
    assert (job, due) == ("daily-digest", "2026-12-10T17:30:00+05:30")


def test_the_weekly_roll_up_is_told_its_day_and_recorded_for_it(stand, monkeypatch):
    the_clock_says(stand, monkeypatch, datetime(2026, 12, 11, 17, 50, tzinfo=COLOMBO))  # after Friday 17:45
    asked: list = []

    def weekly(**kwargs):
        asked.append(kwargs["week_end"])
        return ok()

    stand.runner._run_with_retries("weekly", weekly, {"config": make_config()})

    assert asked == [date(2026, 12, 11)]
    assert rows(stand, "runs")[0][1] == "2026-12-11T17:45:00+05:30"


def test_a_job_without_a_channel_config_is_run_as_it_was_with_no_day_added(stand, monkeypatch):
    seen: dict = {}
    stand.runner._run_with_retries("digest", lambda **kw: seen.update(kw) or ok(), {})

    assert "day" not in seen
