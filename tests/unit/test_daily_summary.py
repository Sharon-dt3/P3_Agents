"""
CHN-13's own acceptance test: a seeded day produces a summary in which
every factual line resolves to a real message, and a channel with no
traffic produces an honest empty summary.

Follows the same seeding style test_participation_ledger.py already
uses (a make_config()/_message() pair, classifications recorded
directly via ClassificationStore rather than run through the real
CHN-08/CHN-09 pipeline) since this module's own job starts downstream
of that pipeline: it reads whatever classifications.label already says.
"""

from __future__ import annotations

import json
from datetime import date, time

import pytest

from p1.adapters.teams_reader import TeamsMessage
from p1.config.schema import ChannelConfig
from p1.llm.gateway import LLMResponse
from p1.participation.ledger import EXCLUDED, NO_MESSAGE, POSTED_NO_UPDATE
from p1.prompts import PromptRegistry
from p1.reporting.daily_summary import (
    DAILY_SUMMARY_CAPABILITY,
    generate_and_persist_daily_summary,
    generate_daily_summary,
)
from p1.storage.classification_points_repo import ClassificationPointsStore
from p1.storage.classifications_repo import ClassificationStore
from p1.storage.db import get_connection, init_db
from p1.storage.digests_repo import DigestStore
from p1.storage.messages_repo import MessageStore

TZ = "Asia/Colombo"
DAY = date(2025, 6, 2)  # a Monday
CHANNEL_ID = "c1"


def make_config(**overrides) -> ChannelConfig:
    defaults = {
        "channel_id": CHANNEL_ID,
        "display_name": "Channel One",
        "allowlisted": True,
        "roster": ["alice", "bob", "carol", "dave"],
        "update_window_start": time(9, 0),
        "update_window_end": time(11, 0),
        "timezone": TZ,
        "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "length_floor": 10,
        "count_thread_replies": True,
        "ignore_bots": True,
        "daily_digest_time": time(11, 30),
        "weekly_digest_day": "Fri",
        "weekly_digest_time": time(16, 0),
        "channel_owner_id": "alice",
        "exceptions": [{"member_id": "dave", "reason": "On leave"}],
    }
    defaults.update(overrides)
    return ChannelConfig(**defaults)


def _message(**overrides) -> TeamsMessage:
    defaults = {
        "id": "m1",
        "channel_id": CHANNEL_ID,
        "author_id": "alice",
        "posted_at": "2025-06-02T09:30:00+05:30",
        "body": "Finished the thing, running the tests now.",
        "permalink": "https://teams.microsoft.com/l/message/c1/m1",
    }
    defaults.update(overrides)
    return TeamsMessage(**defaults)


def _seed_fact(db_path, *, message_id, author_id, label, body, permalink="https://example/msg", **msg_overrides):
    message = _message(id=message_id, author_id=author_id, body=body, permalink=permalink, **msg_overrides)
    MessageStore(db_path).upsert_messages([message])
    ClassificationStore(db_path).record(message_id=message_id, label=label, method="model", confidence=0.9)
    return message


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    init_db(path)
    conn = get_connection(path)
    conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES ('c1', 'Channel One', 1)")
    for member_id in ("alice", "bob", "carol", "dave"):
        conn.execute("INSERT INTO members (id, display_name) VALUES (?, ?)", (member_id, member_id))
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def old_answer_rule(monkeypatch):
    """Which replies are candidates (same thread, later, someone else) is the rule these tests check. With the
    answer check switched off, every candidate counts as an answer, as before the check existed."""
    monkeypatch.setenv("P1_ANSWER_CHECK", "0")


class FakeGateway:
    """Stand-in for LLMGateway: returns canned tool-call JSON in order,
    and records every prompt it was actually called with."""

    def __init__(self, texts):
        self._texts = list(texts)
        self.calls = 0
        self.prompts = []

    def generate(self, prompt, **kwargs):
        self.calls += 1
        self.prompts.append(prompt)
        text = self._texts.pop(0)
        return LLMResponse(
            text=text, provider="anthropic", model="fake-model",
            prompt_tokens=1, completion_tokens=1, latency_ms=0.0, cache_hit=False,
        )


def _draft(*lines) -> str:
    return json.dumps({"lines": [dict(l) for l in lines]})


def _line(message_id, text, quote=None) -> dict:
    return {"message_id": message_id, "text": text, "quote": quote}


# --- a fully seeded day --------------------------------------------------

def test_what_moved_blockers_decisions_and_questions_are_grounded_with_permalinks(db_path):
    _seed_fact(
        db_path, message_id="m-update", author_id="alice", label="update",
        body="Deployed the export job to staging.", permalink="https://t/m-update",
    )
    _seed_fact(
        db_path, message_id="m-blocker", author_id="bob", label="blocker",
        body="Blocked on the staging credentials rotating.", permalink="https://t/m-blocker",
    )
    _seed_fact(
        db_path, message_id="m-decision", author_id="carol", label="decision",
        body="Decided to ship behind a feature flag.", permalink="https://t/m-decision",
    )
    _seed_fact(
        db_path, message_id="m-question", author_id="alice", label="question",
        body="Should we roll this out to all channels at once?", permalink="https://t/m-question",
    )

    gateway = FakeGateway([
        _draft(_line("m-update", "Alice deployed the export job to staging.")),
        _draft(_line("m-blocker", "Bob is blocked on the staging credentials rotating.")),
        _draft(_line("m-decision", "Carol decided to ship behind a feature flag.")),
        _draft(_line("m-question", "Alice is asking whether to roll this out to all channels at once.")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert [line.message_id for line in result.section_lines["what_moved"]] == ["m-update"]
    assert [line.message_id for line in result.section_lines["blockers"]] == ["m-blocker"]
    assert [line.message_id for line in result.section_lines["decisions"]] == ["m-decision"]
    assert [line.message_id for line in result.section_lines["questions"]] == ["m-question"]
    assert gateway.calls == 4

    for permalink in ("https://t/m-update", "https://t/m-blocker", "https://t/m-decision", "https://t/m-question"):
        assert permalink in result.content


def test_a_messages_own_points_route_to_their_own_sections_not_its_one_dominant_label(db_path):
    # The message's own dominant label is "update" -- without the points
    # breakdown, its embedded blocker and question would be invisible to
    # the "blockers"/"questions" sections entirely, buried as extra
    # "what moved" lines at best (today's earlier fix) or lost at worst.
    # With points stored, each one is routed to its own correct section.
    body = (
        "Shipped the export job. Blocked on the staging credentials rotating. "
        "Should we roll this out to all channels at once?"
    )
    _seed_fact(db_path, message_id="m-mixed", author_id="alice", label="update", body=body)
    ClassificationPointsStore(db_path).replace_for_message(
        message_id="m-mixed",
        points=[
            ("update", "Shipped the export job.", 0.9),
            ("blocker", "Blocked on the staging credentials rotating.", 0.9),
            ("question", "Should we roll this out to all channels at once?", 0.9),
        ],
    )

    gateway = FakeGateway([
        _draft(_line("m-mixed", "Alice shipped the export job.", quote="Shipped the export job")),
        _draft(_line("m-mixed", "Alice is blocked on the staging credentials rotating.",
                      quote="Blocked on the staging credentials rotating")),
        _draft(_line("m-mixed", "Alice is asking whether to roll this out to all channels at once.",
                      quote="Should we roll this out to all channels at once")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert [l.message_id for l in result.section_lines["what_moved"]] == ["m-mixed"]
    assert [l.message_id for l in result.section_lines["blockers"]] == ["m-mixed"]
    assert [l.message_id for l in result.section_lines["questions"]] == ["m-mixed"]
    assert "shipped the export job" in result.section_lines["what_moved"][0].text.lower()
    assert "blocked" in result.section_lines["blockers"][0].text.lower()
    assert "roll this out" in result.section_lines["questions"][0].text.lower()


def test_two_of_a_messages_own_points_sharing_a_label_are_merged_not_duplicated(db_path):
    # Two distinct update-points from the SAME message must land as one
    # merged fact, not two facts sharing one message_id in one section
    # -- see gather_daily_facts' own docstring for why a collision there
    # would silently corrupt grounding for the earlier one.
    body = "Fixed the login bug. Also cleaned up the CI config."
    _seed_fact(db_path, message_id="m-same-label", author_id="alice", label="update", body=body)
    ClassificationPointsStore(db_path).replace_for_message(
        message_id="m-same-label",
        points=[
            ("update", "Fixed the login bug.", 0.9),
            ("update", "Also cleaned up the CI config.", 0.9),
        ],
    )

    gateway = FakeGateway([
        _draft(
            _line("m-same-label", "Alice fixed the login bug.", quote="Fixed the login bug"),
            _line("m-same-label", "Alice also cleaned up the CI config.", quote="cleaned up the CI config"),
        )
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)
    lines = result.section_lines["what_moved"]
    assert len(lines) == 2
    assert all(l.message_id == "m-same-label" for l in lines)


@pytest.mark.usefixtures("old_answer_rule")
def test_a_question_among_a_messages_own_points_is_still_tracked_for_answers(db_path):
    # A question that only exists as one of a message's OWN points (its
    # dominant label is "update") must still be checked for an answer
    # the same way a whole-message question already is -- not silently
    # exempted just because it arrived via the points path.
    body = "Shipped the export job. Should we roll this out today?"
    _seed_fact(db_path, message_id="m-point-question", author_id="alice", label="update", body=body)
    ClassificationPointsStore(db_path).replace_for_message(
        message_id="m-point-question",
        points=[
            ("update", "Shipped the export job.", 0.9),
            ("question", "Should we roll this out today?", 0.9),
        ],
    )
    reply = _message(
        id="m-point-question-reply", author_id="bob", body="Yes, go ahead.",
        thread_root_id="m-point-question", posted_at="2025-06-02T09:45:00+05:30",
    )
    MessageStore(db_path).upsert_messages([reply])

    gateway = FakeGateway([
        _draft(_line("m-point-question", "Alice shipped the export job.", quote="Shipped the export job")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)
    assert result.section_lines["questions"] == []
    assert [l.message_id for l in result.section_lines["what_moved"]] == ["m-point-question"]


def test_a_bulky_multi_point_update_can_produce_several_lines_from_one_message(db_path):
    # One real Teams message bundling several distinct accomplishments
    # together (the exact shape that prompted v2 of this capability's
    # prompt, see prompts/README.md) -- the model is free to return more
    # than one line for it, all citing the SAME message_id, and none of
    # that should be dropped or treated as a duplicate/conflict by the
    # grounding kernel or the orchestration code around it.
    body = (
        "Fixed the login hang. Documented all three repos. "
        "Found Smart Import only exists on an unmerged branch."
    )
    _seed_fact(db_path, message_id="m-bulky", author_id="alice", label="update", body=body)

    gateway = FakeGateway([
        _draft(
            _line("m-bulky", "Alice fixed the login hang.", quote="Fixed the login hang"),
            _line("m-bulky", "Alice documented all three repos.", quote="Documented all three repos"),
            _line("m-bulky", "Alice found Smart Import only exists on an unmerged branch.",
                  quote="Smart Import only exists on an unmerged branch"),
        )
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    lines = result.section_lines["what_moved"]
    assert len(lines) == 3
    assert all(line.message_id == "m-bulky" for line in lines)
    assert [line.text for line in lines] == [
        "Alice fixed the login hang.",
        "Alice documented all three repos.",
        "Alice found Smart Import only exists on an unmerged branch.",
    ]


def test_a_message_body_is_interpolated_verbatim_into_the_rendered_prompt(db_path):
    _seed_fact(
        db_path, message_id="m-update", author_id="alice", label="update",
        body="Deployed the export job to staging.",
    )
    gateway = FakeGateway([_draft(_line("m-update", "Alice deployed the export job."))])

    generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "Deployed the export job to staging." in gateway.prompts[0]
    assert "what moved" in gateway.prompts[0]


# --- honest empty summary -------------------------------------------------

def test_channel_with_no_traffic_produces_an_honest_empty_summary_with_no_model_calls(db_path):
    gateway = FakeGateway([])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.calls == 0
    for section in ("what_moved", "blockers", "decisions", "questions"):
        assert result.section_lines[section] == []
    assert "No updates were posted today." in result.content
    assert "No blockers were raised today." in result.content
    assert "No decisions were taken today." in result.content
    assert "No questions or requests are awaiting a reply today." in result.content
    # a silent channel is still a fully populated participation section --
    # "empty" here only ever describes the four content sections.
    assert "no message posted" in result.content


def test_a_channel_where_only_chatter_was_posted_still_makes_no_model_calls(db_path):
    """Chatter and noise are never facts for this digest -- a busy but
    contentless channel is exactly as honestly empty as a silent one."""
    _seed_fact(db_path, message_id="m-chatter", author_id="alice", label="chatter", body="Sounds good, thanks!")

    gateway = FakeGateway([])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.calls == 0
    assert result.section_lines["what_moved"] == []


# --- questions still awaiting an answer -----------------------------------

def test_a_question_with_no_reply_is_still_awaiting_an_answer(db_path):
    _seed_fact(
        db_path, message_id="m-q1", author_id="alice", label="question",
        body="Should we roll this out today?",
    )
    gateway = FakeGateway([_draft(_line("m-q1", "Alice is asking whether to roll this out today."))])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert [line.message_id for line in result.section_lines["questions"]] == ["m-q1"]


@pytest.mark.usefixtures("old_answer_rule")
def test_a_question_with_a_reply_is_no_longer_awaiting_an_answer(db_path):
    _seed_fact(
        db_path, message_id="m-q2", author_id="alice", label="question",
        body="Should we roll this out today?",
    )
    # any non-deleted reply at all counts as addressed -- see
    # _answered_question_ids's own docstring for why this doesn't try
    # to judge whether the reply substantively answers it.
    reply = _message(
        id="m-q2-reply", author_id="bob", body="Yes, go ahead.",
        thread_root_id="m-q2", posted_at="2025-06-02T09:45:00+05:30",
    )
    MessageStore(db_path).upsert_messages([reply])

    gateway = FakeGateway([])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.section_lines["questions"] == []
    assert gateway.calls == 0
    # Not just silently absent -- provably accounted for as answered,
    # not indistinguishable from "never detected as a question at all"
    # (2026-10-01, see DECISION_LOG.md).
    assert [f.message_id for f in result.answered_questions] == ["m-q2"]
    assert "## Questions and requests answered today" in result.content
    assert "Should we roll this out today?" in result.content
    assert "answered." in result.content


@pytest.mark.usefixtures("old_answer_rule")
def test_an_answered_question_is_shown_as_plain_text_not_teams_html(db_path):
    # Live, 2026-11-02: Teams stores bodies as HTML, and this section quotes
    # the body directly, so "<p><at id=...>" markup reached the digest.
    _seed_fact(
        db_path, message_id="m-q7", author_id="alice", label="question",
        body='<p><at id="0">Bob</at>&nbsp;can you share the plan?</p>',
    )
    reply = _message(
        id="m-q7-reply", author_id="bob", body="Shared.",
        thread_root_id="m-q7", posted_at="2025-06-02T09:45:00+05:30",
    )
    MessageStore(db_path).upsert_messages([reply])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), FakeGateway([]), db_path=db_path)

    assert "Bob can you share the plan?" in result.content
    assert "<p>" not in result.content and "&nbsp;" not in result.content


def test_the_digest_markdown_honestly_says_so_when_nothing_was_answered_today(db_path):
    _seed_fact(
        db_path, message_id="m-q6", author_id="alice", label="question",
        body="Should we roll this out today?",
    )
    gateway = FakeGateway([_draft(_line("m-q6", "Alice is asking whether to roll this out today."))])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.answered_questions == []
    assert "## Questions and requests answered today" in result.content
    assert "- No questions or requests were answered today." in result.content


@pytest.mark.usefixtures("old_answer_rule")
def test_a_question_posted_mid_thread_is_answered_by_a_later_sibling_reply(db_path):
    # The question itself is a REPLY within an existing thread (its own
    # thread_root_id points at the thread's real first message, "m-root"),
    # not the thread's root -- the real shape a live channel produced
    # (see DECISION_LOG.md): a question asked partway through an ongoing
    # conversation, answered by a later message in that SAME thread.
    # Neither points at the other directly; both point at "m-root".
    root = _message(id="m-root", author_id="bob", body="Hi team", posted_at="2025-06-02T09:00:00+05:30")
    MessageStore(db_path).upsert_messages([root])
    _seed_fact(
        db_path, message_id="m-q4", author_id="alice", label="question",
        body="Should we roll this out today?",
        thread_root_id="m-root", posted_at="2025-06-02T09:30:00+05:30",
    )
    answer = _message(
        id="m-q4-answer", author_id="bob", body="Yes, go ahead.",
        thread_root_id="m-root", posted_at="2025-06-02T09:45:00+05:30",
    )
    MessageStore(db_path).upsert_messages([answer])

    gateway = FakeGateway([])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.section_lines["questions"] == []
    assert gateway.calls == 0


def test_an_earlier_sibling_in_the_same_thread_does_not_answer_a_later_question(db_path):
    # A message that precedes the question in the same thread must never
    # count as answering a question asked later in it.
    root = _message(id="m-root2", author_id="bob", body="Hi team", posted_at="2025-06-02T09:00:00+05:30")
    early = _message(
        id="m-early-chatter", author_id="bob", body="anyone around?",
        thread_root_id="m-root2", posted_at="2025-06-02T09:15:00+05:30",
    )
    MessageStore(db_path).upsert_messages([root, early])
    _seed_fact(
        db_path, message_id="m-q5", author_id="alice", label="question",
        body="Should we roll this out today?",
        thread_root_id="m-root2", posted_at="2025-06-02T09:30:00+05:30",
    )

    gateway = FakeGateway([_draft(_line("m-q5", "Alice is asking whether to roll this out today."))])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert [line.message_id for line in result.section_lines["questions"]] == ["m-q5"]


def test_a_question_answered_only_by_a_deleted_reply_is_still_awaiting_an_answer(db_path):
    _seed_fact(
        db_path, message_id="m-q3", author_id="alice", label="question",
        body="Should we roll this out today?",
    )
    reply = _message(
        id="m-q3-reply", author_id="bob", body="Yes, go ahead.",
        thread_root_id="m-q3", posted_at="2025-06-02T09:45:00+05:30", is_deleted=True,
    )
    MessageStore(db_path).upsert_messages([reply])

    gateway = FakeGateway([_draft(_line("m-q3", "Alice is asking whether to roll this out today."))])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert [line.message_id for line in result.section_lines["questions"]] == ["m-q3"]


def test_the_askers_own_follow_up_in_the_thread_does_not_answer_their_question(db_path):
    """A person adding a second message to their own question's thread has
    not been answered by anyone (live, 2026-10-07: a question and its
    own-author follow-up moved the question to 'answered')."""
    _seed_fact(
        db_path, message_id="m-q5", author_id="alice", label="question",
        body="Should we roll this out today?",
    )
    own_follow_up = _message(
        id="m-q5-own", author_id="alice", body="I would lean towards waiting, but unsure.",
        thread_root_id="m-q5", posted_at="2025-06-02T09:45:00+05:30",
    )
    MessageStore(db_path).upsert_messages([own_follow_up])

    gateway = FakeGateway([_draft(_line("m-q5", "Alice is asking whether to roll this out today."))])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert [line.message_id for line in result.section_lines["questions"]] == ["m-q5"]
    assert result.answered_questions == []


@pytest.mark.usefixtures("old_answer_rule")
def test_another_persons_reply_still_answers_it_even_when_the_asker_also_followed_up(db_path):
    _seed_fact(
        db_path, message_id="m-q6", author_id="alice", label="question",
        body="Should we roll this out today?",
    )
    MessageStore(db_path).upsert_messages([
        _message(id="m-q6-own", author_id="alice", body="Bumping this, any thoughts?",
                 thread_root_id="m-q6", posted_at="2025-06-02T09:40:00+05:30"),
        _message(id="m-q6-bob", author_id="bob", body="Yes, go ahead.",
                 thread_root_id="m-q6", posted_at="2025-06-02T09:45:00+05:30"),
    ])

    gateway = FakeGateway([])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.section_lines["questions"] == []
    assert [f.message_id for f in result.answered_questions] == ["m-q6"]


class _BudgetRecordingGateway(FakeGateway):
    def __init__(self, texts):
        super().__init__(texts)
        self.max_tokens = []

    def generate(self, prompt, **kwargs):
        self.max_tokens.append(kwargs.get("max_tokens"))
        return super().generate(prompt, **kwargs)


def test_a_busy_section_is_given_room_for_its_whole_answer(db_path):
    """Live, 2026-10-07: seven 'what moved' facts made the model's answer longer than the fixed 1024-token
    limit; it was cut off mid-answer, came back empty three times, and the whole digest failed."""
    ids = [f"m-busy{n}" for n in range(8)]
    for n, mid in enumerate(ids):
        _seed_fact(
            db_path, message_id=mid, author_id="alice", label="update",
            body=f"Finished piece {n} of the export work and ran its tests.",
            posted_at=f"2025-06-02T09:{10 + n}:00+05:30",
        )
    gateway = _BudgetRecordingGateway([_draft(*[_line(mid, f"Piece {n} was finished.") for n, mid in enumerate(ids)])])

    generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.max_tokens[0] > 2048  # eight facts: well beyond the old fixed 1024


def test_a_quiet_section_still_gets_at_least_the_old_limit(db_path):
    _seed_fact(db_path, message_id="m-one", author_id="alice", label="update", body="Deployed the export job to staging.")
    gateway = _BudgetRecordingGateway([_draft(_line("m-one", "The export job was deployed to staging."))])

    generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.max_tokens[0] >= 1024


# --- grounding: only this section's own facts can ground a line ----------

def test_a_line_claiming_a_real_but_unrelated_message_id_is_dropped_not_kept(db_path):
    """The message_lookup handed to the grounding kernel is scoped to
    just this section's own facts -- a message_id that is real
    elsewhere in the store (here: bob's blocker) must not let a
    what_moved line ground itself on content it was never given."""
    _seed_fact(
        db_path, message_id="m-update", author_id="alice", label="update",
        body="Deployed the export job to staging.",
    )
    _seed_fact(
        db_path, message_id="m-blocker", author_id="bob", label="blocker",
        body="Blocked on the staging credentials rotating.",
    )

    gateway = FakeGateway([
        # what_moved's own model call insists, across every retry
        # attempt (ground_with_retry's default max_attempts=3), on
        # bob's blocker message id -- real in the store, but never one
        # of what_moved's own facts, so it can never ground here no
        # matter how the retry is phrased.
        _draft(_line("m-blocker", "Something happened.")),
        _draft(_line("m-blocker", "Something happened again.")),
        _draft(_line("m-blocker", "Something happened yet again.")),
        # blockers' own single call, correctly claiming its own fact.
        _draft(_line("m-blocker", "Bob is blocked on the staging credentials rotating.")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.calls == 4
    assert result.section_lines["what_moved"] == []
    assert result.dropped["what_moved"][0].reason == "unresolvable_message_id"
    assert [line.message_id for line in result.section_lines["blockers"]] == ["m-blocker"]


def test_a_near_miss_quote_is_dropped_and_retried(db_path):
    _seed_fact(
        db_path, message_id="m-update", author_id="alice", label="update",
        body="Deployed the export job to staging.",
    )
    gateway = FakeGateway([
        _draft(_line("m-update", "Alice said this.", quote="Deployed the export job to production.")),
        _draft(_line("m-update", "Alice said this.", quote="Deployed the export job to staging.")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.calls == 2
    assert [line.message_id for line in result.section_lines["what_moved"]] == ["m-update"]


def test_a_deleted_message_never_becomes_a_fact_even_if_classified(db_path):
    _seed_fact(
        db_path, message_id="m-deleted", author_id="alice", label="update",
        body="This was retracted.", is_deleted=True,
    )
    gateway = FakeGateway([])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.section_lines["what_moved"] == []
    assert gateway.calls == 0


def test_a_message_with_no_permalink_never_becomes_a_fact(db_path):
    """Every factual line carries a message permalink -- a message with
    none can never satisfy that, so it is never even offered to the
    model in the first place."""
    _seed_fact(
        db_path, message_id="m-nolink", author_id="alice", label="update",
        body="Deployed the export job.", permalink=None,
    )
    gateway = FakeGateway([])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.section_lines["what_moved"] == []
    assert gateway.calls == 0


def test_a_non_roster_authors_message_never_becomes_a_fact(db_path):
    conn = get_connection(db_path)
    conn.execute("INSERT INTO members (id, display_name) VALUES ('not-on-roster', 'Guest')")
    conn.commit()
    conn.close()

    _seed_fact(
        db_path, message_id="m-outsider", author_id="not-on-roster", label="update",
        body="Deployed the export job.",
    )
    gateway = FakeGateway([])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.section_lines["what_moved"] == []
    assert gateway.calls == 0


# --- participation section -------------------------------------------------

def test_participation_uses_chn14s_exact_three_state_wording(db_path):
    gateway = FakeGateway([])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    by_member = {r.member_id: r.state for r in result.participation}
    assert by_member["dave"] == EXCLUDED
    assert by_member["bob"] == NO_MESSAGE

    assert "dave — excluded - on the exceptions list" in result.content
    assert "bob — no message posted" in result.content


def test_a_member_who_posted_only_chatter_is_posted_no_update_not_silent(db_path):
    _seed_fact(db_path, message_id="m-chatter", author_id="carol", label="chatter", body="Thanks all!")

    gateway = FakeGateway([])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    by_member = {r.member_id: r.state for r in result.participation}
    assert by_member["carol"] == POSTED_NO_UPDATE
    assert "carol — posted, but no update" in result.content


def test_participation_line_reads_every_roster_member_contributed_when_nobody_is_a_non_responder(db_path):
    for member_id in ("alice", "bob", "carol", "dave"):
        _seed_fact(db_path, message_id=f"m-{member_id}", author_id=member_id, label="update", body="Update text here.")

    gateway = FakeGateway([_draft(*[
        _line(f"m-{m}", f"{m} posted an update.") for m in ("alice", "bob", "carol", "dave")
    ])])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert result.participation == []
    assert "Every roster member contributed an update today." in result.content


# --- persistence -----------------------------------------------------------

def test_generate_and_persist_upserts_by_idempotency_key_not_duplicate_rows(db_path):
    gateway = FakeGateway([])
    generate_and_persist_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    _seed_fact(
        db_path, message_id="m-update", author_id="alice", label="update",
        body="Deployed the export job to staging.",
    )
    gateway2 = FakeGateway([_draft(_line("m-update", "Alice deployed the export job to staging."))])
    generate_and_persist_daily_summary(CHANNEL_ID, DAY, make_config(), gateway2, db_path=db_path)

    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT content FROM digests WHERE channel_id = ? AND date = ? AND type = 'daily'",
            (CHANNEL_ID, DAY.isoformat()),
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 1
    assert "Alice deployed the export job to staging." in rows[0]["content"]


def test_digest_store_get_by_idempotency_key(db_path):
    key = f"{CHANNEL_ID}:{DAY.isoformat()}:daily"
    DigestStore(db_path).record(
        channel_id=CHANNEL_ID, date=DAY.isoformat(), type="daily", content="hello", idempotency_key=key,
    )
    row = DigestStore(db_path).get_by_idempotency_key(key)
    assert row["content"] == "hello"
    assert row["published_at"] is None


# --- prompt capability -------------------------------------------------

def test_daily_summary_capability_prompt_is_loaded_from_the_registry():
    prompt = PromptRegistry().get(DAILY_SUMMARY_CAPABILITY)
    assert prompt.capability == "chn13_daily_summary"
    for placeholder in ("{section_label}", "{facts_block}", "{feedback_block}"):
        assert placeholder in prompt.text


# --- a blocker that a later message says is sorted out --------------------
# Live, 2026-10-07: a blocker raised at 14:39 and a message at 14:40 saying the new key arrived and it works
# again both appeared, the first under "Blockers raised" with nothing to say it had moved on.

BLOCKER_AT = "2025-06-02T09:10:00+05:30"
LATER_AT = "2025-06-02T09:40:00+05:30"
EARLIER_AT = "2025-06-02T09:00:00+05:30"
FIXED_TEXT = "The new staging credentials arrived and the deploy works again."


def _followup(blocker, later_message_id, quote) -> str:
    """blocker: the label the model sees ("B1", "B2", ...) or a bare number."""
    label = f"B{blocker}" if isinstance(blocker, int) else blocker
    return json.dumps({"follow_ups": [{"blocker_id": label, "later_message_id": later_message_id, "quote": quote}]})


def _blocker_day(db_path, *, later_at=LATER_AT, later_body=FIXED_TEXT):
    _seed_fact(
        db_path, message_id="m-blocker", author_id="bob", label="blocker",
        body="Blocked on the staging credentials rotating.", permalink="https://t/m-blocker", posted_at=BLOCKER_AT,
    )
    _seed_fact(
        db_path, message_id="m-fix", author_id="alice", label="update",
        body=later_body, permalink="https://t/m-fix", posted_at=later_at,
    )


def _two_sections(*follow_up_texts):
    return [
        _draft(_line("m-fix", "The staging deploy works again.")),
        _draft(_line("m-blocker", "Bob is blocked on the staging credentials rotating.")),
        *follow_up_texts,
    ]


def test_a_blocker_a_later_message_says_is_sorted_gets_that_message_quoted_next_to_it(db_path):
    _blocker_day(db_path)
    gateway = FakeGateway(_two_sections(_followup(1, "m-fix", "The new staging credentials arrived")))

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    blocker_line = next(l for l in result.content.splitlines() if "Bob is blocked" in l)
    assert "later today" in blocker_line
    assert "“The new staging credentials arrived”" in blocker_line
    assert "https://t/m-fix" in blocker_line
    assert "https://t/m-blocker" in blocker_line  # still sourced to the blocker itself
    assert "Blockers raised" in result.content  # the blocker is still reported, not removed


def test_only_the_blocker_the_model_points_at_is_annotated(db_path):
    _seed_fact(
        db_path, message_id="m-blocker", author_id="bob", label="blocker",
        body="Blocked on the staging credentials rotating.", permalink="https://t/m-blocker", posted_at=BLOCKER_AT,
    )
    _seed_fact(
        db_path, message_id="m-blocker2", author_id="carol", label="blocker",
        body="The vendor has not sent the API contract.", permalink="https://t/m-blocker2",
        posted_at="2025-06-02T09:12:00+05:30",
    )
    _seed_fact(
        db_path, message_id="m-fix", author_id="alice", label="update",
        body=FIXED_TEXT, permalink="https://t/m-fix", posted_at=LATER_AT,
    )
    gateway = FakeGateway([
        _draft(_line("m-fix", "The staging deploy works again.")),
        _draft(
            _line("m-blocker", "Bob is blocked on the staging credentials rotating."),
            _line("m-blocker2", "Carol is waiting for the vendor's API contract."),
        ),
        _followup(1, "m-fix", "The new staging credentials arrived"),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    bob = next(l for l in result.content.splitlines() if "Bob is blocked" in l)
    carol = next(l for l in result.content.splitlines() if "Carol is waiting" in l)
    assert "later today" in bob
    assert "later today" not in carol


def test_nothing_is_added_when_the_model_finds_no_follow_up(db_path):
    _blocker_day(db_path)
    gateway = FakeGateway(_two_sections(json.dumps({"follow_ups": []})))

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "later today" not in result.content


@pytest.mark.parametrize("bad_follow_up, why", [
    (_followup(1, "m-fix", "the credentials were sorted out hours ago"), "a quote that is not in the message"),
    (_followup(1, "m-made-up", "The new staging credentials arrived"), "a message that does not exist"),
    (_followup(1, "m-blocker", "Blocked on the staging credentials"), "the blocker's own message"),
    (_followup(7, "m-fix", "The new staging credentials arrived"), "a blocker that does not exist"),
    (_followup(0, "m-fix", "The new staging credentials arrived"), "a blocker numbered 0 (counting from zero is not a guess to make)"),
    (_followup("the staging one", "m-fix", "The new staging credentials arrived"), "a blocker label that is not one we gave"),
    (_followup(1, "m-fix", "arrived"), "a quote too short to mean anything"),
])
def test_a_follow_up_that_cannot_be_checked_is_dropped(db_path, bad_follow_up, why):
    _blocker_day(db_path)
    gateway = FakeGateway(_two_sections(bad_follow_up))

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "later today" not in result.content, why


def test_a_message_posted_before_the_blocker_cannot_be_its_follow_up(db_path):
    _blocker_day(db_path, later_at=EARLIER_AT)  # the "fix" was posted before the blocker was raised
    gateway = FakeGateway([
        _draft(_line("m-fix", "The staging deploy works again.")),
        _draft(_line("m-blocker", "Bob is blocked on the staging credentials rotating.")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.calls == 2  # nothing later than the blocker, so the model is not even asked
    assert "later today" not in result.content


def test_a_model_that_answers_nonsense_leaves_the_digest_as_it_was(db_path):
    _blocker_day(db_path)
    plain = FakeGateway(_two_sections(json.dumps({"follow_ups": []})))
    broken = FakeGateway(_two_sections("not json at all", "still not json", "nope"))

    expected = generate_daily_summary(CHANNEL_ID, DAY, make_config(), plain, db_path=db_path).content
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), broken, db_path=db_path)

    assert result.content == expected


def test_no_blockers_means_no_extra_model_call(db_path):
    _seed_fact(db_path, message_id="m-fix", author_id="alice", label="update", body=FIXED_TEXT, posted_at=LATER_AT)
    gateway = FakeGateway([_draft(_line("m-fix", "The staging deploy works again."))])

    generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.calls == 1


def test_it_can_be_switched_off(db_path, monkeypatch):
    monkeypatch.setenv("P1_BLOCKER_FOLLOWUPS", "0")
    _blocker_day(db_path)
    gateway = FakeGateway([
        _draft(_line("m-fix", "The staging deploy works again.")),
        _draft(_line("m-blocker", "Bob is blocked on the staging credentials rotating.")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert gateway.calls == 2 and "later today" not in result.content


def test_the_follow_up_does_not_change_anything_but_the_one_blocker_line(db_path):
    _blocker_day(db_path)
    without = generate_daily_summary(
        CHANNEL_ID, DAY, make_config(), FakeGateway(_two_sections(json.dumps({"follow_ups": []}))), db_path=db_path,
    )
    with_it = generate_daily_summary(
        CHANNEL_ID, DAY, make_config(), FakeGateway(_two_sections(_followup(1, "m-fix", "The new staging credentials arrived"))),
        db_path=db_path,
    )

    a, b = without.content.splitlines(), with_it.content.splitlines()
    changed = [(x, y) for x, y in zip(a, b) if x != y]
    assert len(a) == len(b) and len(changed) == 1
    assert changed[0][1].startswith(changed[0][0])  # the same line, with the note added after it
    assert without.section_lines == with_it.section_lines


def test_a_quote_is_checked_against_the_plain_text_of_a_message_posted_as_html(db_path):
    _blocker_day(db_path, later_body="<p>The new staging&nbsp;credentials arrived and the deploy works again.&nbsp;</p>")
    gateway = FakeGateway(_two_sections(_followup(1, "m-fix", "The new staging credentials arrived")))

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "later today" in result.content


def test_one_follow_up_that_does_not_check_out_does_not_cost_the_valid_one_beside_it(db_path):
    _blocker_day(db_path)
    mixed = json.dumps({"follow_ups": [
        {"blocker_id": "B1", "later_message_id": "m-made-up", "quote": "The new staging credentials arrived"},
        {"blocker_id": "B1", "later_message_id": "m-fix", "quote": "The new staging credentials arrived"},
    ]})
    gateway = FakeGateway(_two_sections(mixed))

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "https://t/m-fix" in next(l for l in result.content.splitlines() if "Bob is blocked" in l)


def test_the_blocker_may_be_given_as_a_bare_number_or_a_lower_case_label(db_path):
    for label in ("1", "b1", " B1 "):
        _blocker_day(db_path)
        gateway = FakeGateway(_two_sections(_followup(label, "m-fix", "The new staging credentials arrived")))

        result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

        assert "later today" in result.content, label


# --- who did what: every line names its author, looked up in code -------------

def _set_name(db_path, member_id, name):
    conn = get_connection(db_path)
    conn.execute("UPDATE members SET display_name = ? WHERE id = ?", (name, member_id))
    conn.commit()
    conn.close()


def test_every_digest_line_starts_with_its_authors_real_name(db_path):
    _set_name(db_path, "alice", "Alice Perera")
    _set_name(db_path, "bob", "Bob Silva")
    _seed_fact(
        db_path, message_id="m-update", author_id="alice", label="update",
        body="Deployed the export job to staging.", permalink="https://t/m-update",
    )
    _seed_fact(
        db_path, message_id="m-blocker", author_id="bob", label="blocker",
        body="Blocked on the staging credentials rotating.", permalink="https://t/m-blocker",
    )
    gateway = FakeGateway([
        _draft(_line("m-update", "Deployed the export job to staging.")),
        _draft(_line("m-blocker", "Blocked on the staging credentials rotating.")),
    ])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "- **Alice Perera:** Deployed the export job to staging. ([source](https://t/m-update))" in result.content
    assert "- **Bob Silva:** Blocked on the staging credentials rotating. ([source](https://t/m-blocker))" in result.content


def test_a_display_name_cannot_add_a_link_or_a_new_line_to_the_digest(db_path):
    _set_name(db_path, "alice", "Alice [open this](http://evil.example)\n## Decisions")
    _seed_fact(
        db_path, message_id="m-update", author_id="alice", label="update",
        body="Deployed the export job to staging.", permalink="https://t/m-update",
    )
    gateway = FakeGateway([_draft(_line("m-update", "Deployed the export job to staging.")), _draft(), _draft(), _draft()])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "[open this](" not in result.content
    assert "\n## Decisions\n" not in result.content
    assert "- **Alice \\[open this\\]\\(http://evil.example\\) \\#\\# Decisions:**" in result.content


def test_the_name_comes_from_the_lines_message_not_from_what_the_model_wrote(db_path):
    """The model cannot attach the wrong person: the name is the cited message's author."""
    _set_name(db_path, "bob", "Bob Silva")
    _seed_fact(
        db_path, message_id="m-b", author_id="bob", label="update",
        body="Fixed the login bug.", permalink="https://t/m-b",
    )
    gateway = FakeGateway([_draft(_line("m-b", "Fixed the login bug."))])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "- **Bob Silva:** Fixed the login bug." in result.content
    assert "Alice" not in result.content.split("## Participation")[0]


@pytest.mark.usefixtures("old_answer_rule")
def test_an_answered_question_names_who_asked_it(db_path):
    _set_name(db_path, "alice", "Alice Perera")
    _seed_fact(db_path, message_id="m-qa", author_id="alice", label="question", body="Should we roll this out today?")
    reply = _message(
        id="m-qa-reply", author_id="bob", body="Yes, go ahead.",
        thread_root_id="m-qa", posted_at="2025-06-02T09:45:00+05:30",
    )
    MessageStore(db_path).upsert_messages([reply])

    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), FakeGateway([]), db_path=db_path)

    assert "- **Alice Perera:** Should we roll this out today?" in result.content


# --- the answer check: is a reply really an answer? ---------------------------

def _answers(*items) -> str:
    return json.dumps({"answers": [
        {"question_id": q, "reply_message_id": r, "quote": quote} for q, r, quote in items
    ]})


@pytest.fixture()
def asked_with_replies(db_path):
    """Live, 2026-11-10: a question, then someone else's own question, then a real answer to that second one."""
    _seed_fact(db_path, message_id="m-meet", author_id="alice", label="question", body="Do we have the meeting at 4 today?")
    _seed_fact(
        db_path, message_id="m-task", author_id="bob", label="question", body="Were you referring to the deployment task?",
        thread_root_id="m-meet", posted_at="2025-06-02T09:45:00+05:30",
    )
    _seed_fact(
        db_path, message_id="m-yes", author_id="carol", label="chatter", body="Yes, the deployment task.",
        thread_root_id="m-meet", posted_at="2025-06-02T09:50:00+05:30",
    )
    return db_path


def test_only_a_reply_that_really_answers_counts(asked_with_replies):
    gateway = FakeGateway([
        _answers(("Q2", "m-yes", "Yes, the deployment task.")),
        _draft(_line("m-meet", "Alice asked whether the meeting is at 4 today.")),
    ])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=asked_with_replies)

    # The other person's own question did not answer Alice; Carol's reply answered Bob.
    assert [line.message_id for line in result.section_lines["questions"]] == ["m-meet"]
    assert [f.message_id for f in result.answered_questions] == ["m-task"]
    assert "answered by carol: “Yes, the deployment task.”" in result.content
    # Each question is shown only the replies that came after it, from someone else.
    answer_prompt = gateway.prompts[0]
    q1, q2 = answer_prompt.split("Q1.", 1)[1].split("Q2.", 1)
    assert "m-task" in q1 and "m-yes" in q1
    assert "m-yes" in q2 and "m-task" not in q2


def test_no_answer_found_leaves_every_question_awaiting(asked_with_replies):
    gateway = FakeGateway([
        _answers(),
        _draft(
            _line("m-meet", "Alice asked whether the meeting is at 4 today."),
            _line("m-task", "Bob asked whether the deployment task was meant."),
        ),
    ])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=asked_with_replies)

    assert sorted(line.message_id for line in result.section_lines["questions"]) == ["m-meet", "m-task"]
    assert result.answered_questions == []
    assert "- No questions or requests were answered today." in result.content


@pytest.mark.parametrize(
    "bad",
    [
        ("Q1", "m-yes", "the meeting is at 4"),          # words that are not in the reply
        ("Q2", "m-task", "Were you referring"),           # a reply that is not under that question
        ("Q2", "m-made-up", "Yes, the deployment task."),  # a reply that does not exist
        ("Q9", "m-yes", "Yes, the deployment task."),     # a question that does not exist
    ],
)
def test_an_answer_that_does_not_check_out_is_ignored(asked_with_replies, bad):
    gateway = FakeGateway([
        _answers(bad),
        _draft(
            _line("m-meet", "Alice asked whether the meeting is at 4 today."),
            _line("m-task", "Bob asked whether the deployment task was meant."),
        ),
    ])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=asked_with_replies)
    assert result.answered_questions == []


def test_when_the_check_fails_nothing_is_called_answered(asked_with_replies):
    from p1.reporting.facts import gather_daily_facts, replies_to_questions
    from p1.reporting.question_answers import check_answers

    class Broken:
        def generate(self, prompt, **kwargs):
            raise RuntimeError("model unavailable")

    _, _, replied = gather_daily_facts(CHANNEL_ID, DAY, make_config(), asked_with_replies)
    found = check_answers(Broken(), PromptRegistry(), replied, replies_to_questions(replied, asked_with_replies), str)
    assert found == {}


def test_no_extra_model_call_when_no_question_has_a_reply(db_path):
    _seed_fact(db_path, message_id="m-q1", author_id="alice", label="question", body="Should we roll this out today?")
    gateway = FakeGateway([_draft(_line("m-q1", "Alice is asking whether to roll this out today."))])
    generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)
    assert gateway.calls == 1


def test_switched_off_brings_back_the_old_rule(asked_with_replies, monkeypatch):
    monkeypatch.setenv("P1_ANSWER_CHECK", "0")
    gateway = FakeGateway([])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=asked_with_replies)
    assert sorted(f.message_id for f in result.answered_questions) == ["m-meet", "m-task"]
    assert gateway.calls == 0


def test_a_link_in_a_reply_or_question_cannot_become_a_disguised_link(db_path):
    _seed_fact(
        db_path, message_id="m-q", author_id="alice", label="question",
        body="Where is it? See [the spec](https://evil.example/spec)",
    )
    _seed_fact(
        db_path, message_id="m-a", author_id="bob", label="chatter",
        body="It is here: [official docs](https://evil.example/login)",
        thread_root_id="m-q", posted_at="2025-06-02T09:45:00+05:30",
    )
    gateway = FakeGateway([_answers(("Q1", "m-a", "It is here: [official docs](https://evil.example/login)"))])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert [f.message_id for f in result.answered_questions] == ["m-q"]
    assert "[official docs] (https://evil.example/login)" in result.content
    assert "[the spec] (https://evil.example/spec)" in result.content
    assert "](https://evil.example" not in result.content


def test_an_answer_without_a_link_is_shown_without_an_empty_source(db_path):
    _seed_fact(db_path, message_id="m-q", author_id="alice", label="question", body="Is the meeting at 4?")
    _seed_fact(
        db_path, message_id="m-a", author_id="bob", label="chatter", body="Yes, at 4.", permalink=None,
        thread_root_id="m-q", posted_at="2025-06-02T09:45:00+05:30",
    )
    gateway = FakeGateway([_answers(("Q1", "m-a", "Yes, at 4."))])
    result = generate_daily_summary(CHANNEL_ID, DAY, make_config(), gateway, db_path=db_path)

    assert "answered by bob: “Yes, at 4.”" in result.content
    assert "[source]()" not in result.content
