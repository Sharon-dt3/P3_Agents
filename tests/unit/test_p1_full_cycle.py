"""P1's full cycle (DEB's "run once"): what the runner's schedule would have done by now, once, then exit.

It pulls the messages, makes the digests that are due, and runs nudges and escalation once the update
window has closed. Whatever is not due waits: a digest made at 10:00 would take the real one's place, and a
nudge before the window closes would chase people who still have time.

Every test has its own temporary database. Live mode posts to a stand-in for the Power Automate flow on
127.0.0.1, never to Teams.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import date, datetime, time, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import pytest

from p1 import full_cycle
from p1.adapters.factory import get_teams_publisher
from p1.approval.proposals import ProposalStore
from p1.config.schema import ChannelConfig, ExceptionEntry
from p1.full_cycle import StepOutcome, run_full_cycle, run_once, succeeded, summarise
from p1.llm.gateway import LLMResponse
from p1.standard_interface import apply_mode
from p1.storage.db import get_connection, init_db

CH = "cycle-channel"
TZ = ZoneInfo("Asia/Colombo")
THURSDAY = date(2026, 9, 24)  # a working day: update window closes 16:00, daily digest 17:30
FRIDAY = date(2026, 9, 25)  # the weekly roll-up is 17:45
SATURDAY = date(2026, 9, 26)


def at(day: date, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=TZ)


def _config(**overrides) -> ChannelConfig:
    defaults = {
        "channel_id": CH, "display_name": "Cycle Channel", "roster": ["alice"], "channel_owner_id": "alice",
        "update_window_start": time(8, 0), "update_window_end": time(16, 0), "timezone": "Asia/Colombo",
        "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "daily_digest_time": time(17, 30), "weekly_digest_day": "Fri", "weekly_digest_time": time(17, 45),
        "nudge_enabled": True,
    }
    defaults.update(overrides)
    return ChannelConfig(**defaults)


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "cycle.db")
    init_db(path)
    conn = get_connection(path)
    conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES (?, 'C', 1)", (CH,))
    conn.execute("INSERT INTO members (id, display_name) VALUES ('alice', 'alice')")  # the roster, so a nudge has someone
    conn.commit()
    conn.close()
    return path


class _Model:
    """An empty daily digest never asks the model, but the weekly roll-up always asks once."""

    def generate(self, prompt, **kwargs):
        return LLMResponse(
            text=json.dumps({"narrative": "A quiet week with steady progress."}),
            provider="anthropic", model="fake-model", prompt_tokens=1, completion_tokens=1,
            latency_ms=0.0, cache_hit=False,
        )


class _Posts:
    def __init__(self) -> None:
        self.channel: list[tuple[str, str]] = []
        self.direct: list[tuple[str, str]] = []

    def post_channel_message(self, channel_id, content):
        self.channel.append((channel_id, content))
        return {"ok": True}

    def post_direct_message(self, member_id, content):
        self.direct.append((member_id, content))
        return {"ok": True}


def cycle(db_path, now, *, ingest=None, publisher=None, config=None):
    return run_full_cycle(
        config or _config(), _Model(), publisher or _Posts(), ingest=ingest or (lambda: None),
        db_path=db_path, now=now,
    )


def cycle_with(db_path, now, *, live_config):
    return run_full_cycle(
        _config(), _Model(), _Posts(), ingest=lambda: None, db_path=db_path, now=now, live_config=live_config
    )


def steps(outcomes):
    return {o.step: o for o in outcomes}


def rows(db_path, table):
    conn = get_connection(db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
    finally:
        conn.close()


def counts(db_path):
    return {table: rows(db_path, table) for table in ("digests", "proposals")}


# ---- only what is due


def test_in_the_morning_nothing_is_made_and_the_digest_and_the_nudge_wait(db_path):
    outcomes = steps(cycle(db_path, at(THURSDAY, 10, 0)))

    assert outcomes["ingest"].ok and outcomes["ingest"].due
    assert not outcomes["digest"].due and "17:30" in outcomes["digest"].detail
    assert not outcomes["nudge"].due and "16:00" in outcomes["nudge"].detail
    assert "escalation" not in outcomes and "weekly" not in outcomes
    assert counts(db_path) == {"digests": 0, "proposals": 0}  # nothing was made, so the real ones are not taken


def test_after_the_window_closes_the_nudge_and_escalation_run_but_the_digest_still_waits(db_path):
    outcomes = steps(cycle(db_path, at(THURSDAY, 16, 30)))

    assert outcomes["nudge"].due and outcomes["nudge"].ok
    assert outcomes["escalation"].due and outcomes["escalation"].ok
    assert not outcomes["digest"].due
    assert counts(db_path)["digests"] == 0


def test_in_the_evening_the_digest_is_made_as_the_schedule_would(db_path):
    outcomes = steps(cycle(db_path, at(THURSDAY, 17, 40)))

    assert outcomes["digest"].due and outcomes["digest"].ok
    assert "awaiting_approval" in outcomes["digest"].detail  # the first publish waits for a person
    assert counts(db_path)["digests"] == 1
    assert not any(not o.due for o in outcomes.values())


def test_a_second_cycle_after_the_scheduled_run_changes_nothing(db_path):
    cycle(db_path, at(THURSDAY, 17, 40))
    before = counts(db_path)

    again = steps(cycle(db_path, at(THURSDAY, 17, 50)))

    assert counts(db_path) == before
    assert "digest" not in again  # already made, so there is nothing to do


def test_a_digest_is_due_at_its_exact_minute_and_not_a_second_before(db_path):
    assert not steps(cycle(db_path, at(THURSDAY, 17, 29, 59)))["digest"].due
    assert steps(cycle(db_path, at(THURSDAY, 17, 30, 0)))["digest"].due


def test_the_weekly_roll_up_waits_for_its_time_on_its_day_and_never_on_other_days(db_path):
    friday_afternoon = steps(cycle(db_path, at(FRIDAY, 17, 0)))
    thursday_afternoon = steps(cycle(db_path, at(THURSDAY, 17, 0)))

    assert not friday_afternoon["weekly"].due and "17:45" in friday_afternoon["weekly"].detail
    assert "weekly" not in thursday_afternoon


def test_on_the_weekly_day_after_both_times_both_are_made(db_path):
    outcomes = steps(cycle(db_path, at(FRIDAY, 18, 0)))

    assert outcomes["digest"].due and outcomes["weekly"].due
    assert counts(db_path)["digests"] == 2


def test_a_day_that_is_not_a_working_day_pulls_messages_and_does_nothing_else(db_path):
    outcomes = cycle(db_path, at(SATURDAY, 18, 0))

    assert [o.step for o in outcomes] == ["ingest"]
    assert counts(db_path) == {"digests": 0, "proposals": 0}


def test_the_time_is_the_channels_own_not_the_clocks(db_path):
    twelve_utc = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)  # 17:30 in Colombo

    outcomes = steps(cycle(db_path, twelve_utc))

    assert outcomes["digest"].due


def test_nothing_is_posted_to_teams_by_a_cycle_that_only_makes_proposals(db_path):
    posts = _Posts()

    cycle(db_path, at(THURSDAY, 17, 40), publisher=posts)

    assert posts.channel == [] and posts.direct == []  # the first digest and the first nudge wait for approval


# ---- failures


def test_when_the_messages_cannot_be_pulled_nothing_else_runs_and_the_cycle_fails(db_path):
    def broken():
        raise RuntimeError("Graph refused the token")

    outcomes = cycle(db_path, at(THURSDAY, 17, 40), ingest=broken)

    assert [o.step for o in outcomes] == ["ingest", "cycle"]
    assert not succeeded(outcomes)
    assert "Graph refused the token" in outcomes[0].line() and "out-of-date" in outcomes[1].line()
    assert counts(db_path) == {"digests": 0, "proposals": 0}


def test_a_failed_digest_is_reported_and_the_nudges_still_run(db_path, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the model timed out")

    monkeypatch.setattr(full_cycle, "run_missed_publishing", broken)

    outcomes = steps(cycle(db_path, at(THURSDAY, 17, 40)))

    assert not outcomes["publishing"].ok and "the model timed out" in outcomes["publishing"].detail
    assert outcomes["nudge"].ok and outcomes["escalation"].ok


def test_a_failed_nudge_is_reported_and_escalation_is_still_tried(db_path, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("no config")

    monkeypatch.setattr(full_cycle, "run_nudge_job", broken)

    outcomes = steps(cycle(db_path, at(THURSDAY, 16, 30)))

    assert not outcomes["nudge"].ok and outcomes["escalation"].ok
    assert not succeeded(outcomes.values())


# ---- the nudge step reads the live config, as the runner does on every nudge tick


def _excused(**overrides) -> ChannelConfig:
    """The channel as it is now: alice was excused from nudges since the runner was deployed."""
    return _config(exceptions=[ExceptionEntry(member_id="alice", reason="on leave")], **overrides)


def test_a_person_excused_since_deployment_is_not_nudged_because_the_live_config_is_used(db_path):
    outcomes = steps(cycle_with(db_path, at(THURSDAY, 16, 30), live_config=_excused))

    assert outcomes["nudge"].ok and outcomes["nudge"].detail == "nobody to chase"
    assert counts(db_path)["proposals"] == 0


def test_without_a_live_config_the_given_config_is_used(db_path):
    outcomes = steps(cycle(db_path, at(THURSDAY, 16, 30)))

    assert outcomes["nudge"].detail == "awaiting_approval 1"


def test_when_the_live_config_cannot_be_read_neither_nudge_nor_escalation_runs(db_path):
    def broken():
        raise KeyError("no configuration found")

    outcomes = steps(cycle_with(db_path, at(THURSDAY, 16, 30), live_config=broken))

    assert not outcomes["nudge"].ok and "live config" in outcomes["nudge"].detail
    assert not outcomes["escalation"].ok and "skipped" in outcomes["escalation"].detail
    assert counts(db_path)["proposals"] == 0


def test_the_digest_still_follows_the_given_config_when_a_live_config_is_given(db_path):
    outcomes = steps(cycle_with(db_path, at(THURSDAY, 17, 40), live_config=_excused))

    assert outcomes["digest"].due and outcomes["digest"].ok  # only the nudge step reads the live config


def test_the_window_closing_time_is_the_given_configs_not_the_live_ones(db_path):
    later = _excused(update_window_end=time(17, 0))  # a live edit moves the window; the schedule did not move

    outcomes = steps(cycle_with(db_path, at(THURSDAY, 16, 30), live_config=lambda: later))

    assert outcomes["nudge"].due  # the schedule fires at the deployed window end


def test_run_once_passes_the_live_config_on(db_path, monkeypatch):
    monkeypatch.setattr(full_cycle, "datetime", _FixedClock(at(THURSDAY, 16, 30)))

    run_once(_config(), _Model(), _Posts(), ingest=lambda: None, db_path=db_path, log=lambda _: None,
             live_config=_excused)

    assert counts(db_path)["proposals"] == 0


# ---- what is printed


def test_run_once_prints_a_line_per_step_and_the_count_and_exits_0(db_path, monkeypatch):
    monkeypatch.setattr(full_cycle, "datetime", _FixedClock(at(THURSDAY, 10, 0)))
    printed: list[str] = []

    code = run_once(_config(), _Model(), _Posts(), ingest=lambda: None, db_path=db_path, log=printed.append)

    assert code == 0
    assert printed[0].startswith("ok ingest:") and any(line.startswith("waiting digest:") for line in printed)
    assert printed[-1] == "Full cycle: 1 ran, 2 not due yet."


def test_run_once_exits_1_and_counts_the_failure(db_path, monkeypatch):
    monkeypatch.setattr(full_cycle, "datetime", _FixedClock(at(THURSDAY, 10, 0)))

    def broken():
        raise RuntimeError("offline")

    printed: list[str] = []
    code = run_once(_config(), _Model(), _Posts(), ingest=broken, db_path=db_path, log=printed.append)

    assert code == 1
    assert printed[-1] == "Full cycle: 0 ran, 0 not due yet, 2 FAILED."


def test_the_summary_counts_ran_waiting_and_failed():
    outcomes = [StepOutcome("a", True, ""), StepOutcome("b", True, "", due=False), StepOutcome("c", False, "x")]

    assert summarise(outcomes) == "Full cycle: 1 ran, 1 not due yet, 1 FAILED."
    assert not succeeded(outcomes) and succeeded(outcomes[:2])


class _FixedClock:
    """Stands in for `datetime` inside the module, so `datetime.now(zone)` is a chosen moment."""

    def __init__(self, moment: datetime) -> None:
        self._moment = moment

    def now(self, zone):
        return self._moment.astimezone(zone)


# ---- live mode, end to end, to a stand-in flow


class FakeFlow:
    """A local stand-in for the Power Automate flow: records every request body it is sent."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        posts = self.posts

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *_args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/flow"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def flow(monkeypatch):
    stand_in = FakeFlow()
    monkeypatch.setenv("POWER_AUTOMATE_FLOW_URL", stand_in.url)
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "mock")  # put back after the test, whatever apply_mode sets
    yield stand_in
    stand_in.stop()


def _approve(db_path, key):
    store = ProposalStore(db_path)
    store.approve(store.get_by_idempotency_key(key).id, approver_id="a-person")


def test_live_mode_posts_an_approved_digest_through_the_real_publisher_once(db_path, flow):
    apply_mode("live")  # what `--mode live` does before the runner builds its publisher
    assert os.environ["TEAMS_PUBLISHER_MODE"] == "power_automate"
    publisher = get_teams_publisher()

    cycle(db_path, at(THURSDAY, 17, 40), publisher=publisher)  # the first digest waits for a person
    assert flow.posts == []
    _approve(db_path, f"{CH}:{THURSDAY.isoformat()}:daily_publish")
    cycle(db_path, at(THURSDAY, 17, 45), publisher=publisher)  # approved: it is sent
    cycle(db_path, at(THURSDAY, 17, 50), publisher=publisher)  # sent: nothing more

    assert len(flow.posts) == 1
    assert flow.posts[0]["target"] == CH


def test_log_only_mode_posts_nothing_even_when_a_flow_exists(db_path, flow, tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMS_PUBLISHER_LOG_PATH", str(tmp_path / "outbound.jsonl"))
    apply_mode("log-only")
    publisher = get_teams_publisher()

    cycle(db_path, at(THURSDAY, 17, 40), publisher=publisher)
    _approve(db_path, f"{CH}:{THURSDAY.isoformat()}:daily_publish")
    cycle(db_path, at(THURSDAY, 17, 45), publisher=publisher)

    assert flow.posts == []
    assert (tmp_path / "outbound.jsonl").exists()  # the log publisher recorded what it would have posted
