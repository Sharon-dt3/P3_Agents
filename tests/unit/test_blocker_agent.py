"""The observe-only blocker agent: what it asks, what it keeps after the checks in code, when it looks again, and that it cannot post."""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from p1.blocker_agent import agent
from p1.blocker_agent.judgement import ESCALATE_AFTER_HOURS, NUDGE_AFTER_HOURS
from p1.blocker_agent.store import JudgementStore
from p1.llm.gateway import LLMResponse
from p1.storage.db import get_connection, init_db

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
CHANNEL = "c1"
ON = {"P1_BLOCKER_AGENT": "1"}
BLOCKER_TEXT = "The staging migration is still failing and I cannot deploy."
FIX_TEXT = "I re-ran the staging migration and it is fixed now."


class Gateway:
    """Stands in for the model: canned answers in order, and every prompt it was asked."""

    def __init__(self, *answers: dict | Exception) -> None:
        self._answers = list(answers)
        self.prompts: list[str] = []

    def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return LLMResponse(text=json.dumps(answer), provider="x", model="fake", prompt_tokens=100, completion_tokens=20, latency_ms=0.0, cache_hit=False)


def said(db: Path, message_id: str, author: str, hours_ago: float, text: str, label: str | None = None) -> None:
    posted = (NOW - timedelta(hours=hours_ago)).isoformat()
    conn = get_connection(db)
    try:
        conn.execute("INSERT OR IGNORE INTO members (id, display_name) VALUES (?, ?)", (author, "Display Name Of " + author))
        conn.execute(
            "INSERT INTO messages (id, channel_id, author_id, posted_at, body_raw, body_normalized) VALUES (?, ?, ?, ?, ?, ?)",
            (message_id, CHANNEL, author, posted, text, text),
        )
        if label:
            conn.execute("INSERT INTO classifications (message_id, label, method) VALUES (?, ?, 'rule')", (message_id, label))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def db(tmp_path) -> Path:
    path = tmp_path / "p1.db"
    init_db(path)
    conn = get_connection(path)
    try:
        conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES (?, 'C', 1)", (CHANNEL,))
        for member in ("amy", "ben", "lead"):
            conn.execute("INSERT OR IGNORE INTO members (id, display_name) VALUES (?, ?)", (member, "Display Name Of " + member))
        conn.execute(
            "INSERT INTO channel_config (channel_id, roster, update_window_start, update_window_end, timezone, working_days, "
            "daily_digest_time, weekly_digest_day, weekly_digest_time, channel_owner_id) VALUES (?, ?, '09:00', '17:00', 'UTC', ?, '17:30', 'Fri', '17:30', 'lead')",
            (CHANNEL, json.dumps(["amy", "ben"]), json.dumps(["Mon", "Tue", "Wed", "Thu", "Fri"])),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def answer(**overrides) -> dict:
    base = {
        "status": "open", "answered_by": None, "action": "nudge", "who": "ben", "urgency": "normal",
        "wording": "Hi {person}, could you look at the staging migration?",
        "evidence": [{"message_id": "b1", "quote": "migration is still failing"}], "confidence": 0.8, "why": "Nobody answered.",
    }
    return {**base, **overrides}


def run(db, gateway, **kw):
    return agent.run_blocker_agent(CHANNEL, gateway=gateway, db_path=db, now=kw.pop("now", NOW), env=kw.pop("env", ON), **kw)


def rows(db) -> list[sqlite3.Row]:
    conn = get_connection(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM blocker_judgements ORDER BY id").fetchall()
    finally:
        conn.close()


def test_an_open_blocker_with_checked_evidence_is_kept_as_a_nudge(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    done = run(db, Gateway(answer()))

    assert [(j.action, j.who, j.status) for j in done] == [("nudge", "ben", "open")]
    row = rows(db)[0]
    assert (row["action"], row["who_member_id"], row["urgency"], row["note"]) == ("nudge", "ben", "normal", "")
    assert json.loads(row["evidence"]) == [{"message_id": "b1", "quote": "migration is still failing"}]
    assert (row["prompt_tokens"], row["completion_tokens"], row["prompt_version"]) == (100, 20, "v2")


def test_the_model_is_shown_ids_and_the_words_but_no_names(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    said(db, "r1", "ben", 4, "Looking at it after lunch.")
    gateway = Gateway(answer())

    run(db, gateway)

    prompt = gateway.prompts[0]
    assert "b1" in prompt and "r1" in prompt and "amy" in prompt and BLOCKER_TEXT in prompt
    assert "Display Name Of" not in prompt


def test_a_nudge_citing_a_message_it_was_not_shown_becomes_a_wait(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    run(db, Gateway(answer(evidence=[{"message_id": "invented", "quote": "migration is still failing"}])))

    row = rows(db)[0]
    assert (row["action"], row["who_member_id"]) == ("wait", None) and "no evidence" in row["note"]
    assert json.loads(row["evidence"]) == []


def test_a_quote_that_is_not_in_the_message_is_not_evidence(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    run(db, Gateway(answer(evidence=[{"message_id": "b1", "quote": "everything is on fire and nobody cares"}])))

    assert rows(db)[0]["action"] == "wait"


def test_a_nudge_with_no_evidence_at_all_is_never_kept(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    run(db, Gateway(answer(evidence=[])))

    assert rows(db)[0]["action"] == "wait"


def test_a_person_who_is_not_in_the_channel_is_not_nudged(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    run(db, Gateway(answer(who="someone-else")))

    row = rows(db)[0]
    assert (row["action"], row["who_member_id"]) == ("wait", None) and "not one of the people" in row["note"]


def test_a_model_that_is_not_sure_only_waits(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    run(db, Gateway(answer(confidence=0.3)))

    assert rows(db)[0]["action"] == "wait"


def test_nobody_is_nudged_or_escalated_about_a_blocker_raised_minutes_ago(db):
    said(db, "b1", "amy", NUDGE_AFTER_HOURS / 2, BLOCKER_TEXT, "blocker")
    said(db, "b2", "amy", ESCALATE_AFTER_HOURS / 2, BLOCKER_TEXT.replace("staging", "billing"), "blocker")

    # the older blocker (b2) is looked at first
    run(db, Gateway(answer(action="escalate", who="lead", evidence=[{"message_id": "b2", "quote": "migration is still failing"}]), answer()))

    by_id = {r["message_id"]: r for r in rows(db)}
    assert by_id["b1"]["action"] == "wait" and "too recently" in by_id["b1"]["note"]
    assert by_id["b2"]["action"] == "wait" and "too recently" in by_id["b2"]["note"]


def test_an_old_blocker_can_be_escalated_to_the_channel_owner(db):
    said(db, "b1", "amy", 30, BLOCKER_TEXT, "blocker")

    run(db, Gateway(answer(action="escalate", who="lead", urgency="high")))

    row = rows(db)[0]
    assert (row["action"], row["who_member_id"], row["urgency"]) == ("escalate", "lead", "high")


def test_a_blocker_a_later_message_clearly_answers_is_marked_answered_with_no_action(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    said(db, "r1", "ben", 4, FIX_TEXT)
    reply = answer(status="answered", answered_by="r1", action="none", who=None, wording="", evidence=[{"message_id": "r1", "quote": "it is fixed now"}])

    run(db, Gateway(reply))

    row = rows(db)[0]
    assert (row["status"], row["answered_by"], row["action"], row["who_member_id"]) == ("answered", "r1", "none", None)


def test_an_answer_without_a_quote_that_checks_out_is_unclear_not_answered(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    said(db, "r1", "ben", 4, FIX_TEXT)

    run(db, Gateway(answer(status="answered", answered_by="r1", action="none", evidence=[{"message_id": "r1", "quote": "a different sentence entirely"}])))

    row = rows(db)[0]
    assert (row["status"], row["answered_by"], row["action"]) == ("unclear", None, "none")


def test_a_message_that_is_not_a_blocker_gets_no_action(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    run(db, Gateway(answer(status="not_a_blocker", action="nudge")))

    assert rows(db)[0]["action"] == "none"


def test_it_does_nothing_unless_it_is_switched_on(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    gateway = Gateway(answer())

    assert run(db, gateway, env={}) == [] and gateway.prompts == [] and rows(db) == []


def test_a_blocker_already_looked_at_is_left_until_something_new_is_said_or_three_hours_pass(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    gateway = Gateway(answer(), answer(), answer())
    run(db, gateway)

    run(db, gateway, now=NOW + timedelta(hours=1))
    assert len(gateway.prompts) == 1

    said(db, "r1", "ben", -1.5, "Looking at it.")
    run(db, gateway, now=NOW + timedelta(hours=2))
    assert len(gateway.prompts) == 2

    run(db, gateway, now=NOW + timedelta(hours=2 + agent.RELOOK_HOURS + 0.1))
    assert len(gateway.prompts) == 3


def test_an_answered_blocker_is_not_looked_at_again_for_the_time_passing(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    said(db, "r1", "ben", 4, FIX_TEXT)
    reply = answer(status="answered", answered_by="r1", action="none", evidence=[{"message_id": "r1", "quote": "it is fixed now"}])
    gateway = Gateway(reply, reply)
    run(db, gateway)

    run(db, gateway, now=NOW + timedelta(hours=12))

    assert len(gateway.prompts) == 1


def test_it_makes_at_most_a_few_calls_in_one_pass(db):
    for n in range(agent.PER_RUN + 3):
        said(db, f"b{n}", "amy", 5 + n / 10, BLOCKER_TEXT + str(n), "blocker")
    gateway = Gateway(*[answer() for _ in range(agent.PER_RUN + 3)])

    run(db, gateway)

    assert len(gateway.prompts) == agent.PER_RUN


def test_the_days_cap_stops_it_whatever_is_waiting(db):
    for n in range(4):
        said(db, f"b{n}", "amy", 5 + n / 10, BLOCKER_TEXT + str(n), "blocker")
    gateway = Gateway(*[answer() for _ in range(4)])

    run(db, gateway, env={**ON, "P1_BLOCKER_AGENT_CALLS_A_DAY": "2"})
    run(db, gateway, env={**ON, "P1_BLOCKER_AGENT_CALLS_A_DAY": "2"}, now=NOW + timedelta(minutes=30))

    assert len(gateway.prompts) == 2


def test_blockers_older_than_the_lookback_are_not_looked_at(db):
    said(db, "old", "amy", 24 * (4), BLOCKER_TEXT, "blocker")
    gateway = Gateway(answer())

    run(db, gateway)

    assert gateway.prompts == []


def test_a_message_that_is_not_labelled_a_blocker_is_not_judged(db):
    said(db, "u1", "amy", 5, "Finished the auth flow.", "update")
    gateway = Gateway(answer())

    run(db, gateway)

    assert gateway.prompts == []


def test_a_model_that_fails_costs_nothing_but_a_log_line_and_it_gives_up_after_a_few(db):
    for n in range(4):
        said(db, f"b{n}", "amy", 5 + n / 10, BLOCKER_TEXT + str(n), "blocker")
    gateway = Gateway(*[RuntimeError("rate limited") for _ in range(4)])

    done = run(db, gateway)

    assert done == [] and rows(db) == [] and len(gateway.prompts) == agent.GIVE_UP_AFTER_FAILURES


def test_an_answer_that_is_not_valid_is_retried_by_the_structured_layer_and_then_given_up_on(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")

    done = run(db, Gateway({"nonsense": True}, {"nonsense": True}, {"nonsense": True}))

    assert done == [] and rows(db) == []


def test_only_the_sender_can_reach_a_person_and_it_is_handed_the_publisher_not_importing_one():
    package = Path(agent.__file__).parent
    for source in package.glob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert not any("publish" in name or "teams" in name for name in names), (source.name, names)
            if source.name != "sender.py":
                assert not any("write_guard" in name or "approval" in name for name in names), (source.name, names)


def test_the_store_counts_looks_since_a_moment(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    run(db, Gateway(answer()))

    assert JudgementStore(db).looks_since(NOW - timedelta(minutes=1)) == 1
    assert JudgementStore(db).looks_since(NOW + timedelta(minutes=1)) == 0


def test_a_draft_that_is_too_long_is_cut_back_to_a_whole_sentence(db):
    said(db, "b1", "amy", 5, BLOCKER_TEXT, "blocker")
    long = "Hi {person}, could you look at this? " * 30

    run(db, Gateway(answer(wording=long)))

    kept = rows(db)[0]["wording"]
    assert len(kept) <= 600 and kept.endswith("?")
