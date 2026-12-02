"""The standard interface DEB expects of every agent (DEB's EN-01), for the Jira work-record summary (V2).

  --mode log-only|live     one switch: log-only writes reports to the shadow file, live posts to Teams
  heartbeat                a file touched while the worker runs, removed when it stops
  --once --kind all        a full cycle: the reports that are due by now, once, for every project; one not yet due waits

Nothing here uses a live database, the live project files or real Teams: every test has its own
temporary folder, and live mode posts to a stand-in for the Power Automate flow on 127.0.0.1.
"""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from worklog import cli
from worklog.secrets import EnvSecretProvider
from worklog.standard_interface import (
    MODES,
    Heartbeat,
    publisher_for,
    scheduler_is_working,
)
from worklog.testing import project_data

NOW = datetime(2026, 10, 13, 12, 30, tzinfo=timezone.utc)  # Tuesday 18:00 in Colombo: after the daily report (17:30), before the weekly one
TUESDAY_MORNING = datetime(2026, 10, 13, 4, 30, tzinfo=timezone.utc)  # 10:00 in Colombo: nothing is due yet
FRIDAY_EVENING = datetime(2026, 10, 16, 12, 30, tzinfo=timezone.utc)  # 18:00 in Colombo: after both the daily and the weekly report


def entries_file(base, name="entries.json", project="p"):
    rows = [
        {"entry_id": "1", "source": "jira", "identity": "acc-ann", "work_date": "2026-10-13", "minutes": 480, "description": "PROJ-1 Login", "ref": "https://example.invalid/1"},
        {"entry_id": "2", "source": "jira", "identity": "acc-bob", "work_date": "2026-10-13", "minutes": 300, "description": "PROJ-2 Export", "ref": "https://example.invalid/2"},
    ]
    (base / name).write_text(json.dumps({"project_id": project, "entries": rows}), encoding="utf-8")


def project_file(base, name, **overrides):
    folder = base / "config" / "projects"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(yaml.safe_dump(project_data(**overrides)), encoding="utf-8")


def base_with_one_project(tmp_path, **overrides):
    entries_file(tmp_path)
    project_file(tmp_path, "p.yaml", project_id="p", sources=["mock"], mock={"entries": "entries.json"}, **overrides)
    return tmp_path


def run(tmp_path, *args, block=False, now=NOW):
    out: list[str] = []
    code = cli.main(list(args), secrets=EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: now, block=block, print_fn=out.append)
    return code, "\n".join(out)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "mock")
    monkeypatch.delenv("POWER_AUTOMATE_FLOW_URL", raising=False)


# ---- the mode


def test_log_only_is_the_shadow_publisher_and_live_is_teams():
    assert MODES == {"log-only": "shadow", "live": "teams"}


@pytest.mark.parametrize(("mode", "publisher", "expected"), [
    ("log-only", None, "shadow"), ("live", None, "teams"), (None, "teams", "teams"),
    (None, None, "shadow"), ("live", "teams", "teams"), ("log-only", "shadow", "shadow"),
])
def test_the_publisher_follows_the_mode_or_the_older_flag_and_defaults_to_shadow(mode, publisher, expected):
    assert publisher_for(mode, publisher) == expected


def test_a_mode_that_disagrees_with_the_publisher_flag_is_refused():
    with pytest.raises(ValueError, match="--mode live .* --publisher shadow"):
        publisher_for("live", "shadow")


def test_the_cli_refuses_conflicting_flags_before_doing_anything(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "log-only", "--publisher", "teams")

    assert code == 2 and "--mode log-only" in text
    assert not (tmp_path / "data" / "worklog.db").exists()


def test_an_unknown_mode_is_refused(tmp_path):
    base_with_one_project(tmp_path)

    with pytest.raises(SystemExit) as stopped:
        run(tmp_path, "--check", "--mode", "half-live")

    assert stopped.value.code == 2


def test_log_only_writes_the_report_to_the_shadow_file_and_nothing_to_teams(tmp_path):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan", "require_approval": False})

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "log-only")  # Tuesday 18:00: the daily report is due

    assert code == 0, text
    assert (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()


# ---- the heartbeat


def test_a_beat_records_the_time_and_replaces_the_last_one(tmp_path):
    heartbeat = Heartbeat(tmp_path / "deep" / "w.beat")

    heartbeat.beat()
    first = heartbeat.path.read_text(encoding="utf-8")
    heartbeat.beat()

    assert datetime.fromisoformat(first.strip()).tzinfo is not None
    assert list(heartbeat.path.parent.iterdir()) == [heartbeat.path]


def test_a_beat_that_cannot_be_written_does_not_stop_the_worker(tmp_path, caplog):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("a file where the heartbeat's folder should be", encoding="utf-8")
    heartbeat = Heartbeat(blocker / "w.beat")

    heartbeat.beat()
    heartbeat.remove()

    assert "heartbeat not written" in caplog.text
    assert blocker.read_text(encoding="utf-8").startswith("a file")


def test_removing_a_heartbeat_that_is_not_there_is_fine(tmp_path):
    Heartbeat(tmp_path / "never.beat").remove()


def test_the_heartbeat_is_kept_while_the_worker_runs_and_removed_when_it_stops(tmp_path, monkeypatch):
    base_with_one_project(tmp_path)
    beat = tmp_path / "data" / "heartbeat" / "worker.beat"
    seen: list[bool] = []

    def pause(_seconds: float) -> None:
        seen.append(beat.exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time_module, "sleep", pause)

    code, text = run(tmp_path, block=True)

    assert code == 0 and "Stopping." in text
    assert seen == [True]
    assert not beat.exists()


def test_the_running_worker_keeps_beating_not_just_once(tmp_path, monkeypatch):
    base_with_one_project(tmp_path)
    beat = tmp_path / "data" / "heartbeat" / "worker.beat"
    sleeps: list[int] = []
    after_second_wait: list[bool] = []

    def pause(_seconds: float) -> None:
        sleeps.append(1)
        if len(sleeps) == 1:
            beat.unlink()  # whatever the first beat left is gone, so only a new beat can bring it back
            return
        after_second_wait.append(beat.exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time_module, "sleep", pause)

    run(tmp_path, block=True)

    assert after_second_wait == [True]


def test_the_heartbeat_file_can_be_moved(tmp_path, monkeypatch):
    base_with_one_project(tmp_path)
    seen: list[bool] = []

    def pause(_seconds: float) -> None:
        seen.append((tmp_path / "elsewhere.beat").exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time_module, "sleep", pause)

    run(tmp_path, "--heartbeat-file", "elsewhere.beat", block=True)

    assert seen == [True]


class _Thread:
    def __init__(self, alive: bool) -> None:
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


class _Scheduler:
    def __init__(self, running: bool, thread=None) -> None:
        self.running = running
        if thread is not None:
            self._thread = thread


def test_a_scheduler_is_working_only_while_it_is_running_with_a_live_thread():
    assert scheduler_is_working(_Scheduler(True, _Thread(True)))
    assert not scheduler_is_working(_Scheduler(False, _Thread(True)))
    assert not scheduler_is_working(_Scheduler(True, _Thread(False)))


def test_a_scheduler_without_a_thread_to_look_at_counts_as_working_while_it_runs():
    assert scheduler_is_working(_Scheduler(True))
    assert not scheduler_is_working(_Scheduler(False))


def test_a_real_scheduler_is_working_after_start_and_not_after_shutdown():
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler()
    assert not scheduler_is_working(scheduler)
    scheduler.start()
    try:
        assert scheduler_is_working(scheduler)
    finally:
        scheduler.shutdown(wait=True)
    assert not scheduler_is_working(scheduler)


def test_the_heartbeat_stops_when_the_scheduler_stops_working(tmp_path, monkeypatch):
    base_with_one_project(tmp_path)
    beat = tmp_path / "data" / "heartbeat" / "worker.beat"
    state = {"sleeps": 0, "working": True}
    after_stopping: list[bool] = []

    def pause(_seconds: float) -> None:
        state["sleeps"] += 1
        if state["sleeps"] == 1:
            beat.unlink()
            state["working"] = False  # the scheduler has died inside a program that is still alive
            return
        after_stopping.append(beat.exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time_module, "sleep", pause)
    monkeypatch.setattr(cli, "scheduler_is_working", lambda _scheduler: state["working"])

    run(tmp_path, block=True)

    assert after_stopping == [False]


@pytest.mark.parametrize("args", [("--check",), ("--health",), ("--once", "--kind", "all")])
def test_a_command_that_does_not_run_the_worker_leaves_no_heartbeat(tmp_path, args):
    base_with_one_project(tmp_path)

    run(tmp_path, *args)

    assert not (tmp_path / "data" / "heartbeat").exists()


# ---- the full cycle: the reports that are due, never a half-day report


def two_projects(tmp_path):
    base_with_one_project(tmp_path)
    entries_file(tmp_path, "q.json", project="q")
    project_file(tmp_path, "q.yaml", project_id="q", sources=["mock"], mock={"entries": "q.json"})


def test_a_full_cycle_runs_the_daily_and_the_weekly_report_for_every_project_once_both_are_due(tmp_path):
    two_projects(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", now=FRIDAY_EVENING)

    assert code == 0, text
    for project in ("p", "q"):
        assert f"{project} daily" in text and f"{project} weekly" in text
    assert "not_due" not in text
    assert "Full cycle: 4 ran, 0 not due yet." in text


def test_before_the_end_of_the_day_a_cycle_makes_no_report_at_all(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", now=TUESDAY_MORNING)

    assert code == 0, text
    assert "not_due: p daily" in text and "17:30" in text
    assert "not_due: p weekly" in text
    assert "Full cycle: 0 ran, 2 not due yet." in text
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()
    assert list_pending(tmp_path) == []


def test_midweek_after_the_daily_time_only_the_daily_report_is_made(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all")  # Tuesday 18:00

    assert code == 0, text
    assert "awaiting_approval: p daily" in text
    assert "not_due: p weekly" in text and "Fri" in text
    assert "Full cycle: 1 ran, 1 not due yet." in text
    assert len(list_pending(tmp_path)) == 1


def test_a_report_is_due_at_its_exact_minute(tmp_path):
    base_with_one_project(tmp_path)
    at_half_past_five = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)  # 17:30 in Colombo

    code, text = run(tmp_path, "--once", "--kind", "all", now=at_half_past_five)

    assert code == 0, text
    assert "awaiting_approval: p daily" in text


def test_today_is_the_projects_own_today_not_the_clocks(tmp_path):
    base_with_one_project(tmp_path)
    just_after_midnight_in_colombo = datetime(2026, 10, 13, 20, 0, tzinfo=timezone.utc)  # still the 13th in UTC, 01:30 on the 14th there

    code, text = run(tmp_path, "--once", "--kind", "all", now=just_after_midnight_in_colombo)

    assert code == 0, text
    assert "not_due: p daily for 2026-10-14" in text
    assert list_pending(tmp_path) == []


def test_a_day_in_the_future_and_today_before_its_time_are_not_due(tmp_path):
    base_with_one_project(tmp_path)

    _, tomorrow = run(tmp_path, "--once", "--kind", "all", "--date", "2026-10-14")
    _, today_early = run(tmp_path, "--once", "--kind", "all", "--date", "2026-10-13", now=TUESDAY_MORNING)

    assert "Full cycle: 0 ran, 2 not due yet." in tomorrow
    assert "Full cycle: 0 ran, 2 not due yet." in today_early


def test_a_project_that_cannot_start_is_reported_even_when_nothing_is_due(tmp_path):
    project_file(tmp_path, "q.yaml", project_id="q", sources=["jira"], jira={"base_url": "https://j.example.invalid", "project_keys": ["Q"]})

    code, text = run(tmp_path, "--once", "--kind", "all", now=TUESDAY_MORNING)

    assert code == 1
    assert "FAILED" in text and "JIRA_API_TOKEN" in text


def test_a_full_cycle_can_be_limited_to_one_project_and_one_past_day(tmp_path):
    two_projects(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", "--project", "q", "--date", "2026-10-12")

    assert code == 0
    assert "q daily" in text and "p daily" not in text
    assert "for 2026-10-12" in text and "2026-10-13" not in text  # NOW is the 13th: the chosen day wins


def test_only_limits_a_full_cycle_to_the_named_projects_as_the_azure_devops_worker_is_started(tmp_path):
    two_projects(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", "--only", "q", "--mode", "log-only", now=FRIDAY_EVENING)

    assert code == 0, text
    assert "q daily" in text and "q weekly" in text
    assert "p daily" not in text and "p weekly" not in text
    assert "Full cycle: 2 ran, 0 not due yet." in text


def test_an_azure_devops_activity_project_without_its_token_fails_the_cycle_and_posts_nothing(tmp_path):
    project_file(
        tmp_path, "ado.yaml", project_id="ado", report="azure_devops_activity", sources=None, people=None,
        azure_devops={"organization_url": "https://dev.azure.com/example", "projects": ["Field Service Portal"]},
        publish={"target_channel_id": "chan", "require_approval": False},
    )

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "log-only")

    assert code == 1
    assert "FAILED" in text and "AZURE_DEVOPS_PAT" in text and "Full cycle: 0 ran" in text
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()


def list_pending(tmp_path):
    from spine.approval.proposals import PENDING, ProposalStore

    database = tmp_path / "data" / "worklog.db"
    return ProposalStore(database).list_by_status(PENDING) if database.exists() else []


def test_a_full_cycle_proposes_the_same_reports_the_schedule_would(tmp_path):
    base_with_one_project(tmp_path)

    run(tmp_path, "--once", "--kind", "all", now=FRIDAY_EVENING)

    assert len(list_pending(tmp_path)) == 2  # one daily and one weekly, waiting for a person


def test_a_project_that_cannot_start_fails_the_cycle_and_the_others_still_run(tmp_path):
    base_with_one_project(tmp_path)
    project_file(tmp_path, "q.yaml", project_id="q", sources=["jira"], jira={"base_url": "https://j.example.invalid", "project_keys": ["Q"]})

    code, text = run(tmp_path, "--once", "--kind", "all", now=FRIDAY_EVENING)

    assert code == 1
    assert "FAILED" in text and "q daily" in text
    assert "p daily" in text and "Full cycle: 2 ran, 0 not due yet. 2 failed" in text


def test_a_full_cycle_with_an_unknown_project_is_refused(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", "--project", "nope")

    assert code == 2 and "No project 'nope'" in text


def test_a_single_job_still_needs_its_project_kind_and_date(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "daily")

    assert code == 2 and "--once needs --project, --kind and --date" in text


# ---- a report made long after its time is held for a person, as a catch-up holds it

SIX_HOURS_LATE = datetime(2026, 10, 13, 18, 0, tzinfo=timezone.utc)  # 23:30 in Colombo: the 17:30 report is exactly 6 hours late
MORE_THAN_SIX_HOURS_LATE = datetime(2026, 10, 13, 18, 15, tzinfo=timezone.utc)  # 23:45 in Colombo


def test_a_report_made_up_to_six_hours_late_is_still_posted_by_a_project_that_posts_without_approval(tmp_path):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan", "require_approval": False})

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "log-only", now=SIX_HOURS_LATE)

    assert code == 0, text
    assert (tmp_path / "data" / "logs" / "worklog_shadow.log").exists() and list_pending(tmp_path) == []


def test_a_report_made_more_than_six_hours_late_waits_for_a_person_even_when_the_project_posts_without_approval(tmp_path):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan", "require_approval": False})

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "log-only", now=MORE_THAN_SIX_HOURS_LATE)

    assert code == 0, text
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()  # nothing was posted
    assert len(list_pending(tmp_path)) == 1  # it waits for a person


def test_a_day_somebody_chose_is_taken_as_asked_and_not_held_for_being_old(tmp_path):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan", "require_approval": False})

    code, text = run(tmp_path, "--once", "--kind", "all", "--date", "2026-10-12", "--mode", "log-only")

    assert code == 0, text
    assert (tmp_path / "data" / "logs" / "worklog_shadow.log").exists() and list_pending(tmp_path) == []


# ---- the health check the worker runs on a timer is part of a cycle


def test_a_healthy_cycle_ends_with_a_health_check_that_finds_nothing(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", now=FRIDAY_EVENING)

    assert code == 0, text
    assert "Health check: no new problems." in text
    assert text.rstrip().splitlines()[-1].startswith("Full cycle:")  # the count stays last


def test_a_problem_found_by_the_health_check_is_announced_and_printed_but_does_not_fail_the_cycle(tmp_path, monkeypatch):
    from worklog import alerts, runner

    base = base_with_one_project(tmp_path)
    stuck = alerts.Alert("waiting:abc", alerts.WAITING, "p", "**Work-record agent: a daily report for p is waiting for approval**\nold news")
    announced = alerts.Outcome(stuck, logged=True, posted=None, note="")
    monkeypatch.setattr(runner.Worker, "check_health", lambda self, now=None: [announced])

    code, text = run(base, "--once", "--kind", "all", now=FRIDAY_EVENING)

    assert code == 0, text  # an alert is an announcement, not a failure of the cycle
    assert "ALERT waiting_for_approval p:" in text and "Health check: 1 new problem(s) announced." in text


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


@pytest.fixture()
def flow(monkeypatch):
    stand_in = FakeFlow()
    monkeypatch.setenv("POWER_AUTOMATE_FLOW_URL", stand_in.url)
    yield stand_in
    stand_in.stop()


def test_live_mode_posts_the_daily_and_the_weekly_report_through_the_real_publisher(tmp_path, flow):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan-1", "require_approval": False})

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "live", "--date", "2026-10-13")  # a day whose reports are both due

    assert code == 0, text
    assert [post["target"] for post in flow.posts] == ["chan-1", "chan-1"]
    daily, weekly = (post["content"] for post in flow.posts)
    assert "Ann" in daily and "8h of 8h" in daily
    assert weekly != daily
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()


def test_a_live_cycle_before_the_end_of_the_day_posts_nothing_and_leaves_the_real_report_for_the_evening(tmp_path, flow):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan-1", "require_approval": False})

    run(tmp_path, "--once", "--kind", "all", "--mode", "live", now=TUESDAY_MORNING)
    assert flow.posts == []

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "live")  # Tuesday 18:00

    assert code == 0, text
    (daily,) = (post["content"] for post in flow.posts)  # the weekly report is not due on a Tuesday
    assert "Ann" in daily and "8h of 8h" in daily


def test_a_second_live_cycle_posts_nothing_new_because_each_days_report_is_made_once(tmp_path, flow):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan-1", "require_approval": False})
    run(tmp_path, "--once", "--kind", "all", "--mode", "live")
    assert len(flow.posts) == 1

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "live")

    assert code == 0, text
    assert "already_published: p daily" in text
    assert len(flow.posts) == 1


def test_live_mode_without_a_flow_address_stops_and_posts_nothing(tmp_path, monkeypatch):
    base_with_one_project(tmp_path, publish={"target_channel_id": "chan-1", "require_approval": False})
    monkeypatch.delenv("POWER_AUTOMATE_FLOW_URL", raising=False)

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "live")

    assert code == 2 and "could not set up the publisher" in text


def test_live_mode_for_a_project_that_needs_approval_waits_for_a_person_and_posts_nothing(tmp_path, flow):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "live")

    assert code == 0, text
    assert "awaiting_approval" in text
    assert flow.posts == []


def test_the_day_defaults_to_today_in_the_projects_own_timezone(tmp_path):
    base_with_one_project(tmp_path)

    _, text = run(tmp_path, "--once", "--kind", "all")

    assert date.fromisoformat("2026-10-13").isoformat() in text  # NOW is Tuesday 18:00 in Colombo
    assert NOW.date().isoformat() == "2026-10-13"
