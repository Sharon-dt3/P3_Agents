"""The standard interface DEB expects of every agent (DEB's EN-01), for the Jira work-record summary (V2).

  --mode log-only|live     one switch: log-only writes reports to the shadow file, live posts to Teams
  heartbeat                a file touched while the worker runs, removed when it stops
  --once --kind all        a full cycle: every project's daily and weekly report, once, none limited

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
from worklog.standard_interface import MODES, Heartbeat, publisher_for
from worklog.testing import project_data

NOW = datetime(2026, 10, 13, 12, 30, tzinfo=timezone.utc)  # Tuesday 18:00 in Colombo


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


def run(tmp_path, *args, block=False):
    out: list[str] = []
    code = cli.main(list(args), secrets=EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: NOW, block=block, print_fn=out.append)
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

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "log-only")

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


@pytest.mark.parametrize("args", [("--check",), ("--health",), ("--once", "--kind", "all")])
def test_a_command_that_does_not_run_the_worker_leaves_no_heartbeat(tmp_path, args):
    base_with_one_project(tmp_path)

    run(tmp_path, *args)

    assert not (tmp_path / "data" / "heartbeat").exists()


# ---- the full cycle


def test_a_full_cycle_runs_the_daily_and_the_weekly_report_for_every_project(tmp_path):
    base_with_one_project(tmp_path)
    entries_file(tmp_path, "q.json", project="q")
    project_file(tmp_path, "q.yaml", project_id="q", sources=["mock"], mock={"entries": "q.json"})

    code, text = run(tmp_path, "--once", "--kind", "all")

    assert code == 0, text
    for project in ("p", "q"):
        assert f"{project} daily" in text and f"{project} weekly" in text
    assert "Full cycle: 4 of 4 reports ran." in text


def test_a_full_cycle_can_be_limited_to_one_project_and_one_day(tmp_path):
    base_with_one_project(tmp_path)
    entries_file(tmp_path, "q.json", project="q")
    project_file(tmp_path, "q.yaml", project_id="q", sources=["mock"], mock={"entries": "q.json"})

    code, text = run(tmp_path, "--once", "--kind", "all", "--project", "q", "--date", "2026-10-12")

    assert code == 0
    assert "q daily" in text and "p daily" not in text
    assert "for 2026-10-12" in text and "2026-10-13" not in text  # NOW is the 13th: the chosen day wins


def test_a_full_cycle_proposes_the_same_reports_the_schedule_would(tmp_path):
    base_with_one_project(tmp_path)

    run(tmp_path, "--once", "--kind", "all")

    from spine.approval.proposals import PENDING, ProposalStore

    kinds = sorted(proposal.payload.get("kind", proposal.type) for proposal in ProposalStore(tmp_path / "data" / "worklog.db").list_by_status(PENDING))
    assert len(kinds) == 2  # one daily and one weekly, waiting for a person


def test_a_project_that_cannot_start_fails_the_cycle_and_the_others_still_run(tmp_path):
    base_with_one_project(tmp_path)
    project_file(tmp_path, "q.yaml", project_id="q", sources=["jira"], jira={"base_url": "https://j.example.invalid", "project_keys": ["Q"]})

    code, text = run(tmp_path, "--once", "--kind", "all")

    assert code == 1
    assert "FAILED" in text and "q daily" in text
    assert "p daily" in text and "Full cycle: 2 of 4 reports ran. 2 failed" in text


def test_a_full_cycle_with_an_unknown_project_is_refused(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "all", "--project", "nope")

    assert code == 2 and "No project 'nope'" in text


def test_a_single_job_still_needs_its_project_kind_and_date(tmp_path):
    base_with_one_project(tmp_path)

    code, text = run(tmp_path, "--once", "--kind", "daily")

    assert code == 2 and "--once needs --project, --kind and --date" in text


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

    code, text = run(tmp_path, "--once", "--kind", "all", "--mode", "live")

    assert code == 0, text
    assert [post["target"] for post in flow.posts] == ["chan-1", "chan-1"]
    daily, weekly = (post["content"] for post in flow.posts)
    assert "Ann" in daily and "8h of 8h" in daily
    assert weekly != daily
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()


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
