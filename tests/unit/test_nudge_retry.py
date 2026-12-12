"""The end-of-window nudge and escalation check retries a failed attempt, as the digest does, and stays the check of the day it was due."""
import importlib
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
MODULES = ["live_runner_p1_agent_test", "live_runner_teams_agent_test"]


class Boom(Exception):
    """Stands for the Power Automate flow not being reachable."""


@pytest.fixture(params=MODULES)
def live(request, monkeypatch):
    module = importlib.import_module(request.param)
    calls = SimpleNamespace(nudge=[], escalation=[], sleeps=[], logs=[], started=[], recorded=[])
    config = SimpleNamespace(timezone="Asia/Colombo", update_window_end=time(17, 30))
    monkeypatch.setattr(module, "_log", calls.logs.append)
    monkeypatch.setattr(module, "ChannelConfigStore", lambda: SimpleNamespace(get_effective_config=lambda *a, **k: config))
    monkeypatch.setattr(module.time, "sleep", calls.sleeps.append)
    monkeypatch.setattr(module, "_record_start", lambda kind, cfg, day=None: calls.started.append((kind, day)))
    monkeypatch.setattr(module, "_record_run", lambda kind, cfg, failure=None, day=None: calls.recorded.append((kind, failure, day)))
    monkeypatch.setattr(module, "due_day", lambda kind, cfg, now: date(2026, 12, 12))
    module.calls = calls
    return module


def _script(live, monkeypatch, nudge_outcomes, escalation_outcomes=None):
    """Each call takes the next outcome: an exception to raise, or None to succeed."""
    nudge, escalation = iter(nudge_outcomes), iter(escalation_outcomes or [None] * 10)

    def runner(outcomes, log):
        def run(channel_id, config, publisher, *, day, db_path):
            log.append(day)
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome
            return []
        return run

    monkeypatch.setattr(live, "run_nudge_job", runner(nudge, live.calls.nudge))
    monkeypatch.setattr(live, "run_escalation_job", runner(escalation, live.calls.escalation))


def _run(live):
    live._run_nudges_and_escalations(publisher=object(), db_path="db")
    return live.calls


def test_a_check_that_works_first_time_runs_once_and_waits_for_nothing(live, monkeypatch):
    _script(live, monkeypatch, [None])

    calls = _run(live)

    assert (len(calls.nudge), len(calls.escalation), calls.sleeps) == (1, 1, [])
    assert calls.recorded == [("nudge", None, date(2026, 12, 12))]


def test_a_failed_attempt_is_tried_again_after_a_wait_and_the_run_is_recorded_as_done(live, monkeypatch):
    _script(live, monkeypatch, [Boom("flow unreachable"), None])

    calls = _run(live)

    assert len(calls.nudge) == 2 and calls.sleeps == [live._JOB_RETRY_WAIT_SECONDS]
    assert calls.recorded == [("nudge", None, date(2026, 12, 12))]
    assert any("attempt 1/3 FAILED" in line for line in calls.logs)


def test_it_gives_up_after_three_attempts_and_records_the_failure_once(live, monkeypatch):
    _script(live, monkeypatch, [Boom("a"), Boom("b"), Boom("c")])

    calls = _run(live)

    assert len(calls.nudge) == 3 and len(calls.sleeps) == 2
    [(kind, failure, day)] = calls.recorded
    assert (kind, str(failure), day) == ("nudge", "c", date(2026, 12, 12))  # the last attempt's failure, as for the digest


def test_a_failing_escalation_is_retried_too(live, monkeypatch):
    _script(live, monkeypatch, [None, None], [Boom("flow unreachable"), None])

    calls = _run(live)

    assert len(calls.escalation) == 2 and calls.recorded[0][1] is None


def test_every_attempt_and_the_run_record_use_the_day_the_run_was_due(live, monkeypatch):
    _script(live, monkeypatch, [Boom("a"), None])
    live.due_day = lambda kind, cfg, now: date(2026, 12, 12)

    calls = _run(live)

    assert set(calls.nudge + calls.escalation) == {date(2026, 12, 12)}
    assert calls.started == [("nudge", date(2026, 12, 12))]


def test_the_start_of_the_run_is_noted_once_not_for_each_attempt(live, monkeypatch):
    _script(live, monkeypatch, [Boom("a"), Boom("b"), None])

    assert len(_run(live).started) == 1


def test_a_config_that_cannot_be_loaded_skips_the_check_without_retrying(live, monkeypatch):
    def broken():
        raise RuntimeError("db locked")

    monkeypatch.setattr(live, "ChannelConfigStore", lambda: SimpleNamespace(get_effective_config=lambda *a, **k: broken()))
    _script(live, monkeypatch, [None])

    calls = _run(live)

    assert (calls.nudge, calls.sleeps, calls.recorded) == ([], [], [])
    assert any("config load failed" in line for line in calls.logs)
