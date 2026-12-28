"""People are shown by name: a message's author name is kept, and a roster can be set with names."""

import json
import subprocess
import sys
from pathlib import Path

from p1.adapters.teams_reader import TeamsMessage
from p1.adapters.teams_reader_graph import GraphTeamsReader
from p1.config import channel_settings
from p1.config.loader import ChannelConfigStore
from p1.ingestion.channel_roster import ChannelRoster
from p1.storage.db import init_db
from p1.storage.members_repo import stored_display_name, update_display_names
from p1.storage.messages_repo import MessageStore

REPO = Path(__file__).resolve().parents[2]
CHANNEL = "19:standin@thread.tacv2"
ANN, BEN = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


def message(number: int, author: str, name: str | None) -> TeamsMessage:
    return TeamsMessage(
        id=str(number), channel_id=CHANNEL, author_id=author, author_name=name, posted_at="2026-12-01T09:00:00Z"
    )


def config_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "channels"
    folder.mkdir()
    (folder / "channel.yaml").write_text(
        f'channel_id: "{CHANNEL}"\ndisplay_name: Stand in\nallowlisted: true\nroster: [Nobody is listed yet]\n'
        'update_window_start: "00:00:00"\nupdate_window_end: "17:30:00"\ntimezone: Asia/Colombo\n'
        'working_days: [Mon]\ndaily_digest_time: "17:30:00"\nweekly_digest_day: Fri\n'
        'weekly_digest_time: "17:45:00"\nnudge_enabled: true\nchannel_owner_id: owner@example.test\n'
    )
    return folder


def database(tmp_path: Path) -> Path:
    db = tmp_path / "p1.db"
    init_db(db)
    ChannelConfigStore(config_folder(tmp_path)).sync_to_db(db)
    return db


def test_graphs_message_carries_the_authors_name():
    item = {"id": "1", "from": {"user": {"id": ANN, "displayName": "Ann Example"}}, "body": {"content": "done"}}

    assert GraphTeamsReader._parse_message(item, CHANNEL).author_name == "Ann Example"


def test_an_author_is_stored_by_name_and_a_later_message_names_one_stored_by_id(tmp_path):
    db = database(tmp_path)
    store = MessageStore(db)

    store.upsert_messages([message(1, ANN, "Ann Example"), message(2, BEN, None)])
    assert stored_display_name(ANN, db_path=db) == "Ann Example"
    assert stored_display_name(BEN, db_path=db) == BEN

    store.upsert_messages([message(3, BEN, "Ben Example")])
    assert stored_display_name(BEN, db_path=db) == "Ben Example"


def test_a_message_never_replaces_a_name_already_set(tmp_path):
    db = database(tmp_path)
    update_display_names({ANN: "Ann Confirmed"}, db_path=db)

    MessageStore(db).upsert_messages([message(1, ANN, "annie")])

    assert stored_display_name(ANN, db_path=db) == "Ann Confirmed"


def test_people_set_with_names_are_the_roster_before_the_agent_has_ever_run(tmp_path):
    db, config = tmp_path / "p1.db", ChannelConfigStore(config_folder(tmp_path))

    said, settings = channel_settings.set_people(
        CHANNEL,
        [{"id": ANN, "name": "Ann Example"}, {"id": BEN, "name": "Ben Example"}],
        updated_by="owner@example.test",
        db_path=db,
        store=config,
    )

    assert said == "Saved. 2 people are on the roster."
    assert [person["name"] for person in settings["roster"]] == ["Ann Example", "Ben Example"]

    class Reader:
        def list_channel_members(self, channel_id):
            raise RuntimeError("403")

    ChannelRoster(store=config).keep(Reader(), CHANNEL, db, lambda line: None)
    assert config.get_effective_config(CHANNEL, db_path=db).roster == [ANN, BEN]


def test_the_command_refuses_a_list_without_names_and_changes_nothing(tmp_path):
    folder = config_folder(tmp_path)
    run = subprocess.run(
        [sys.executable, str(REPO / "scripts/channel_config_cli.py"), "--db-path", str(tmp_path / "p1.db"),
         "members", CHANNEL, "--updated-by", "owner@example.test", f"--people={json.dumps([{'id': ANN}])}"],
        cwd=REPO, env={"P1_CHANNELS_DIR": str(folder), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=False,
    )

    assert run.returncode == 1, run.stderr
    assert json.loads(run.stdout.splitlines()[-1]) == {"ok": False, "said": "Every name needs some text."}
    assert not (tmp_path / "p1.db").exists()
