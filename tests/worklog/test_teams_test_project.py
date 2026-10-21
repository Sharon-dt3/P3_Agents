from __future__ import annotations

from pathlib import Path

from worklog.approval_cli import main as approve_main
from worklog.cli import main as worker_main
from worklog.secrets import EnvSecretProvider
from worklog.wiring import load_projects

REPO = Path(__file__).resolve().parents[2]
TEAMS_AGENT_TEST_ID = "19:ID3C8qqqxb40IRhNJ3xvts2BWAgRac3SxYwm9XyBEGM1@thread.tacv2"


def test_the_test_project_targets_teams_agent_test_with_named_approvers_and_never_auto_approves():
    loaded = load_projects(REPO / "config" / "projects")
    assert loaded.errors == []
    config = next(c for c in loaded.projects if c.project_id == "v2-teams-test")
    assert config.target_channel_id == TEAMS_AGENT_TEST_ID
    assert config.approvers and config.auto_approve_after_first is False
    assert "TEST" in config.display_name and "sample data" in config.display_name
    assert config.sources == ("mock",)


def test_the_target_matches_the_channel_the_rest_of_the_system_uses():
    channel_file = (REPO / "config" / "channels" / "teams-agent-test.yaml").read_text(encoding="utf-8")
    assert TEAMS_AGENT_TEST_ID in channel_file


def test_the_test_project_makes_a_clearly_labelled_report_and_posts_nothing(tmp_path):
    out: list[str] = []
    code = worker_main(
        ["--once", "--project", "v2-teams-test", "--kind", "daily", "--date", "2026-10-13", "--db", str(tmp_path / "w.db"), "--shadow-file", str(tmp_path / "s.log")],
        secrets=EnvSecretProvider({}),
        base_dir=REPO,
        print_fn=out.append,
    )
    text = "\n".join(out)
    assert code == 0
    assert "awaiting_approval" in text
    assert "**V2 TEST (sample data, not real work records): time recorded on Tue 13 Oct**" in text
    assert not (tmp_path / "s.log").exists()


def test_only_the_named_approvers_can_decide_the_test_report(tmp_path):
    worker_main(
        ["--once", "--project", "v2-teams-test", "--kind", "daily", "--date", "2026-10-13", "--db", str(tmp_path / "w.db"), "--shadow-file", str(tmp_path / "s.log")],
        secrets=EnvSecretProvider({}),
        base_dir=REPO,
        print_fn=lambda _: None,
    )
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(tmp_path / "w.db")) as conn:
        (pid,) = conn.execute("SELECT id FROM proposals").fetchone()
    # the approve command reads --db relative to base_dir, so give it the absolute scratch path
    out: list[str] = []
    code = approve_main(["--db", str(tmp_path / "w.db"), "--as", "intruder@example.invalid", "approve", pid[:8]], base_dir=REPO, print_fn=out.append)
    assert code == 2 and "not one of this project's approvers" in "\n".join(out)
    assert not (tmp_path / "s.log").exists()


def test_the_worker_and_the_approve_command_stop_with_a_clear_message_when_teams_is_not_set_up(tmp_path, monkeypatch):
    monkeypatch.delenv("TEAMS_PUBLISHER_MODE", raising=False)
    out: list[str] = []
    code = worker_main(
        ["--once", "--project", "v2-teams-test", "--kind", "daily", "--date", "2026-10-13", "--publisher", "teams", "--db", str(tmp_path / "w.db")],
        secrets=EnvSecretProvider({}),
        base_dir=REPO,
        print_fn=out.append,
    )
    assert code == 2 and "could not set up the publisher" in "\n".join(out) and "power_automate" in "\n".join(out)
    worker_main(
        ["--once", "--project", "v2-teams-test", "--kind", "daily", "--date", "2026-10-13", "--db", str(tmp_path / "w.db")],
        secrets=EnvSecretProvider({}),
        base_dir=REPO,
        print_fn=lambda _: None,
    )
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(tmp_path / "w.db")) as conn:
        (pid,) = conn.execute("SELECT id FROM proposals").fetchone()
    out = []
    code = approve_main(["--db", str(tmp_path / "w.db"), "--publisher", "teams", "--as", "SharonS@digitalt3.com", "approve", pid[:8]], base_dir=REPO, print_fn=out.append)
    assert code == 2 and "could not set up the publisher" in "\n".join(out)
    import sqlite3 as _s

    with closing(_s.connect(tmp_path / "w.db")) as conn:
        assert conn.execute("SELECT status FROM proposals").fetchone()[0] == "pending"  # nothing was approved on the way
