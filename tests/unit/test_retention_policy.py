"""The retention period a person sets in DEB: stored in the audit table, shown and changed by a command, run nightly."""
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from p1.storage.db import get_connection, init_db
from p1.storage.retention import RETENTION_ENV, RetentionConfigError
from p1.storage.retention_job import run_retention_job
from p1.storage.retention_policy import (
    MIN_RETENTION_DAYS,
    current_setting,
    effective_days,
    save_setting,
)

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "p1.db")
    init_db(path)
    conn = get_connection(path)
    conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES ('c1', 'One', 1)")
    conn.execute("INSERT INTO members (id, display_name) VALUES ('a', 'Alice')")
    conn.commit()
    conn.close()
    return path


def _message(db_path, message_id, posted_at):
    conn = get_connection(db_path)
    conn.execute(
        "INSERT INTO messages (id, channel_id, author_id, posted_at, body_raw, body_normalized) "
        "VALUES (?, 'c1', 'a', ?, 'x', 'x')", (message_id, posted_at),
    )
    conn.commit()
    conn.close()


def _count(db_path, table):
    conn = get_connection(db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _cli():
    spec = importlib.util.spec_from_file_location("retention_cli", SCRIPTS / "retention_cli.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(cli, db_path, tmp_path, *argv, capsys):
    code = cli.main(["--db-path", db_path, "--cache-dir", str(tmp_path / "cache"), *argv])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


# --- the setting ---------------------------------------------------------------------------------------------------

def test_with_nothing_set_there_is_no_setting_and_nothing_to_delete(db_path):
    assert current_setting(db_path) is None
    assert effective_days(db_path, {}) is None


def test_the_newest_setting_wins_and_the_history_stays_in_the_audit_table(db_path):
    save_setting(60, "Sharon Silva", db_path)
    save_setting(90, "Sharon Silva", db_path)

    setting = current_setting(db_path)
    assert (setting.days, setting.set_by) == (90, "Sharon Silva")
    assert _count(db_path, "audit") == 2


def test_a_person_can_turn_deletion_off_and_that_beats_the_environment(db_path):
    save_setting(60, "Sharon Silva", db_path)
    save_setting(None, "Sharon Silva", db_path)

    assert current_setting(db_path).days is None
    assert effective_days(db_path, {RETENTION_ENV: "45"}) is None


def test_a_setting_made_in_deb_beats_the_environment_and_the_environment_is_the_fallback(db_path):
    assert effective_days(db_path, {RETENTION_ENV: "45"}) == 45
    save_setting(60, "Sharon Silva", db_path)
    assert effective_days(db_path, {RETENTION_ENV: "45"}) == 60


@pytest.mark.parametrize("days", [1, MIN_RETENTION_DAYS - 1, 3651, 0, -5])
def test_a_period_that_would_starve_the_weekly_roll_up_or_is_absurd_is_refused_and_not_recorded(db_path, days):
    with pytest.raises(RetentionConfigError):
        save_setting(days, "Sharon Silva", db_path)
    assert current_setting(db_path) is None


# --- the nightly job -----------------------------------------------------------------------------------------------

def test_the_nightly_job_does_nothing_when_no_period_is_set(db_path, monkeypatch):
    monkeypatch.delenv(RETENTION_ENV, raising=False)
    _message(db_path, "old", "2020-01-01T10:00:00+00:00")
    lines = []

    run_retention_job(db_path, cache_dir=None, log=lines.append)

    assert _count(db_path, "messages") == 1 and lines == []


def test_the_nightly_job_deletes_what_is_past_the_period_a_person_set(db_path, monkeypatch):
    monkeypatch.delenv(RETENTION_ENV, raising=False)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _message(db_path, "old", "2020-01-01T10:00:00+00:00")
    _message(db_path, "new", now)
    save_setting(60, "Sharon Silva", db_path)
    lines = []

    run_retention_job(db_path, cache_dir=None, log=lines.append)

    conn = get_connection(db_path)
    assert [r["id"] for r in conn.execute("SELECT id FROM messages")] == ["new"]
    conn.close()
    assert len(lines) == 1 and "kept 60 days" in lines[0] and "deleted 1 message(s)" in lines[0]


def test_a_failing_clean_up_is_logged_and_never_raised(tmp_path):
    lines = []

    run_retention_job(str(tmp_path / "not-a-database-folder" / "x.db"), cache_dir=None, log=lines.append)

    assert len(lines) == 1 and lines[0].startswith("[retention] FAILED")


@pytest.mark.parametrize("runner", ["live_runner_p1_agent_test.py", "live_runner_teams_agent_test.py"])
def test_each_live_runner_schedules_the_nightly_clean_up(runner):
    source = (SCRIPTS / runner).read_text()
    assert "run_retention_job," in source and 'id=f"retention:{CHANNEL_ID}"' in source
    assert '"db_path": LIVE_DB_PATH, "log": _log' in source


# --- the command DEB runs ------------------------------------------------------------------------------------------

def test_show_says_nothing_is_set_before_anyone_sets_it(db_path, tmp_path, capsys):
    code, said = _run(_cli(), db_path, tmp_path, "show", capsys=capsys)

    assert code == 0 and said["ok"] is True
    retention = said["retention"]
    assert (retention["set"], retention["days"], retention["now_deletable"]) == (False, None, None)
    assert (retention["min_days"], retention["max_days"]) == (35, 3650)


def test_preview_counts_what_a_period_would_delete_and_deletes_nothing(db_path, tmp_path, capsys):
    _message(db_path, "old", "2020-01-01T10:00:00+00:00")

    code, said = _run(_cli(), db_path, tmp_path, "preview", "--days=60", capsys=capsys)

    assert code == 0 and said["preview"]["messages"] == 1
    assert _count(db_path, "messages") == 1 and _count(db_path, "audit") == 0


def test_save_records_who_and_show_then_reports_it(db_path, tmp_path, capsys):
    _message(db_path, "old", "2020-01-01T10:00:00+00:00")

    code, said = _run(_cli(), db_path, tmp_path, "save", "--days=60", "--updated-by", "Sharon Silva", capsys=capsys)

    assert code == 0 and "60 days" in said["said"] and said["changed"] is True
    assert said["retention"]["days"] == 60 and said["retention"]["set_by"] == "Sharon Silva"
    assert said["retention"]["now_deletable"]["messages"] == 1
    assert _count(db_path, "messages") == 1  # saving the setting deletes nothing; the nightly job does


def test_save_the_same_thing_again_changes_nothing_and_adds_no_audit_row(db_path, tmp_path, capsys):
    cli = _cli()
    _run(cli, db_path, tmp_path, "save", "--days=60", "--updated-by", "Sharon Silva", capsys=capsys)

    code, said = _run(cli, db_path, tmp_path, "save", "--days=60", "--updated-by", "Sharon Silva", capsys=capsys)

    assert code == 0 and said["changed"] is False and said["said"].startswith("Nothing to change")
    assert _count(db_path, "audit") == 1


def test_save_off_turns_deletion_off(db_path, tmp_path, capsys):
    cli = _cli()
    _run(cli, db_path, tmp_path, "save", "--days=60", "--updated-by", "Sharon Silva", capsys=capsys)

    code, said = _run(cli, db_path, tmp_path, "save", "--days=off", "--updated-by", "Sharon Silva", capsys=capsys)

    assert code == 0 and said["said"] == "Deletion is off." and said["retention"]["days"] is None


@pytest.mark.parametrize("days", ["7", "abc", "99999", ""])
def test_save_refuses_a_period_that_cannot_be_used_in_a_sentence(db_path, tmp_path, capsys, days):
    code, said = _run(_cli(), db_path, tmp_path, "save", f"--days={days}", "--updated-by", "Sharon Silva", capsys=capsys)

    assert code == 1 and said["ok"] is False and "days" in said["said"]
    assert "invalid literal" not in said["said"]
    assert _count(db_path, "audit") == 0
