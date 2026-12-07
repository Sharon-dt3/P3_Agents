"""What DEB shows and changes of a channel's settings (p1.config.channel_settings and its script).

Every test works on a database made in tmp_path; none touches data/p1_live.db."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from p1.config import channel_settings
from p1.config.channel_settings import SettingsRefused
from p1.config.loader import ChannelConfigStore
from p1.storage.db import get_connection, run_migrations

CHANNEL = {
    "channel_id": "chn-alpha", "display_name": "Project Alpha", "allowlisted": True,
    "roster": ["priya", "james", "wei"],
    "update_window_start": "09:00:00", "update_window_end": "11:00:00",
    "timezone": "Asia/Colombo", "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
    "daily_digest_time": "11:30:00", "weekly_digest_day": "Fri", "weekly_digest_time": "16:00:00",
    "channel_owner_id": "priya",
    "exceptions": [{"member_id": "wei", "reason": "Leave until Friday"}],
}
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def world(tmp_path):
    config_dir = tmp_path / "channels"
    config_dir.mkdir()
    (config_dir / "chn-alpha.yaml").write_text(yaml.safe_dump(CHANNEL))
    db_path = tmp_path / "settings.db"
    run_migrations(db_path)
    store = ChannelConfigStore(config_dir)
    store.sync_to_db(db_path)
    conn = get_connection(db_path)
    conn.execute("INSERT OR REPLACE INTO members (id, display_name) VALUES ('priya', 'Priya Sharma')")
    conn.commit()
    conn.close()
    return store, db_path


def audit_rows(db_path):
    conn = get_connection(db_path)
    try:
        return conn.execute("SELECT actor, details FROM audit WHERE action = 'channel_config.updated'").fetchall()
    finally:
        conn.close()


def test_show_gives_the_three_settings_with_names_beside_ids(world):
    store, db_path = world
    shown = channel_settings.show("chn-alpha", db_path=db_path, store=store)
    assert shown["name"] == "Project Alpha"
    assert shown["update_window_start"] == "09:00"
    assert shown["update_window_end"] == "11:00"
    assert shown["roster"][0] == {"member_id": "priya", "name": "Priya Sharma"}
    assert shown["roster"][1] == {"member_id": "james", "name": "james"}  # no name known: the id stands in
    assert shown["exceptions"] == [{"member_id": "wei", "name": "wei", "reason": "Leave until Friday"}]


def test_show_of_an_unknown_channel_is_refused_in_words(world):
    store, db_path = world
    with pytest.raises(SettingsRefused, match="no settings"):
        channel_settings.show("nope", db_path=db_path, store=store)


def test_save_changes_only_what_differs_and_leaves_one_audit_row(world):
    store, db_path = world
    said, now = channel_settings.save(
        "chn-alpha",
        {"version": 1, "roster": ["priya", "james"], "update_window_start": "09:00", "update_window_end": "10:30"},
        updated_by="sharon", db_path=db_path, store=store,
    )
    assert "version 2" in said
    assert [p["member_id"] for p in now["roster"]] == ["priya", "james"]
    assert now["update_window_end"] == "10:30"
    rows = audit_rows(db_path)
    assert [row["actor"] for row in rows] == ["sharon"]
    details = json.loads(rows[0]["details"])
    assert set(details) == {"roster", "update_window_end"}  # the unchanged start was not written


def test_asking_for_what_is_already_so_writes_nothing(world):
    store, db_path = world
    said, now = channel_settings.save(
        "chn-alpha", {"version": 1, "update_window_start": "09:00:00"}, updated_by="sharon", db_path=db_path, store=store
    )
    assert said.startswith("Nothing changed")
    assert now["version"] == 1
    assert audit_rows(db_path) == []


def test_a_change_made_on_an_old_version_is_refused_and_writes_nothing(world):
    store, db_path = world
    channel_settings.save("chn-alpha", {"version": 1, "roster": ["priya"]}, updated_by="a", db_path=db_path, store=store)
    with pytest.raises(SettingsRefused, match="changed after you opened"):
        channel_settings.save("chn-alpha", {"version": 1, "roster": ["wei"]}, updated_by="b", db_path=db_path, store=store)
    assert channel_settings.show("chn-alpha", db_path=db_path, store=store)["roster"][0]["member_id"] == "priya"
    assert len(audit_rows(db_path)) == 1


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"roster": []}, "at least one"),
        ({"roster": ["a", "a"]}, "twice"),
        ({"roster": ["a", " "]}, "needs some text"),
        ({"roster": ["x" * 201]}, "at most 200"),
        ({"update_window_start": "late"}, "not a time"),
        ({"update_window_end": "08:00"}, "after"),
        ({"exceptions": [{"member_id": "wei"}]}, "needs some text"),
        ({"exceptions": ["wei"]}, "names a person"),
        ({"channel_owner_id": "x"}, "Only the roster"),
    ],
)
def test_bad_changes_are_refused_in_a_sentence_and_write_nothing(world, changes, words):
    store, db_path = world
    with pytest.raises(SettingsRefused, match=words):
        channel_settings.save("chn-alpha", {"version": 1, **changes}, updated_by="s", db_path=db_path, store=store)
    assert audit_rows(db_path) == []
    assert channel_settings.show("chn-alpha", db_path=db_path, store=store)["version"] == 1


def run_script(db_path, *args):
    done = subprocess.run(
        [sys.executable, "scripts/channel_config_cli.py", "--db-path", str(db_path), *args],
        cwd=REPO, capture_output=True, text=True, check=False,
    )
    return done.returncode, done.stdout.strip()


def test_the_script_prints_one_json_line_and_its_exit_code_says_how_it_went(world):
    _, db_path = world
    code, out = run_script(db_path, "show", "chn-alpha")
    assert code == 0
    assert json.loads(out)["settings"]["name"] == "Project Alpha"

    code, out = run_script(db_path, "save", "chn-alpha", "--updated-by", "sharon", "--changes", '{"version": 1, "roster": ["priya"]}')
    assert (code, json.loads(out)["ok"]) == (0, True)

    code, out = run_script(db_path, "save", "chn-alpha", "--updated-by", "sharon", "--changes", '{"version": 1, "roster": ["wei"]}')
    assert code == 1
    assert json.loads(out) == {"ok": False, "said": "These settings changed after you opened them. Reload them, then make your change again."}

    code, out = run_script(db_path, "save", "chn-alpha", "--updated-by", "sharon", "--changes", "not json")
    assert (code, json.loads(out)["ok"]) == (1, False)
