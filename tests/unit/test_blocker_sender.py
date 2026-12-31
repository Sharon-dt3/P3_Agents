"""The blocker agent sending its own nudges and escalations, with no one approving them, inside its own limits."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from spine.approval.kill_switch import KILL_SWITCH_VARIABLE

from p1.approval.proposals import ProposalStore
from p1.blocker_agent import agent
from p1.blocker_agent.job import run_blocker_agent_tick
from p1.blocker_agent.sender import APPROVER, send_if_allowed
from p1.blocker_agent.store import JudgementStore
from p1.config.schema import ChannelConfig
from p1.storage.db import get_connection
from p1.storage.members_repo import known_name
from tests.unit.test_blocker_agent import BLOCKER_TEXT, CHANNEL, NOW, Gateway, answer, db, rows, said  # noqa: F401

SENDING = {"P1_BLOCKER_AGENT": "1", "P1_BLOCKER_AGENT_SENDS": "1"}


class Publisher:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def post_direct_message(self, member_id: str, content: str) -> dict:
        self.sent.append((member_id, content))
        return {"ok": True}


def config(db=None, **changes):
    """The channel as DEB's settings would give it: nudges on, a working week in UTC, and an owner."""
    fields = {
        "channel_id": CHANNEL, "display_name": "C", "roster": ["amy", "ben"], "update_window_start": "09:00",
        "update_window_end": "17:00", "timezone": "UTC", "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "daily_digest_time": "17:30", "weekly_digest_day": "Fri", "weekly_digest_time": "18:00", "channel_owner_id": "lead",
        "nudge_enabled": True,
    }
    return ChannelConfig.model_validate({**fields, **changes})


def judge(db, gateway, env=SENDING, now=NOW):
    return agent.run_blocker_agent(CHANNEL, gateway=gateway, db_path=db, now=now, env=env)


def act(db, judgement, publisher, now=NOW, env=SENDING, **changes):
    return send_if_allowed(judgement, publisher=publisher, config=config(db, **changes), db_path=db, now=now, env=env)


def one_blocker(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")


def test_a_nudge_is_sent_to_the_person_by_the_agent_with_no_one_approving_it(db):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    publisher = Publisher()

    outcome = act(db, judgement, publisher)

    assert outcome.sent
    ((to, content),) = publisher.sent
    assert to == "ben"
    assert "Display Name Of ben" in content and "{person}" not in content
    assert "message(s) b1" in content
    row = rows(db)[0]
    assert (row["sent_to"], bool(row["sent_at"])) == ("ben", True)
    proposal = ProposalStore(db).get(row["proposal_id"])
    assert (proposal.status, proposal.type) == ("applied", "blocker_nudge")
    assert APPROVER in json.dumps(_audit(db))


def _audit(db):
    conn = get_connection(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM proposals")]
    finally:
        conn.close()


def test_nothing_is_sent_while_the_sending_switch_is_off(db):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()), env={"P1_BLOCKER_AGENT": "1"})
    publisher = Publisher()

    outcome = act(db, judgement, publisher, env={"P1_BLOCKER_AGENT": "1"})

    assert (outcome.sent, publisher.sent) == (False, [])
    assert _audit(db) == []


def test_the_switch_does_nothing_unless_the_agent_itself_is_on(db):
    assert not agent.sends_enabled({"P1_BLOCKER_AGENT_SENDS": "1"})
    assert agent.sends_enabled(SENDING)


def test_an_escalation_goes_to_the_channel_owner_whoever_the_model_named(db):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer(action="escalate", who="ben", urgency="high")), now=NOW + timedelta(hours=4))
    publisher = Publisher()

    outcome = act(db, judgement, publisher, now=NOW + timedelta(hours=4))

    assert outcome.sent
    assert publisher.sent[0][0] == "lead"
    assert ProposalStore(db).get(rows(db)[0]["proposal_id"]).type == "blocker_escalation"


def test_it_is_sent_once_for_each_blocker_and_kind(db):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    publisher = Publisher()
    act(db, judgement, publisher)

    again = act(db, judgement, publisher, now=NOW + timedelta(hours=1))

    assert not again.sent
    assert len(publisher.sent) == 1


def test_a_nudge_never_goes_to_the_person_who_raised_the_blocker(db):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer(who="amy")))
    publisher = Publisher()

    outcome = act(db, judgement, publisher)

    assert (outcome.sent, publisher.sent) == (False, [])
    assert "raised the blocker" in outcome.reason


@pytest.mark.parametrize(
    ("when", "changes", "reason"),
    [
        (datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc), {}, "working hours"),
        (datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc), {}, "working hours"),
        (NOW, {"nudge_enabled": False}, "switched off"),
        (NOW, {"non_working_dates": [datetime(2026, 12, 21).date()]}, "working hours"),
    ],
)
def test_it_does_not_send_at_night_on_a_day_off_or_when_the_channel_has_nudges_off(db, when, changes, reason):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    publisher = Publisher()

    outcome = act(db, judgement, publisher, now=when, **changes)

    assert (outcome.sent, publisher.sent) == (False, [])
    assert reason in outcome.reason


def test_a_day_has_a_limit_and_a_person_gets_one_message_a_day(db):
    for n in range(3):
        said(db, f"b{n}", "amy", 5 + n, BLOCKER_TEXT + f" {n}", "blocker")
    answers = [answer(evidence=[{"message_id": f"b{n}", "quote": "migration is still failing"}]) for n in range(3)]
    judgements = judge(db, Gateway(*[a for a in answers]))
    publisher = Publisher()
    env = {**SENDING, "P1_BLOCKER_AGENT_SENDS_A_DAY": "5"}

    outcomes = [act(db, j, publisher, env=env) for j in judgements]

    assert [o.sent for o in outcomes] == [True, False, False]
    assert "already messaged today" in outcomes[1].reason

    capped = {**SENDING, "P1_BLOCKER_AGENT_SENDS_A_DAY": "0"}
    assert "limit" in act(db, judgements[1], publisher, env=capped).reason


def test_the_kill_switch_holds_it_and_the_next_look_sends_once_released(db, tmp_path, monkeypatch):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    publisher = Publisher()
    flag = tmp_path / "kill"
    flag.write_text("x")
    monkeypatch.setenv(KILL_SWITCH_VARIABLE, str(flag))

    held = act(db, judgement, publisher)

    assert (held.sent, publisher.sent) == (False, [])
    assert "kill switch" in held.reason
    assert ProposalStore(db).get(_audit(db)[0]["id"]).status == "approved"

    flag.unlink()
    released = act(db, judgement, publisher, now=NOW + timedelta(hours=3))

    assert released.sent
    assert len(publisher.sent) == 1
    assert len(_audit(db)) == 1


def test_a_failed_send_never_raises_and_is_tried_again_by_the_next_look(db):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))

    class Broken:
        def post_direct_message(self, member_id, content):
            raise OSError("down")

    outcome = act(db, judgement, Broken())

    assert not outcome.sent
    assert JudgementStore(db).sent_on(CHANNEL, NOW - timedelta(days=1)) == 0
    assert act(db, judgement, Publisher(), now=NOW + timedelta(hours=3)).sent


def test_a_wait_or_an_answered_blocker_is_never_sent(db):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer(action="wait", who=None, wording="")))
    publisher = Publisher()

    assert not act(db, judgement, publisher).sent
    assert publisher.sent == []


def test_the_tick_sends_and_logs_counts_only(db, monkeypatch):
    real_now = datetime.now(timezone.utc)
    conn = get_connection(db)
    try:
        conn.execute(
            "INSERT INTO messages (id, channel_id, author_id, posted_at, body_raw, body_normalized) VALUES ('b1', ?, 'amy', ?, ?, ?)",
            (CHANNEL, (real_now - timedelta(hours=5)).isoformat(), BLOCKER_TEXT, BLOCKER_TEXT),
        )
        conn.execute("INSERT INTO classifications (message_id, label, method) VALUES ('b1', 'blocker', 'rule')")
        conn.commit()
    finally:
        conn.close()
    for name, value in SENDING.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("p1.blocker_agent.sender.in_daytime", lambda *_: True)  # the test must not depend on the hour it runs
    lines: list[str] = []
    publisher = Publisher()

    run_blocker_agent_tick(channel_id=CHANNEL, gateway=Gateway(answer()), db_path=db, log=lines.append, publisher=publisher, live_config=config)

    assert [to for to, _ in publisher.sent] == ["ben"]
    assert lines == ["[blocker-agent] looked at 1 blocker(s), sent 1: 1 nudge"]


def test_the_tick_only_observes_without_the_sending_switch(db, monkeypatch):
    monkeypatch.setenv("P1_BLOCKER_AGENT", "1")
    monkeypatch.delenv("P1_BLOCKER_AGENT_SENDS", raising=False)
    real_now = datetime.now(timezone.utc)
    conn = get_connection(db)
    try:
        conn.execute(
            "INSERT INTO messages (id, channel_id, author_id, posted_at, body_raw, body_normalized) VALUES ('b1', ?, 'amy', ?, ?, ?)",
            (CHANNEL, (real_now - timedelta(hours=5)).isoformat(), BLOCKER_TEXT, BLOCKER_TEXT),
        )
        conn.execute("INSERT INTO classifications (message_id, label, method) VALUES ('b1', 'blocker', 'rule')")
        conn.commit()
    finally:
        conn.close()
    lines: list[str] = []
    publisher = Publisher()

    run_blocker_agent_tick(channel_id=CHANNEL, gateway=Gateway(answer()), db_path=db, log=lines.append, publisher=publisher, live_config=config)

    assert publisher.sent == []
    assert lines == ["[blocker-agent] looked at 1 blocker(s), observing only: 1 nudge"]


def test_the_model_is_told_when_what_it_writes_will_be_sent_and_when_it_will_not(db):
    one_blocker(db)
    sending, observing = Gateway(answer()), Gateway(answer())

    judge(db, sending)
    judge(db, observing, env={"P1_BLOCKER_AGENT": "1"}, now=NOW + timedelta(hours=4))

    assert "no one reads it first" in sending.prompts[0]
    assert "nothing you write is sent" not in sending.prompts[0]
    assert "nothing you write is sent" in observing.prompts[0]


# --- DEB's traffic control ---------------------------------------------------------------------


def coordinator_script(folder, body: str):
    script = folder / "coordinate"
    script.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def with_coordinator(script) -> dict[str, str]:
    return {**SENDING, "DEB_COORDINATOR_COMMAND": str(script), "DEB_AGENT_NAME": "p1-agent-test"}


def test_deb_is_asked_first_and_told_who_what_and_for_which_agent(db, tmp_path):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    seen = tmp_path / "seen.txt"
    script = coordinator_script(tmp_path, f'echo "$@" > {seen}\necho \'{{"allowed": true, "reason": "Allowed.", "decision": 7}}\'')
    publisher = Publisher()

    outcome = act(db, judgement, publisher, env=with_coordinator(script))

    assert outcome.sent
    asked = seen.read_text().split()
    assert asked[:7] == ["ask", "--agent", "p1-agent-test", "--action", "p1.blocker-agent-nudge", "--person", "Display"]
    assert "Display Name Of ben" in seen.read_text()


def test_when_deb_says_no_nothing_is_sent_and_no_proposal_is_left(db, tmp_path):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    script = coordinator_script(tmp_path, 'echo \'{"allowed": false, "reason": "This person has had 2 message(s) today.", "decision": 8}\'')
    publisher = Publisher()

    outcome = act(db, judgement, publisher, env=with_coordinator(script))

    assert (outcome.sent, publisher.sent) == (False, [])
    assert "fleet coordinator" in outcome.reason and "2 message(s) today" in outcome.reason
    assert _audit(db) == []


@pytest.mark.parametrize(
    "body",
    ["exit 1", "echo nonsense", 'echo \'{"allowed": "yes"}\'', "echo", 'echo \'{"allowed": true}\'; exit 3'],
)
def test_a_coordinator_that_cannot_be_understood_means_no_message_this_time(db, tmp_path, body):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    publisher = Publisher()

    outcome = act(db, judgement, publisher, env=with_coordinator(coordinator_script(tmp_path, body)))

    assert (outcome.sent, publisher.sent) == (False, [])
    assert "could not be asked" in outcome.reason


def test_a_coordinator_that_is_named_but_missing_means_no_message(db, tmp_path):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    publisher = Publisher()

    outcome = act(db, judgement, publisher, env=with_coordinator(tmp_path / "not-there"))

    assert (outcome.sent, publisher.sent) == (False, [])
    assert "could not be asked" in outcome.reason


def test_the_next_look_asks_again_and_sends_once_deb_allows(db, tmp_path):
    one_blocker(db)
    (judgement,) = judge(db, Gateway(answer()))
    publisher = Publisher()
    no = coordinator_script(tmp_path, 'echo \'{"allowed": false, "reason": "wait", "decision": 1}\'')
    act(db, judgement, publisher, env=with_coordinator(no))
    yes = coordinator_script(tmp_path, 'echo \'{"allowed": true, "reason": "Allowed.", "decision": 2}\'')

    outcome = act(db, judgement, publisher, now=NOW + timedelta(hours=3), env=with_coordinator(yes))

    assert outcome.sent
    assert len(publisher.sent) == 1


# --- people are written by name, never by id or address ----------------------------------------------------------------------------

AUTHOR = "a1b2c3d4-1111-2222-3333-444455556666"


def sent_text(db, wording, *, named=(), **changes) -> str:
    """What the recipient gets for a draft worded this way, about a blocker raised by AUTHOR."""
    said(db, "b1", AUTHOR, 5, BLOCKER_TEXT, "blocker")
    conn = get_connection(db)
    try:
        for member_id, name in named:
            conn.execute("INSERT OR REPLACE INTO members (id, display_name) VALUES (?, ?)", (member_id, name))
        conn.commit()
    finally:
        conn.close()
    (judgement,) = judge(db, Gateway(answer(wording=wording)))
    publisher = Publisher()
    assert act(db, judgement, publisher, **changes).sent
    return publisher.sent[0][1]


@pytest.mark.parametrize("written", [AUTHOR, "a1b2c3d4", "A1B2C3D4"])
def test_an_id_the_model_wrote_is_sent_as_the_name(db, written):
    text = sent_text(db, f"Hi {{person}}, {written} is still blocked.", named=[(AUTHOR, "Jane Doe")])

    assert "Jane Doe is still blocked." in text and "a1b2c3d4" not in text.lower()


def test_an_id_with_no_name_on_file_is_not_printed(db):
    text = sent_text(db, "Hi {person}, a1b2c3d4 is still blocked.", named=[(AUTHOR, AUTHOR)])

    assert "a team member is still blocked." in text and "a1b2c3d4" not in text


@pytest.mark.parametrize(
    ("address", "greeting"),
    [("JaneD@example.invalid", "Hi Jane Doe,"), ("jane.doe@example.invalid", "Hi Jane Doe,"), ("boss@example.invalid", "Hi there,")],
)
def test_an_owner_recorded_by_address_is_greeted_by_name_or_not_at_all(db, address, greeting):
    said(db, "b1", "amy", 9, BLOCKER_TEXT, "blocker")
    conn = get_connection(db)
    try:
        conn.execute("INSERT OR REPLACE INTO members (id, display_name) VALUES ('j', 'Jane Doe')")
        conn.commit()
    finally:
        conn.close()
    (judgement,) = judge(db, Gateway(answer(action="escalate")))
    publisher = Publisher()

    assert act(db, judgement, publisher, channel_owner_id=address).sent
    assert publisher.sent[0][1].startswith(greeting) and "@" not in publisher.sent[0][1]


def test_an_address_two_people_could_own_names_neither(db):
    conn = get_connection(db)
    try:
        conn.execute("INSERT OR REPLACE INTO members (id, display_name) VALUES ('j1', 'Jane Doe')")
        conn.execute("INSERT OR REPLACE INTO members (id, display_name) VALUES ('j2', 'Jane Dale')")
        conn.commit()
    finally:
        conn.close()

    assert known_name("janed@example.invalid", db_path=db) is None
