"""Challenging a posted summary: what gets answered, what gets corrected, and what is left alone.

The model is a stand-in that says what each test wants it to say; everything it claims is checked by the real code,
on a throwaway database, with the log publisher (nothing leaves the machine).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time

import pytest

from p1.adapters.teams_publisher_mock import LogPublisher
from p1.adapters.teams_reader import TeamsMessage
from p1.challenge.job import run_challenge_tick
from p1.config.schema import ChannelConfig
from p1.detection.pipeline import classify_and_persist
from p1.llm.gateway import LLMGatewayError, LLMResponse
from p1.storage.challenges_repo import ChallengeStore
from p1.storage.classifications_repo import ClassificationStore
from p1.storage.db import get_connection, init_db
from p1.storage.digests_repo import DigestStore
from p1.storage.messages_repo import MessageStore

TZ = "Asia/Colombo"
DAY = date(2025, 6, 2)  # a Monday
CHANNEL = "c1"
OTHER_CHANNEL = "c2"
SUMMARY_ID = "summary-1"
NOW = datetime.fromisoformat("2025-06-02T18:30:00+05:30")
POSTED_SUMMARY = "**Channel One — Daily Summary (2025-06-02)**\n\n## What moved\n- **bob:** Deployed the export job. ([source](https://t/m-bob))"


def config() -> ChannelConfig:
    return ChannelConfig(
        channel_id=CHANNEL, display_name="Channel One", allowlisted=True, roster=["alice", "bob"],
        update_window_start=time(8, 0), update_window_end=time(17, 30), timezone=TZ,
        working_days=["Mon", "Tue", "Wed", "Thu", "Fri"], length_floor=10, count_thread_replies=True,
        ignore_bots=True, daily_digest_time=time(17, 30), weekly_digest_day="Fri", weekly_digest_time=time(17, 45),
        channel_owner_id="alice",
    )


def say(db_path, message_id, author, at, body, *, channel=CHANNEL, root=None, label=None, bot=False):
    MessageStore(db_path).upsert_messages([
        TeamsMessage(
            id=message_id, channel_id=channel, author_id=author, posted_at=f"{at}+05:30" if "+" not in at else at,
            body=body, permalink=f"https://t/{message_id}", thread_root_id=root, is_bot=bot,
        )
    ])
    if label:
        ClassificationStore(db_path).record(message_id=message_id, label=label, method="model", confidence=0.9)


def make_database(folder) -> str:
    """A channel with one update from bob and the day's summary posted, listing it."""
    path = str(folder / "test.db")
    init_db(path)
    conn = get_connection(path)
    conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES ('c1', 'Channel One', 1)")
    conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES ('c2', 'Channel Two', 1)")
    for member in ("alice", "bob"):
        conn.execute("INSERT INTO members (id, display_name) VALUES (?, ?)", (member, member.title()))
    conn.commit()
    conn.close()
    say(path, "m-bob", "bob", "2025-06-02T10:00:00", "Deployed the export job.", label="update")
    say(path, SUMMARY_ID, None, "2025-06-02T17:30:00", "<p><strong>Channel One — Daily Summary (2025-06-02)</strong></p>", bot=True)
    digests = DigestStore(path)
    key = f"{CHANNEL}:2025-06-02:daily"
    digests.record(channel_id=CHANNEL, date="2025-06-02", type="daily", content=POSTED_SUMMARY, idempotency_key=key)
    digests.mark_published(idempotency_key=key, published_at="2025-06-02T12:00:00+00:00")
    return path


@pytest.fixture()
def db_path(tmp_path):
    return make_database(tmp_path)


def labelled(prompt: str, words: str) -> str:
    """The M-number the prompt gave the message holding these words."""
    block = prompt.split("Messages you may use as evidence")[1].split("Earlier in this same thread")[0]
    for number, text in re.findall(r"^(M\d+)\. .*\n\s+\"(.*)\"$", block, re.MULTILINE):
        if words in text:
            return number
    raise AssertionError(f"{words!r} was not given to the model:\n{block}")


def dispute(*evidence, **extra):
    """A model answer saying the summary missed these: (words in the message, belongs_in)."""

    def answer(prompt):
        found = [{"message": labelled(prompt, words), "quote": words, "belongs_in": where} for words, where in evidence]
        said = re.search(r"THE MESSAGE \([^)]*\), from [^\n]*:\n(.*?)\n=====", prompt, re.DOTALL).group(1)  # all of it is the complaint
        return {"kind": "dispute", "verdict": "summary_wrong" if found else "no_evidence", "evidence": found, "complaint": said, **extra}

    return answer


OTHER_TALK = {"kind": "other"}


class Model:
    """Answers the challenge check from a queue, and writes summary lines straight from the facts it is given."""

    def __init__(self, *challenge_answers):
        self.queue = list(challenge_answers)
        self.asked: list[str] = []

    def generate(self, prompt, **kwargs):
        tool = kwargs["tool_choice"]["name"]
        if tool == "summary_challenge":
            self.asked.append(prompt)
            answer = self.queue.pop(0)
            text = json.dumps(answer(prompt) if callable(answer) else answer)
        elif tool == "daily_summary_section":
            facts = re.findall(r"message_id: (\S+)\n\s+author: \S+\n\s+text: \"(.*)\"", prompt)
            text = json.dumps({"lines": [{"message_id": m, "text": body, "quote": body} for m, body in facts]})
        elif tool == "weekly_narrative":
            text = json.dumps({"narrative": "A quiet week."})
        else:
            text = "{}"
        return LLMResponse(
            text=text, provider="anthropic", model="fake", prompt_tokens=1, completion_tokens=1, latency_ms=0.0,
            cache_hit=False,
        )


@pytest.fixture()
def publisher(tmp_path):
    return LogPublisher(tmp_path / "sent.jsonl")


def tick(db_path, model, publisher, *, now=NOW, env=None):
    logs: list[str] = []
    run_challenge_tick(
        channel_id=CHANNEL, gateway=model, publisher=publisher, db_path=db_path, live_config=config, log=logs.append,
        now=now, env={"P1_ANSWER_CHALLENGES": "1"} if env is None else env,
    )
    return logs


def label_of(db_path, message_id):
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT label FROM classifications WHERE message_id = ?", (message_id,)).fetchone()
    finally:
        conn.close()
    return row["label"] if row else None


def test_a_message_read_as_chat_is_admitted_corrected_and_the_summary_reposted(db_path, publisher):
    say(db_path, "m-alice", "alice", "2025-06-02T14:05:00", "Finished the login fix.", label="chatter")
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "I did post an update today!", label="update")

    tick(db_path, Model(dispute(("Finished the login fix.", "update"))), publisher)

    [reply] = publisher.read_log()
    assert (reply["action_type"], reply["target"], reply["message_id"]) == ("channel_reply", CHANNEL, "m-ask")
    assert "I have corrected the summary" in reply["content"]
    assert "Your message at 14:05 was there and I left it out. That was my mistake" in reply["content"]
    assert "Here is the corrected summary." in reply["content"] and "https://t/m-alice" in reply["content"]
    assert label_of(db_path, "m-alice") == "update"
    assert label_of(db_path, "m-ask") is None  # the complaint is not an update
    assert "https://t/m-ask" not in reply["content"]
    saved = ChallengeStore(db_path).get("m-ask")
    assert saved.outcome == "corrected" and saved.answered_at
    conn = get_connection(db_path)
    sent = conn.execute("SELECT type, status, approver_id FROM proposals").fetchall()
    conn.close()
    assert [(row["type"], row["status"]) for row in sent] == [("challenge_corrected", "applied")]


def test_something_posted_after_the_summary_is_added_and_stays_added_when_read_again(db_path, publisher):
    say(db_path, "m-late", "alice", "2025-06-02T18:10:00", "Finished the login fix.")
    tick(db_path, Model(dispute(("Finished the login fix.", "update"))), publisher)

    [reply] = publisher.read_log()
    assert "You posted at 18:10, after the summary went out at 17:30. I have added it" in reply["content"]
    assert "https://t/m-late" in reply["content"]

    # The next poll reads it again: posted outside the update window, it would be noise by rule.
    messages = [TeamsMessage(
        id="m-late", channel_id=CHANNEL, author_id="alice", posted_at="2025-06-02T18:10:00+05:30",
        body="Finished the login fix.", permalink="https://t/m-late",
    )]
    [outcome] = classify_and_persist(messages, config(), Model(), db_path=db_path)
    assert (outcome.label, outcome.rule_name) == ("update", "challenge_correction")
    assert label_of(db_path, "m-late") == "update"


def test_a_reply_under_the_summary_with_nothing_to_show_changes_nothing_and_asks_for_it(db_path, publisher):
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "I did post an update today!", root=SUMMARY_ID)
    tick(db_path, Model(dispute()), publisher)

    [reply] = publisher.read_log()
    assert reply["message_id"] == SUMMARY_ID  # answered in the same thread
    assert "could not find that, so I have not changed the summary" in reply["content"]
    assert "Channel One" in reply["content"] and "up to 18:30" in reply["content"]
    assert ChallengeStore(db_path).get("m-ask").outcome == "unchanged"
    assert DigestStore(db_path).get_by_idempotency_key(f"{CHANNEL}:2025-06-02:daily")["content"] == POSTED_SUMMARY


def test_ordinary_messages_and_thanks_get_no_answer_and_are_asked_about_once(db_path, publisher):
    say(db_path, "m-work", "alice", "2025-06-02T17:40:00", "Starting on the reports page now.", label="update")
    say(db_path, "m-thanks", "bob", "2025-06-02T17:41:00", "Thanks for the summary.", root=SUMMARY_ID)
    model = Model(OTHER_TALK, OTHER_TALK)
    tick(db_path, model, publisher)
    tick(db_path, model, publisher)

    assert publisher.read_log() == []
    assert len(model.asked) == 2
    assert label_of(db_path, "m-work") == "update"  # still that person's own update


def test_a_quote_the_message_does_not_hold_is_not_believed(db_path, publisher):
    say(db_path, "m-alice", "alice", "2025-06-02T14:05:00", "Lunch anyone?", label="chatter")
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "You missed my login fix.", root=SUMMARY_ID)
    made_up = {"kind": "dispute", "verdict": "summary_wrong",
               "evidence": [{"message": "M2", "quote": "Finished the login fix.", "belongs_in": "update"}]}
    tick(db_path, Model(made_up), publisher)

    assert "have not changed the summary" in publisher.read_log()[0]["content"]
    assert label_of(db_path, "m-alice") == "chatter"


def test_a_post_in_another_channel_is_named_not_quoted_and_changes_nothing(db_path, publisher):
    say(db_path, "m-away", "alice", "2025-06-02T15:00:00", "Finished the login fix.", channel=OTHER_CHANNEL, label="update")
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "I did post an update today!", root=SUMMARY_ID)
    tick(db_path, Model(dispute(("Finished the login fix.", "update"))), publisher)

    content = publisher.read_log()[0]["content"]
    assert "I found your message at 15:00 in Channel Two, not in this channel" in content
    assert "Finished the login fix." not in content
    assert ChallengeStore(db_path).get("m-ask").reason == "elsewhere"


def test_one_person_gets_three_answers_about_one_summary(db_path, publisher):
    for number in range(4):
        say(db_path, f"m-ask-{number}", "alice", f"2025-06-02T17:5{number}:00", "That is still wrong.", root=SUMMARY_ID)
    model = Model(dispute(), dispute(), dispute())
    tick(db_path, model, publisher)

    assert len(publisher.read_log()) == 3
    assert ChallengeStore(db_path).get("m-ask-3").outcome == "over_limit"


def test_a_follow_up_in_the_thread_of_an_answered_challenge_is_about_the_same_summary(db_path, publisher):
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "I did post an update today!")
    model = Model(dispute(), dispute(("Finished the login fix.", "update")))
    tick(db_path, model, publisher)
    say(db_path, "m-proof", "alice", "2025-06-02T18:00:00", "Finished the login fix.", root="m-ask")
    tick(db_path, model, publisher)

    _, second = publisher.read_log()
    assert second["message_id"] == "m-ask" and "I have added it" in second["content"]
    assert label_of(db_path, "m-proof") == "update"


def test_a_failed_post_is_retried_without_asking_the_model_again(db_path, publisher):
    class Down(LogPublisher):
        def reply_to_channel_message(self, channel_id, message_id, content):
            raise RuntimeError("the flow is down")

    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "I did post an update today!", root=SUMMARY_ID)
    model = Model(dispute())
    tick(db_path, model, Down(publisher._log_path))
    assert ChallengeStore(db_path).get("m-ask").answered_at is None

    tick(db_path, model, publisher)
    tick(db_path, model, publisher)
    assert len(publisher.read_log()) == 1 and len(model.asked) == 1


def test_it_is_off_until_switched_on_and_held_by_the_kill_switch(db_path, publisher, tmp_path, monkeypatch):
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "I did post an update today!", root=SUMMARY_ID)
    model = Model(dispute())
    tick(db_path, model, publisher, env={})

    flag = tmp_path / "kill"
    flag.write_text("on")
    monkeypatch.setenv("DEB_KILL_SWITCH_FILE", str(flag))
    tick(db_path, model, publisher)
    assert model.asked == [] and publisher.read_log() == []

    flag.unlink()
    tick(db_path, model, publisher)
    assert len(publisher.read_log()) == 1


def test_old_messages_and_the_models_links_are_left_out(db_path, publisher):
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "Why is the export listed?", root=SUMMARY_ID)
    model = Model({"kind": "question", "verdict": "summary_right", "summary_quote": "Deployed the export job.",
                   "explanation": "Bob posted it. See [here](https://evil.example/x)."})
    tick(db_path, model, publisher, now=datetime.fromisoformat("2025-06-09T09:00:00+05:30"))
    assert model.asked == []

    tick(db_path, model, publisher)
    content = publisher.read_log()[0]["content"]
    assert content.startswith("Bob posted it. See here") and "evil.example" not in content
    assert ChallengeStore(db_path).get("m-ask").outcome == "explained"


def test_an_explanation_that_guesses_someones_gender_is_not_posted(db_path, publisher):
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "Where is the export line from?", root=SUMMARY_ID)
    tick(db_path, Model({"kind": "question", "verdict": "summary_right", "summary_quote": "Deployed the export job.",
                         "evidence": [{"message": "M1", "quote": "Deployed the export job.", "belongs_in": "update"}],
                         "explanation": "Bob said he deployed it."}), publisher)

    content = publisher.read_log()[0]["content"]
    assert content == "Bob at 10:00: “Deployed the export job.”"


@pytest.mark.parametrize("complaint", ["", "you left me out"])  # none given, or words the message does not hold
def test_a_late_update_that_complains_of_nothing_is_left_alone(db_path, publisher, complaint):
    say(db_path, "m-late", "alice", "2025-06-02T17:45:00", "I fixed the login page.", label="update")
    tick(db_path, Model(dispute(("I fixed the login page", "update"), complaint=complaint)), publisher)

    assert publisher.read_log() == []
    assert ChallengeStore(db_path).get("m-late").outcome == "ignored"
    assert DigestStore(db_path).get_by_idempotency_key(f"{CHANNEL}:2025-06-02:daily")["content"] == POSTED_SUMMARY


def test_a_reply_under_the_summary_needs_no_words_of_complaint(db_path, publisher):
    say(db_path, "m-reply", "alice", "2025-06-02T17:45:00", "I fixed the login page.", root=SUMMARY_ID)
    tick(db_path, Model(dispute(("I fixed the login page", "update"), complaint="")), publisher)

    assert publisher.read_log()[0]["content"].startswith("You are right")


def test_a_sentence_naming_a_message_by_its_label_is_not_posted(db_path, publisher):
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "I did post an update today!", root=SUMMARY_ID)
    explanation = "M1 is the update message. The export job is listed."
    tick(db_path, Model(dispute(verdict="summary_right", summary_quote="Deployed the export job.", explanation=explanation)), publisher)

    [reply] = publisher.read_log()
    assert "M1" not in reply["content"] and "The export job is listed." in reply["content"]



# -- when Claude does not answer: the local model is only asked what one message reports ----------------------------


class Refused:
    """Claude refuses the long question; the local model is asked about one message at a time."""

    provider = "bedrock"

    def __init__(self, *labels):
        self.labels = list(labels)
        self.asked: list[str] = []
        self.writer = Model()

    def generate(self, prompt, **kwargs):
        tool = kwargs["tool_choice"]["name"]
        if tool == "summary_challenge":
            assert kwargs["fallback"] is False
            raise LLMGatewayError("403")
        if tool != "summary_line":
            return self.writer.generate(prompt, **kwargs)
        self.asked.append(prompt)
        return LLMResponse(
            text=json.dumps({"belongs_in": self.labels.pop(0)}), provider="ollama", model="fake", prompt_tokens=1,
            completion_tokens=1, latency_ms=0.0, cache_hit=False, degraded=True,
        )


def test_without_claude_a_missed_update_is_still_added(db_path, publisher):
    say(db_path, "m-alice", "alice", "2025-06-02T14:05:00", "Finished the login fix.", label="chatter")
    say(db_path, "m-ask", "alice", "2025-06-02T17:50:00", "You left me out of the summary.")

    tick(db_path, Refused("update"), publisher)

    [reply] = publisher.read_log()
    assert "I have corrected the summary" in reply["content"] and "https://t/m-alice" in reply["content"]
    assert ChallengeStore(db_path).get("m-ask").outcome == "corrected"


@pytest.mark.parametrize(
    "text",
    [
        "Today's update: I fixed the login page and wrote its tests.",
        "I finished the daily summary feature and reviewed two pull requests.",
        "I am working on RSA-1. move it to In Progress",
        "Who is handling the deploy today?",
    ],
)
def test_without_claude_ordinary_posts_are_left_alone_and_nothing_is_asked(db_path, publisher, text):
    say(db_path, "m-say", "alice", "2025-06-02T17:50:00", text)
    model = Refused()

    tick(db_path, model, publisher)

    assert publisher.read_log() == [] and model.asked == []


def test_without_claude_news_inside_a_complaint_is_added(db_path, publisher):
    say(db_path, "m-say", "alice", "2025-06-02T17:50:00", "You left me out, I finished the export today.")

    tick(db_path, Refused("update"), publisher)

    [reply] = publisher.read_log()
    assert "I finished the export today." in reply["content"] and "https://t/m-say" in reply["content"]


def test_without_claude_a_bare_claim_changes_nothing(db_path, publisher):
    say(db_path, "m-say", "alice", "2025-06-02T17:50:00", "I did post an update")
    model = Refused()

    tick(db_path, model, publisher)

    [reply] = publisher.read_log()
    assert "have not changed the summary" in reply["content"] and model.asked == []


def test_without_claude_a_question_is_answered_with_the_listed_message(db_path, publisher):
    say(db_path, "m-say", "alice", "2025-06-02T17:50:00", "Why is the export job listed?", root=SUMMARY_ID)

    tick(db_path, Refused(), publisher)

    [reply] = publisher.read_log()
    assert "Deployed the export job." in reply["content"] and "I have corrected" not in reply["content"]


# The weekly roll-up is challenged the same way, over its seven days.

WEEKLY_ID = "weekly-1"
POSTED_WEEKLY = "**Channel One — Weekly Roll-up (2025-05-31 to 2025-06-06)**\n\n## Participation\n- **Alice:** 0% (0/5 days)"
FRIDAY_EVENING = datetime.fromisoformat("2025-06-06T19:00:00+05:30")


def post_weekly(db_path):
    say(db_path, WEEKLY_ID, None, "2025-06-06T17:45:00",
        "<p><strong>Channel One — Weekly Roll-up (2025-05-31 to 2025-06-06)</strong></p>", bot=True)
    digests = DigestStore(db_path)
    key = f"{CHANNEL}:2025-06-06:weekly"
    digests.record(channel_id=CHANNEL, date="2025-06-06", type="weekly", content=POSTED_WEEKLY, idempotency_key=key)
    digests.mark_published(idempotency_key=key, published_at="2025-06-06T12:15:00+00:00")


def test_a_challenge_under_the_weekly_roll_up_recounts_the_week_and_reposts_it(db_path, publisher):
    say(db_path, "m-alice", "alice", "2025-06-03T14:05:00", "Finished the login fix.", label="chatter")
    post_weekly(db_path)
    say(db_path, "m-ask", "alice", "2025-06-06T18:00:00", "You missed my login fix on Tuesday.", root=WEEKLY_ID)

    tick(db_path, Model(dispute(("Finished the login fix.", "update"))), publisher, now=FRIDAY_EVENING)

    [reply] = publisher.read_log()
    assert reply["message_id"] == WEEKLY_ID
    assert "You are right. I have corrected the weekly roll-up." in reply["content"]
    assert "Here is the corrected weekly roll-up." in reply["content"]
    assert "Weekly Roll-up (2025-05-31 to 2025-06-06)" in reply["content"]
    assert "could not add a line" not in reply["content"]  # a roll-up counts updates, it does not list them
    assert label_of(db_path, "m-alice") == "update"
    stored = DigestStore(db_path).get_by_idempotency_key(f"{CHANNEL}:2025-06-06:weekly")
    assert "**Alice**: 20% (1 of 5 working days" in stored["content"] and stored["published_at"]


def test_an_update_the_roll_up_already_counts_changes_nothing(db_path, publisher):
    say(db_path, "m-alice", "alice", "2025-06-03T14:05:00", "Finished the login fix.", label="update")
    post_weekly(db_path)
    say(db_path, "m-ask", "alice", "2025-06-06T18:00:00", "You missed my login fix on Tuesday.", root=WEEKLY_ID)

    tick(db_path, Model(dispute(("Finished the login fix.", "update"))), publisher, now=FRIDAY_EVENING)

    assert "the weekly roll-up already has it under Participation" in publisher.read_log()[0]["content"]


def test_a_message_from_before_the_week_is_not_added_to_the_roll_up(db_path, publisher):
    say(db_path, "m-old", "alice", "2025-05-28T14:05:00", "Finished the login fix.", label="chatter")
    post_weekly(db_path)
    say(db_path, "m-ask", "alice", "2025-06-06T18:00:00", "You missed my login fix.", root=WEEKLY_ID)
    asked = Model({"kind": "dispute", "verdict": "no_evidence", "evidence": [], "complaint": "You missed my login fix."})

    tick(db_path, asked, publisher, now=FRIDAY_EVENING)

    assert "Finished the login fix." not in asked.asked[0]  # not given as evidence
    assert "31 May to 06 Jun" in publisher.read_log()[0]["content"]


def test_a_new_message_is_about_the_daily_summary_unless_it_speaks_of_the_week(db_path, publisher):
    post_weekly(db_path)
    say(db_path, "m-day", "alice", "2025-06-06T18:00:00", "The summary missed my update.")
    say(db_path, "m-week", "bob", "2025-06-06T18:01:00", "The weekly roll-up has my week wrong.")

    tick(db_path, Model(dispute(), dispute()), publisher, now=FRIDAY_EVENING)

    about = {reply["message_id"]: reply["content"] for reply in publisher.read_log()}
    assert "changed the summary" in about["m-day"]
    assert "changed the weekly roll-up" in about["m-week"]


def test_a_new_message_about_a_brief_is_left_to_the_project_agent(db_path, publisher):
    say(db_path, "m-brief", "alice", "2025-06-02T18:00:00", "The morning brief is wrong about the export.")
    model = Model()
    tick(db_path, model, publisher)

    assert model.asked == [] and publisher.read_log() == []
