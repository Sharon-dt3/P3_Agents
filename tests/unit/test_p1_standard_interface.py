"""The standard interface DEB expects of every agent (DEB's EN-01), for P1's live runners.

  --mode log-only|live     one switch: log-only posts nothing to Teams, live posts through Power Automate
  heartbeat                a file touched while the runner's scheduler works, removed when it stops
  --once                   a full cycle, tested in test_p1_full_cycle.py

Nothing here touches a live database or real Teams: every test has its own temporary folder.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from spine.scheduling.heartbeat import (
    HEARTBEAT_SECONDS,
    Heartbeat,
    scheduler_is_working,
)

from p1.standard_interface import (
    MODES,
    add_arguments,
    apply_mode,
    heartbeat_for,
    progress_for,
    live_mode_problem,
    serve,
)


@pytest.fixture(autouse=True)
def _publisher_setting(monkeypatch):
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "mock")  # restored after each test, whatever apply_mode sets
    monkeypatch.delenv("POWER_AUTOMATE_FLOW_URL", raising=False)


# ---- the mode


def test_log_only_is_the_mock_publisher_and_live_is_power_automate():
    assert MODES == {"log-only": "mock", "live": "power_automate"}


@pytest.mark.parametrize(("mode", "expected"), [("log-only", "mock"), ("live", "power_automate")])
def test_a_mode_selects_its_publisher(monkeypatch, mode, expected):
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "something_else")

    apply_mode(mode)

    import os

    assert os.environ["TEAMS_PUBLISHER_MODE"] == expected


def test_without_a_mode_the_setting_is_left_as_it_was(monkeypatch):
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "power_automate")

    apply_mode(None)

    import os

    assert os.environ["TEAMS_PUBLISHER_MODE"] == "power_automate"


def test_live_without_a_flow_address_is_refused_and_says_what_to_set(monkeypatch):
    assert "POWER_AUTOMATE_FLOW_URL" in live_mode_problem("live")
    monkeypatch.setenv("POWER_AUTOMATE_FLOW_URL", "   ")
    assert live_mode_problem("live") is not None


def test_live_with_a_flow_address_and_the_other_modes_are_fine(monkeypatch):
    assert live_mode_problem("log-only") is None
    assert live_mode_problem(None) is None
    monkeypatch.setenv("POWER_AUTOMATE_FLOW_URL", "http://127.0.0.1:1/flow")
    assert live_mode_problem("live") is None


def test_the_arguments_are_mode_once_and_the_heartbeat_file():
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(["--mode", "live", "--once", "--heartbeat-file", "x.beat"])
    assert (args.mode, args.once, args.heartbeat_file) == ("live", True, Path("x.beat"))
    assert parser.parse_args([]).mode is None and parser.parse_args([]).once is False
    with pytest.raises(SystemExit):
        parser.parse_args(["--mode", "half-live"])


# ---- the heartbeat


def test_a_beat_records_the_time_and_replaces_the_last_one(tmp_path):
    beat = Heartbeat(tmp_path / "deep" / "x.beat")

    beat.beat()
    first = beat.path.read_text()
    beat.beat()

    assert first.strip() and beat.path.read_text().strip()
    assert [p.name for p in beat.path.parent.iterdir()] == ["x.beat"]  # no half-written leftovers


def test_a_beat_that_cannot_be_written_does_not_stop_the_runner(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")

    Heartbeat(blocker / "x.beat").beat()  # the folder cannot be made

    assert "heartbeat not written" in caplog.text


def test_removing_a_heartbeat_that_is_not_there_is_fine(tmp_path):
    Heartbeat(tmp_path / "none.beat").remove()


def test_each_runner_has_its_own_heartbeat_file_unless_one_is_chosen(tmp_path):
    assert heartbeat_for("p1-agent-test", None).path == Path("data/heartbeat/p1-agent-test.beat")
    assert heartbeat_for("teams-agent-test", None).path != heartbeat_for("p1-agent-test", None).path
    assert heartbeat_for("p1-agent-test", tmp_path / "mine.beat").path == tmp_path / "mine.beat"


def test_each_runner_has_its_own_progress_file_beside_its_heartbeat(tmp_path):
    assert progress_for("p1-agent-test", None).path == Path("data/heartbeat/p1-agent-test.ingest")
    assert progress_for("teams-agent-test", None).path != progress_for("p1-agent-test", None).path
    assert progress_for("p1-agent-test", tmp_path / "mine.beat").path == tmp_path / "mine.ingest"


class _Thread:
    def __init__(self, alive: bool) -> None:
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


class _Scheduler:
    def __init__(self, running=True, alive=True) -> None:
        self.running = running
        self._thread = _Thread(alive)
        self.shut_down = False

    def shutdown(self) -> None:
        self.shut_down = True
        self.running = False


def test_a_scheduler_is_working_only_while_it_is_running_with_a_live_thread():
    assert scheduler_is_working(_Scheduler()) is True
    assert scheduler_is_working(_Scheduler(running=False)) is False
    assert scheduler_is_working(_Scheduler(alive=False)) is False


def test_a_real_scheduler_is_working_after_start_and_not_after_shutdown():
    scheduler = BackgroundScheduler()
    assert scheduler_is_working(scheduler) is False
    scheduler.start()
    try:
        assert scheduler_is_working(scheduler) is True
    finally:
        scheduler.shutdown(wait=False)
    assert scheduler_is_working(scheduler) is False


def _serve(scheduler, heartbeat, *, ticks):
    """Run `serve` through `ticks` waits, then interrupt it as Ctrl+C would. Returns what was seen at each wait."""
    seen: list[bool] = []
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        seen.append(heartbeat.path.exists())
        if len(waits) == ticks:
            raise KeyboardInterrupt

    log: list[str] = []
    serve(scheduler, heartbeat, log=log.append, sleep=sleep)
    return seen, waits, log


def test_the_runner_beats_at_the_start_and_keeps_beating_then_removes_the_beat_when_stopped(tmp_path):
    heartbeat = Heartbeat(tmp_path / "x.beat")
    scheduler = _Scheduler()

    seen, waits, log = _serve(scheduler, heartbeat, ticks=3)

    assert seen == [True, True, True]  # beating from the first wait
    assert waits == [HEARTBEAT_SECONDS] * 3
    assert scheduler.shut_down and log == ["Stopping..."]
    assert not heartbeat.path.exists()  # a stopped runner is never reported as working


def test_the_beat_is_not_written_while_the_scheduler_is_not_working(tmp_path):
    heartbeat = Heartbeat(tmp_path / "x.beat")

    seen, _, _ = _serve(_Scheduler(alive=False), heartbeat, ticks=2)

    assert seen == [False, False]


def test_the_beat_stops_when_the_scheduler_stops_working(tmp_path):
    heartbeat = Heartbeat(tmp_path / "x.beat")
    scheduler = _Scheduler()
    beats: list[bool] = []

    def sleep(seconds: float) -> None:
        beats.append(heartbeat.path.exists())
        if len(beats) == 1:
            heartbeat.path.unlink()  # so a later beat would show as a new file
            scheduler.running = False  # the scheduler dies; the program is still waiting
        if len(beats) == 3:
            raise KeyboardInterrupt

    serve(scheduler, heartbeat, log=lambda _: None, sleep=sleep)

    assert beats == [True, False, False]


def test_the_beat_is_removed_even_when_the_runner_dies_of_an_error(tmp_path):
    heartbeat = Heartbeat(tmp_path / "x.beat")

    def sleep(seconds: float) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        serve(_Scheduler(), heartbeat, log=lambda _: None, sleep=sleep)

    assert not heartbeat.path.exists()
