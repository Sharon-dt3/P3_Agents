from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
import yaml

from worklog.cli import main
from worklog.secrets import EnvSecretProvider
from worklog.testing import project_data

TUE_EVENING = datetime(2026, 10, 13, 12, 30, tzinfo=timezone.utc)  # Tuesday 18:00 in Colombo
WED_NIGHT = datetime(2026, 10, 14, 15, 30, tzinfo=timezone.utc)  # Wednesday 21:00 in Colombo, 3.5 hours after the daily report was due
ALERT_FILE = "data/logs/worklog_alerts.log"


def write_project(base, name, **overrides):
    folder = base / "config" / "projects"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(yaml.safe_dump(project_data(**overrides)), encoding="utf-8")


def mock_project(base):
    rows = [{"entry_id": "1", "source": "jira", "identity": "acc-ann", "work_date": "2026-10-13", "minutes": 480, "description": "PROJ-1 Login", "ref": "https://example.invalid/1"}]
    (base / "entries.json").write_text(json.dumps({"project_id": "p", "entries": rows}), encoding="utf-8")
    write_project(base, "p.yaml", project_id="p", sources=["mock"], mock={"entries": "entries.json"})


def run(base, now, *args, block=False):
    out: list[str] = []
    code = main(list(args), secrets=EnvSecretProvider({}), base_dir=base, now_fn=lambda: now, block=block, print_fn=out.append)
    return code, "\n".join(out)


def started_on_tuesday(base):
    """The worker has run once on Tuesday evening, which arms its ledger and records that the project exists."""
    mock_project(base)
    code, _ = run(base, TUE_EVENING, "--once", "--project", "p", "--kind", "daily", "--date", "2026-10-13")
    assert code == 0


def test_health_with_no_database_says_there_is_nothing_to_check(tmp_path):
    mock_project(tmp_path)
    code, text = run(tmp_path, WED_NIGHT, "--health")
    assert code == 0
    assert "nothing has run" in text
    assert not (tmp_path / ALERT_FILE).exists()


def test_health_with_nothing_wrong_exits_clean(tmp_path):
    started_on_tuesday(tmp_path)
    code, text = run(tmp_path, datetime(2026, 10, 13, 13, 30, tzinfo=timezone.utc), "--health")
    assert code == 0
    assert "Health: no problems found." in text


def test_health_announces_a_missed_run_once_and_exits_1_while_it_is_open(tmp_path):
    started_on_tuesday(tmp_path)
    code, text = run(tmp_path, WED_NIGHT, "--health")
    assert code == 1
    assert "ALERT run_missed p: Work-record agent: the daily report for p has not run -> written to the alert file" in text
    assert "Health: 1 problem(s) open, 1 announced now." in text
    written = (tmp_path / ALERT_FILE).read_text(encoding="utf-8")
    assert "the daily report for p has not run" in written

    code, text = run(tmp_path, WED_NIGHT, "--health")
    assert code == 1
    assert "OPEN run_missed p" in text and "(already announced)" in text
    assert "Health: 1 problem(s) open, 0 announced now." in text
    assert (tmp_path / ALERT_FILE).read_text(encoding="utf-8") == written


def test_health_needs_no_credentials_and_reports_why_a_project_could_not_run(tmp_path):
    write_project(tmp_path, "q.yaml", project_id="q", sources=["jira"], jira={"base_url": "https://j.example.invalid", "project_keys": ["Q"]})
    tuesday_morning = datetime(2026, 10, 13, 4, 30, tzinfo=timezone.utc)  # 10:00 in Colombo: the worker starts, then the 17:30 run is due and fails
    code, _ = run(tmp_path, tuesday_morning, "--once", "--project", "q", "--kind", "daily", "--date", "2026-10-13")
    assert code == 1  # q cannot start: its Jira token is not set
    code, text = run(tmp_path, TUE_EVENING, "--health", "--only", "q")  # the secrets provider is empty here too
    assert code == 1
    assert "ALERT run_failed q" in text
    assert "JIRA_API_TOKEN" in (tmp_path / ALERT_FILE).read_text(encoding="utf-8")


def test_health_teams_mode_is_refused_unless_power_automate_is_set(tmp_path, monkeypatch):
    started_on_tuesday(tmp_path)
    monkeypatch.delenv("TEAMS_PUBLISHER_MODE", raising=False)
    code, text = run(tmp_path, WED_NIGHT, "--health", "--publisher", "teams")
    assert code == 2
    assert "TEAMS_PUBLISHER_MODE=power_automate" in text
    assert not (tmp_path / ALERT_FILE).exists()


def test_the_worker_announces_what_it_finds_when_it_starts(tmp_path):
    started_on_tuesday(tmp_path)
    code, text = run(tmp_path, WED_NIGHT, "--no-catch-up")
    assert code == 0
    assert "ALERT run_missed p" in text
    assert f"Alerts: written to {ALERT_FILE} (nothing is posted); checked every 10 minutes." in text


def test_a_run_the_worker_makes_up_at_start_is_not_announced_as_missed(tmp_path):
    started_on_tuesday(tmp_path)
    code, text = run(tmp_path, WED_NIGHT)
    assert code == 0
    assert "Catch-up: p daily for 2026-10-14" in text
    assert "ALERT" not in text


def test_the_alert_file_can_be_moved(tmp_path):
    started_on_tuesday(tmp_path)
    run(tmp_path, WED_NIGHT, "--health", "--alert-file", "elsewhere/alerts.txt")
    assert "has not run" in (tmp_path / "elsewhere" / "alerts.txt").read_text(encoding="utf-8")
    assert not (tmp_path / ALERT_FILE).exists()


def test_health_cannot_be_combined_with_a_run(tmp_path):
    mock_project(tmp_path)
    with pytest.raises(SystemExit):
        run(tmp_path, WED_NIGHT, "--health", "--once")


def test_in_shadow_mode_an_alert_never_goes_to_the_reports_shadow_file_even_with_an_alerts_channel(tmp_path):
    mock_project(tmp_path)
    write_project(tmp_path, "p.yaml", project_id="p", sources=["mock"], mock={"entries": "entries.json"}, alerts={"channel": "ops-channel"})
    run(tmp_path, TUE_EVENING, "--once", "--project", "p", "--kind", "daily", "--date", "2026-10-13")
    code, text = run(tmp_path, WED_NIGHT, "--no-catch-up")
    assert code == 0 and "ALERT run_missed p" in text
    assert "has not run" in (tmp_path / ALERT_FILE).read_text(encoding="utf-8")
    shadow = tmp_path / "data" / "logs" / "worklog_shadow.log"
    assert not shadow.exists() or "has not run" not in shadow.read_text(encoding="utf-8")


def test_in_teams_mode_the_start_up_line_only_promises_a_post_to_projects_that_have_an_alerts_channel(tmp_path, monkeypatch):
    mock_project(tmp_path)
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "mock")  # the mock publisher is not Power Automate, so the real one is refused; this test only needs the wording
    from worklog import cli

    class Quiet:
        def post_channel_message(self, channel_id, content):
            return "ok"

    monkeypatch.setattr(cli, "build_publisher", lambda kind, shadow_path: Quiet())
    code, text = run(tmp_path, TUE_EVENING, "--publisher", "teams")
    assert code == 0
    assert "and posted to the alerts channel of each project that has one" in text
    assert "each project's alerts channel" not in text
