"""A channel may be in another Team, may be read from a start date, and an exception may end on a day."""

from __future__ import annotations

from datetime import date

import httpx

from p1.adapters.teams_publisher_power_automate import PowerAutomateTeamsPublisher
from p1.adapters.teams_reader import MessagePage, TeamsMessage
from p1.config import channel_settings
from p1.config.loader import ChannelConfigStore
from p1.config.schema import ChannelConfig
from p1.ingestion.sync import sync_channel, sync_channel_replies
from p1.storage.db import get_connection, init_db
from p1.storage.messages_repo import MessageStore
from p1.storage.sync_state import SyncStateStore

CHANNEL = "19:start@thread.tacv2"
ANN = "11111111-1111-1111-1111-111111111111"
BEN = "22222222-2222-2222-2222-222222222222"

FILE = f"""\
channel_id: "{CHANNEL}"
display_name: "Start test"
team_id: "{{team}}"
history_start: "{{start}}"
roster: ["{ANN}", "{BEN}"]
update_window_start: "00:00:00"
update_window_end: "17:30:00"
timezone: Asia/Colombo
working_days: [Mon, Tue, Wed, Thu, Fri]
daily_digest_time: "17:30:00"
weekly_digest_day: Fri
weekly_digest_time: "17:45:00"
channel_owner_id: "owner@example.com"
"""


def _store(tmp_path, team="", start=""):
    folder = tmp_path / "channels"
    folder.mkdir()
    (folder / "channel.yaml").write_text(FILE.replace("{team}", team).replace("{start}", start), encoding="utf-8")
    db = tmp_path / "p1.db"
    init_db(db)
    store = ChannelConfigStore(folder)
    store.sync_to_db(db)
    return store, db


def test_an_empty_team_and_start_date_mean_the_usual_team_and_the_whole_channel(tmp_path):
    store, _ = _store(tmp_path)
    assert store.team_id_for(CHANNEL, "usual") == "usual"
    assert store.history_start_for(CHANNEL) is None


def test_a_channel_names_its_own_team_and_start_date(tmp_path):
    store, _ = _store(tmp_path, team="other-team", start="2026-12-20")
    assert store.team_id_for(CHANNEL, "usual") == "other-team"
    assert store.history_start_for(CHANNEL) == "2026-12-20"


def _message(key, posted, root=None):
    return TeamsMessage(id=key, channel_id=CHANNEL, author_id=ANN, thread_root_id=root, posted_at=posted, body="An update")


class _Reader:
    def __init__(self, roots, replies):
        self._roots, self._replies = roots, replies

    def list_messages(self, channel_id, since=None, delta_token=None):
        return MessagePage(messages=self._roots, delta_token="next", has_more=False)

    def list_replies(self, message_id):
        return self._replies.get(message_id, [])


def test_older_messages_are_not_stored_but_new_replies_to_last_weeks_threads_are(tmp_path):
    _, db = _store(tmp_path)
    reader = _Reader(
        [_message("long-ago", "2026-10-01T04:00:00Z"), _message("last-week", "2026-12-15T04:00:00Z"),
         _message("new", "2026-12-21T04:00:00Z")],
        {"last-week": [_message("old-reply", "2026-12-16T04:00:00Z", "last-week"),
                       _message("new-reply", "2026-12-22T04:00:00Z", "last-week")]},
    )
    state, messages = SyncStateStore(db), MessageStore(db)
    sync_channel(reader, CHANNEL, state, messages, since="2026-12-20")
    assert state.list_old_root_ids(CHANNEL) == ["last-week"]
    roots = messages.list_root_message_ids(CHANNEL) + state.list_old_root_ids(CHANNEL)
    assert sync_channel_replies(reader, CHANNEL, roots, messages, since="2026-12-20") == 1
    conn = get_connection(db)
    stored = sorted(row["id"] for row in conn.execute("SELECT id FROM messages"))
    conn.close()
    assert stored == ["new", "new-reply"]


def test_an_exception_with_an_end_date_applies_until_that_day_and_no_longer(tmp_path):
    store, db = _store(tmp_path)
    version = store.get_effective_config(CHANNEL, db_path=db).version
    _, now = channel_settings.save(
        CHANNEL,
        {"version": version, "exceptions": [{"member_id": ANN, "reason": "Leave", "until": "2026-12-24"},
                                           {"member_id": BEN, "reason": "Away", "until": ""}]},
        updated_by="someone", db_path=db, store=store,
    )
    assert [each.get("until") for each in now["exceptions"]] == ["2026-12-24", None]
    config = store.get_effective_config(CHANNEL, db_path=db)
    assert config.excepted_ids_on(date(2026, 12, 24)) == {ANN, BEN}
    assert config.excepted_ids_on(date(2026, 12, 25)) == {BEN}


def test_an_end_date_that_is_not_a_date_is_refused(tmp_path):
    store, db = _store(tmp_path)
    version = store.get_effective_config(CHANNEL, db_path=db).version
    changes = {"version": version, "exceptions": [{"member_id": ANN, "reason": "Leave", "until": "Friday"}]}
    try:
        channel_settings.save(CHANNEL, changes, updated_by="someone", db_path=db, store=store)
    except channel_settings.SettingsRefused as refused:
        assert "not a date" in str(refused)
    else:
        raise AssertionError("an end date that is not a date was saved")


def test_an_exception_without_an_end_is_stored_as_before():
    config = ChannelConfig.model_validate(
        {"channel_id": CHANNEL, "display_name": "x", "roster": [ANN], "update_window_start": "00:00",
         "update_window_end": "17:30", "timezone": "Asia/Colombo", "working_days": ["Mon"],
         "daily_digest_time": "17:30", "weekly_digest_day": "Fri", "weekly_digest_time": "17:45",
         "channel_owner_id": "o", "exceptions": [{"member_id": ANN, "reason": "Leave"}]}
    )
    assert config.exceptions[0].model_dump(mode="json", exclude_none=True) == {"member_id": ANN, "reason": "Leave"}


def test_a_post_names_the_team_only_for_a_channel_that_has_its_own():
    sent = []

    def answer(request):
        sent.append(request.read())
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(answer))
    publisher = PowerAutomateTeamsPublisher(
        "https://flow.example/run", client=client, team_id_for={"19:other": "other-team"}.get,
    )
    publisher.post_channel_message("19:other", "hello")
    publisher.post_channel_message("19:usual", "hello")
    publisher.post_direct_message(ANN, "hello")
    assert b"other-team" in sent[0]
    assert b"team_id" not in sent[1] and b"team_id" not in sent[2]
