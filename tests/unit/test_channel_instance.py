"""A channel added in DEB runs on the runner the first two channels use, pointed at its own folder.

Every path here is a temporary folder; nothing reaches Teams, Graph or a model.
"""

from __future__ import annotations

import importlib
import os
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from p1.adapters.teams_reader import TeamsMember
from p1.channel_instance import enter, settings_for
from p1.config.loader import ChannelConfigStore
from p1.config.schema import NOBODY_YET
from p1.ingestion.channel_roster import ChannelRoster
from p1.nudges.nudge_job import run_nudge_job
from p1.nudges.shared_cap import channel_ledgers, shared_cap_from_environment
from p1.publishing.daily_job import (
    FIRST_PUBLISH_APPROVER_ID,
    FIRST_PUBLISH_ENV,
    publish_approver,
)
from p1.reporting.commit_section import commit_section, repos_for
from p1.storage.db import get_connection, init_db

CHANNEL = "19:made-up-channel@thread.tacv2"


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "instances" / "channel-made-up"
    (folder / "channels").mkdir(parents=True)
    (folder / "channels" / "channel.yaml").write_text(
        f'channel_id: "{CHANNEL}"\ndisplay_name: "Made up"\nroster: ["{NOBODY_YET}"]\n'
        'update_window_start: "00:00:00"\nupdate_window_end: "00:01:00"\ntimezone: "UTC"\n'
        'working_days: ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]\ndaily_digest_time: "00:02:00"\n'
        'weekly_digest_day: "Fri"\nweekly_digest_time: "00:03:00"\nnudge_enabled: false\nchannel_owner_id: "owner"\n'
    )
    return folder


def _message(db: str, message_id: str, author: str, *, bot: int = 0) -> None:
    conn = get_connection(db)
    try:
        conn.execute("INSERT OR IGNORE INTO members (id, display_name) VALUES (?, ?)", (author, author))
        conn.execute(
            "INSERT INTO messages (id, channel_id, author_id, posted_at, is_deleted, is_bot, is_system, body_raw) "
            "VALUES (?, ?, ?, '2026-06-01T10:00:00Z', 0, ?, 0, 'text')",
            (message_id, CHANNEL, author, bot),
        )
        conn.commit()
    finally:
        conn.close()


def _seeded(tmp_path: Path) -> tuple[ChannelConfigStore, str]:
    folder = _folder(tmp_path)
    store, db = ChannelConfigStore(folder / "channels"), str(folder / "p1.db")
    init_db(db)
    store.sync_to_db(db)
    return store, db


def _roster(store: ChannelConfigStore, db: str) -> list[str]:
    return store.get_effective_config(CHANNEL, db_path=db).roster


def test_an_instance_is_pointed_at_its_own_folder_and_away_from_the_first_channels(tmp_path):
    environ = {"P1_DB_PATH": "data/p1_live.db", "SUPABASE_DB_URL": "x", "P1_BLOCKER_AGENT_SENDS": "1"}
    folder = _folder(tmp_path)
    instance = enter(folder, environ)
    assert (instance.name, instance.channel_id, instance.display_name) == ("channel-made-up", CHANNEL, "Made up")
    assert environ == {**settings_for(folder.resolve()), "P1_BLOCKER_AGENT_SENDS": "1"}  # what the folder does not set is left as it was
    assert environ["P1_DB_PATH"] == instance.db_path == str(folder.resolve() / "p1.db")
    assert environ["SUPABASE_DB_URL"] == ""
    assert "P1_BLOCKER_AGENT" not in settings_for(folder.resolve())  # the blocker check is on or off as for the first channels (.env)
    assert environ["P1_BLOCKER_AGENT_SENDS"] == "1"


def _name_repositories(folder: Path, *repositories: str) -> None:
    file = folder / "channels" / "channel.yaml"
    listed = ", ".join(f'"{each}"' for each in repositories)
    file.write_text(file.read_text() + f"repositories: [{listed}]\n")


def _repository(path: Path, *authors: str) -> Path:
    def git(*arguments: str, **environment: str) -> None:
        subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True, env={**os.environ, **environment})

    path.mkdir()
    git("init", "--quiet")
    for author in authors:
        when = "2026-06-01T09:00:00Z"
        git("commit", "--quiet", "--allow-empty", "-m", f"Work by {author}",
            GIT_AUTHOR_NAME=author, GIT_AUTHOR_EMAIL="a@example.org", GIT_AUTHOR_DATE=when,
            GIT_COMMITTER_NAME=author, GIT_COMMITTER_EMAIL="a@example.org", GIT_COMMITTER_DATE=when)
    return path


def test_an_instance_reads_the_repositories_its_own_channel_file_names_and_no_others(tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    _name_repositories(folder, "github:acme/claims-api", "github:acme/claims-web")
    monkeypatch.setattr(os, "environ", {**os.environ, "P1_CHANNEL_REPOS": "Made up=/somewhere/else"})

    enter(folder)

    assert [str(each) for each in repos_for("Made up", CHANNEL)] == ["github:acme/claims-api", "github:acme/claims-web"]


def test_an_instance_with_no_repositories_has_no_commit_section(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", {**os.environ, "P1_CHANNEL_REPOS": "Made up=/somewhere/else"})

    enter(_folder(tmp_path))

    assert commit_section("Made up", CHANNEL, date(2026, 6, 1), "UTC") == []


def test_an_instances_summary_lists_every_authors_commits(tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    _name_repositories(folder, str(_repository(tmp_path / "claims", "Ann", "Ben")))
    monkeypatch.setattr(os, "environ", {**os.environ, "P1_COMMIT_AUTHORS": "Someone=Ann"})

    enter(folder)
    lines = "\n".join(commit_section("Made up", CHANNEL, date(2026, 6, 1), "UTC"))

    assert "## Commits (2)" in lines and "Work by Ann" in lines and "Work by Ben" in lines


def test_a_folder_without_exactly_one_channel_is_refused(tmp_path):
    (tmp_path / "channels").mkdir()
    with pytest.raises(ValueError, match="exactly one"):
        enter(tmp_path, {})


class _Members:
    """The channel's member list as Teams gives it, or the refusal it gives without the permission."""

    def __init__(self, *people: str, refused: bool = False) -> None:
        self.people, self.refused, self.asked = list(people), refused, 0

    def list_channel_members(self, channel_id):
        self.asked += 1
        if self.refused:
            raise RuntimeError("403 Forbidden")
        return [TeamsMember(id=person, display_name=person.title()) for person in self.people]


def test_the_roster_is_the_channels_member_list_with_their_names(tmp_path):
    store, db = _seeded(tmp_path)
    said: list[str] = []
    roster = ChannelRoster(store=store)

    roster.keep(_Members("ben", "ana", "quiet"), CHANNEL, db, said.append)
    assert _roster(store, db) == ["ana", "ben", "quiet"]  # someone who has never posted is expected too
    conn = get_connection(db)
    try:
        assert conn.execute("SELECT display_name FROM members WHERE id = 'quiet'").fetchone()[0] == "Quiet"
    finally:
        conn.close()

    roster.keep(_Members("ana", "ben"), CHANNEL, db, said.append)  # someone left the channel
    assert _roster(store, db) == ["ana", "ben"]
    roster.keep(_Members("ana", "ben"), CHANNEL, db, said.append)
    assert len(said) == 2  # nothing to change, nothing written


def test_while_the_member_list_cannot_be_read_the_roster_is_who_has_posted(tmp_path):
    store, db = _seeded(tmp_path)
    said: list[str] = []
    now = [0.0]
    roster = ChannelRoster(store=store, clock=lambda: now[0])
    refused = _Members(refused=True)

    roster.keep(refused, CHANNEL, db, said.append)
    assert _roster(store, db) == [NOBODY_YET]  # nobody has posted either: left as it is
    _message(db, "m1", "ana")
    _message(db, "m2", "robot", bot=1)
    roster.keep(refused, CHANNEL, db, said.append)
    assert _roster(store, db) == ["ana"]
    assert refused.asked == 1  # not asked again straight after a refusal
    assert sum("ChannelMember.Read.All" in line for line in said) == 1

    now[0] = 3601
    roster.keep(_Members("ana", "quiet"), CHANNEL, db, said.append)  # the permission has been granted
    assert _roster(store, db) == ["ana", "quiet"]


def test_a_failed_read_does_not_shrink_a_member_list_to_the_posters(tmp_path):
    store, db = _seeded(tmp_path)
    roster = ChannelRoster(store=store)
    roster.keep(_Members("ana", "quiet"), CHANNEL, db, lambda _: None)
    _message(db, "m1", "ana")

    roster.keep(_Members(refused=True), CHANNEL, db, lambda _: None)

    assert _roster(store, db) == ["ana", "quiet"]


def test_a_roster_a_person_has_set_stays_as_they_set_it(tmp_path):
    store, db = _seeded(tmp_path)
    roster = ChannelRoster(store=store)
    roster.keep(_Members("ana", "ben"), CHANNEL, db, lambda _: None)

    store.update_channel_config(CHANNEL, roster=["ana"], updated_by="a person", db_path=db)
    roster.keep(_Members("ana", "ben", "cy"), CHANNEL, db, lambda _: None)

    assert _roster(store, db) == ["ana"]


def test_the_stand_in_of_an_unknown_roster_is_never_nudged(tmp_path):
    store, db = _seeded(tmp_path)
    config = store.get_effective_config(CHANNEL, db_path=db).model_copy(update={"nudge_enabled": True})

    assert run_nudge_job(CHANNEL, config, publisher=None, db_path=db) == []


def test_one_daily_nudge_limit_covers_the_first_channels_and_every_new_one(tmp_path):
    first = tmp_path / "data" / "p1_live.db"
    one, two = (tmp_path / "instances" / name / "p1.db" for name in ("channel-one", "channel-two"))
    for path in (first, one, two):
        path.parent.mkdir(parents=True)
        init_db(str(path))
    (tmp_path / "instances" / "not-a-channel").mkdir()
    conn = sqlite3.connect(one)  # no foreign keys: only the ledger row matters here
    try:
        conn.execute("INSERT INTO members (id, display_name) VALUES ('ana', 'Ana')")
        conn.execute(
            "INSERT INTO nudges (channel_id, member_id, date, idempotency_key, proposal_id, sent_at) "
            "VALUES ('c', 'ana', '2026-06-01', 'k', 'p', '2026-06-01T12:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()

    assert channel_ledgers(two) == [first.resolve(), one.resolve()]
    assert channel_ledgers(first) == [one.resolve(), two.resolve()]
    assert channel_ledgers(tmp_path / "elsewhere.db") == []
    for path in (first, two):
        cap = shared_cap_from_environment(path, {"P1_SHARED_NUDGE_CAP_PER_DAY": "1"})
        assert cap is not None and cap.reading("ana", "2026-06-01").reached


def test_an_instance_posts_with_the_roster_as_it_is_now_and_waits_while_nobody_is_known(tmp_path):
    import live_runner_channel as generic

    store, db = _seeded(tmp_path)
    folder = Path(db).parent
    given: list[list[str]] = []

    class Runner:
        _member_names = None

        @staticmethod
        def _log(message):
            pass

        @staticmethod
        def _run_with_retries_locked(label, job, kwargs):
            given.append(kwargs["config"].roster)

        @staticmethod
        def _catch_up(**kwargs):
            given.append(kwargs["config"].roster)

    before = dict(os.environ)
    try:
        instance = enter(folder)
        generic.point_at(Runner, instance)
        at_start = store.get_channel_config(CHANNEL)
        Runner._run_with_retries_locked("digest", None, {"config": at_start})
        Runner._catch_up(config=at_start)
        assert given == []  # nothing is posted about a stand-in

        ChannelRoster(store=store).keep(_Members("ana"), CHANNEL, db, lambda _: None)
        Runner._run_with_retries_locked("digest", None, {"config": at_start})
        Runner._catch_up(config=at_start)
        assert given == [["ana"], ["ana"]]
    finally:
        os.environ.clear()
        os.environ.update(before)


def test_a_channels_first_post_waits_for_a_person_unless_the_instance_says_otherwise(monkeypatch):
    monkeypatch.delenv(FIRST_PUBLISH_ENV, raising=False)
    assert publish_approver(True) is None
    assert publish_approver(False)
    monkeypatch.setenv(FIRST_PUBLISH_ENV, "1")
    assert publish_approver(True) == FIRST_PUBLISH_APPROVER_ID


class _Reader:
    """Stands in for Graph: one person, one update."""

    def __init__(self, **_):
        pass

    def list_channels(self):
        return []

    def list_messages(self, channel_id, since=None, delta_token=None):
        from datetime import datetime, timezone

        from p1.adapters.teams_reader import MessagePage, TeamsMessage

        message = TeamsMessage(
            id="m1", channel_id=channel_id, author_id="ana", body="I finished the sign-in page and tested it today.",
            posted_at=datetime.now(timezone.utc).isoformat(), permalink="https://example.test/m1",
        )
        return MessagePage(messages=[message], delta_token="next", has_more=False)

    def list_replies(self, message_id):
        return []

    def list_channel_members(self, channel_id):
        return []


def test_one_cycle_of_an_instance_reads_and_writes_only_its_own_folder(tmp_path, monkeypatch, capsys):
    """The whole runner, `--once`, with Graph, the model and Teams stood in for."""
    import live_runner_channel as generic
    import live_runner_p1_agent_test as runner

    runner = importlib.reload(runner)  # its own copy: what point_at sets is undone by the reload after
    try:
        folder = _folder(tmp_path)
        before = dict(os.environ)
        posted: list[tuple[str, str]] = []

        class Publisher:
            def post_channel_message(self, channel_id, content):
                posted.append((channel_id, content))
                return {"ok": True}

        class Gateway:
            def generate(self, *args, **kwargs):
                raise RuntimeError("no model in tests")

        try:
            instance = enter(folder)
            generic.point_at(runner, instance)
            for name in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "GRAPH_TEAM_ID"):
                monkeypatch.setenv(name, "stand-in")
            monkeypatch.setattr(runner, "get_access_token", lambda **_: "stand-in")
            monkeypatch.setattr(runner, "GraphTeamsReader", _Reader)
            monkeypatch.setattr(runner, "LLMGateway", Gateway)
            monkeypatch.setattr(runner, "get_teams_publisher", Publisher)
            runner.main(["--once"])
        finally:
            os.environ.clear()
            os.environ.update(before)

        store = ChannelConfigStore(folder / "channels")
        assert _roster(store, instance.db_path) == ["ana"]
        assert [channel for channel, _ in posted] in ([CHANNEL], [CHANNEL, CHANNEL])  # the weekly one too on a Friday
        conn = get_connection(instance.db_path)
        try:
            channels = [row[0] for row in conn.execute("SELECT DISTINCT channel_id FROM messages")]
        finally:
            conn.close()
        assert channels == [CHANNEL]
    finally:
        importlib.reload(runner)
