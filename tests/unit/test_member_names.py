"""Real names for the digest: Graph's member list first, the committed names file as the backstop."""

from types import SimpleNamespace

import pytest

from p1.ingestion.member_names import MemberNameRefresher
from p1.storage.db import get_connection, init_db
from p1.storage.members_repo import apply_known_names, update_display_names


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    init_db(path)
    conn = get_connection(path)
    conn.execute("INSERT INTO members (id, display_name) VALUES ('u1', 'u1')")  # the auto-registered placeholder
    conn.commit()
    conn.close()
    return path


def _name(db_path, member_id):
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT display_name FROM members WHERE id = ?", (member_id,)).fetchone()
    finally:
        conn.close()
    return row["display_name"] if row else None


class Reader:
    def __init__(self, members=None, error=None):
        self.members, self.error, self.calls = members or [], error, 0

    def list_channel_members(self, channel_id):
        self.calls += 1
        if self.error:
            raise self.error
        return [SimpleNamespace(id=i, display_name=n) for i, n in self.members]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_update_display_names_replaces_a_placeholder_adds_new_members_and_ignores_empty_names(db_path):
    changed = update_display_names({"u1": "Una One", "u2": "Two Two", "u3": "", "": "x"}, db_path=db_path)

    assert changed == 2
    assert _name(db_path, "u1") == "Una One" and _name(db_path, "u2") == "Two Two"
    assert _name(db_path, "u3") is None
    assert update_display_names({"u1": "Una One"}, db_path=db_path) == 0  # nothing changed, nothing counted


def test_names_from_graph_are_recorded_and_logged(db_path):
    logs = []

    MemberNameRefresher().refresh(Reader([("u1", "Una One")]), "c1", db_path, logs.append)

    assert _name(db_path, "u1") == "Una One"
    assert logs == ["[names] 1 name(s) updated from Graph"]


def test_a_failed_member_list_is_logged_once_and_not_asked_again_for_an_hour(db_path):
    clock, logs, reader = Clock(), [], Reader(error=PermissionError("403"))
    refresher = MemberNameRefresher(retry_seconds=3600, clock=clock)

    refresher.refresh(reader, "c1", db_path, logs.append)
    clock.now += 300
    refresher.refresh(reader, "c1", db_path, logs.append)  # five minutes later: not asked again, not logged again
    assert reader.calls == 1
    assert len(logs) == 1 and "ChannelMember.Read.All" in logs[0]

    clock.now += 3600
    refresher.refresh(reader, "c1", db_path, logs.append)  # an hour on: asked again, still logged only once
    assert reader.calls == 2
    assert len(logs) == 1


def test_a_recovered_member_list_is_used_and_a_later_failure_is_logged_again(db_path):
    clock, logs = Clock(), []
    refresher = MemberNameRefresher(retry_seconds=60, clock=clock)
    refresher.refresh(Reader(error=OSError("down")), "c1", db_path, logs.append)
    clock.now += 61
    refresher.refresh(Reader([("u1", "Una One")]), "c1", db_path, logs.append)
    assert _name(db_path, "u1") == "Una One"

    clock.now += 61
    refresher.refresh(Reader(error=OSError("down again")), "c1", db_path, logs.append)

    assert sum("unavailable" in line for line in logs) == 2


def test_the_known_names_file_still_applies_when_graph_cannot_be_asked(db_path, tmp_path, monkeypatch):
    names = tmp_path / "names.yaml"
    names.write_text("u1: Una From File\n")
    monkeypatch.setattr(
        "p1.ingestion.member_names.apply_known_names",
        lambda *, db_path: apply_known_names(db_path=db_path, known_names_path=names),
    )

    MemberNameRefresher().refresh(Reader(error=PermissionError("403")), "c1", db_path, lambda _: None)

    assert _name(db_path, "u1") == "Una From File"


def test_a_broken_names_file_is_logged_and_never_raised(db_path, monkeypatch):
    def broken(*, db_path):
        raise ValueError("bad yaml")

    monkeypatch.setattr("p1.ingestion.member_names.apply_known_names", broken)
    logs = []

    MemberNameRefresher().refresh(Reader([("u1", "Una One")]), "c1", db_path, logs.append)

    assert any("known_member_names.yaml not applied" in line for line in logs)


# --- the two live runners call it, after the replies and before the labels -----------------------------------------

@pytest.mark.parametrize("module", ["live_runner_p1_agent_test", "live_runner_teams_agent_test"])
def test_each_live_runner_refreshes_names_between_the_reply_sync_and_the_classification(module, monkeypatch):
    import importlib
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    live = importlib.import_module(module)
    order = []
    monkeypatch.setattr(live, "_log", lambda line: None)
    monkeypatch.setattr(live, "get_access_token", lambda **kwargs: "token")
    monkeypatch.setattr(live, "ChannelConfigStore", lambda: SimpleNamespace(
        get_effective_config=lambda *a, **k: "config", team_id_for=lambda _channel, default: default,
        history_start_for=lambda _channel: None,
    ))
    monkeypatch.setattr(live, "GraphTeamsReader", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(
        live, "ScopedTeamsReader",
        lambda raw, **kwargs: SimpleNamespace(note_known_message=lambda *a: None, marker="reader"),
    )
    monkeypatch.setattr(live, "SyncStateStore", lambda db: SimpleNamespace(list_old_root_ids=lambda ch: []))
    monkeypatch.setattr(live, "MessageStore", lambda db: SimpleNamespace(list_root_message_ids=lambda ch: ["r1"]))
    monkeypatch.setattr(live, "sync_channel", lambda *a, **k: SimpleNamespace(resynced=False, messages_ingested=0))
    monkeypatch.setattr(live, "sync_channel_replies", lambda *a, **k: order.append("replies") or 0)
    monkeypatch.setattr(live, "_load_channel_messages", lambda *a, **k: [])
    monkeypatch.setattr(live, "classify_and_persist", lambda *a, **k: order.append("classify") or [])
    monkeypatch.setattr(
        live._member_names, "refresh",
        lambda reader, channel_id, db_path, log: order.append(("names", reader.marker, channel_id, db_path)),
    )

    live._ingest_and_classify(tenant_id="t", client_id="c", team_id="team", gateway=object(), db_path="db")

    assert order == ["replies", ("names", "reader", live.CHANNEL_ID, "db"), "classify"]
