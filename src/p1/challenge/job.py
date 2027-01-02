"""One pass over a channel: answer the challenges to its posted summaries.

Run right after a poll has read the latest messages. For each message that might be a challenge: ask the model
once, check what it says, correct the summary if the messages show it was wrong, and reply in the same thread.
The reply is sent like every other post (proposal, write guard, kill switch) with no person approving it.

Off unless ``P1_ANSWER_CHALLENGES=1``, because the Teams flow needs a "reply in a thread" branch first. It never
raises: whatever fails is tried again on the next pass, a few times.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from spine.approval.kill_switch import kill_switch_pressed
from spine.approval.write_guard import guarded_send

from p1.approval.proposals import APPLIED, ProposalStore
from p1.approval.proposals import PENDING as PROPOSAL_PENDING
from p1.challenge.decide import SECTION_NAMES, Decision, Facts, decide
from p1.challenge.find import (
    Candidate,
    Message,
    Summary,
    find_candidates,
    find_summaries,
    load_messages,
    published_days,
)
from p1.challenge.judge import OTHER, Judgement, Question, judge
from p1.config.schema import ChannelConfig
from p1.detection.pipeline import apply_corrections
from p1.publishing.daily_job import AUTO_APPROVE_APPROVER_ID
from p1.reporting.daily_summary import generate_and_persist_daily_summary
from p1.reporting.facts import inert_markdown
from p1.reporting.weekly_summary import generate_and_persist_weekly_rollup
from p1.storage.challenges_repo import (
    CORRECTED,
    EXPLAINED,
    FAILED,
    IGNORED,
    OVER_LIMIT,
    UNCHANGED,
    Challenge,
    ChallengeStore,
)
from p1.storage.db import get_connection
from p1.storage.digests_repo import DigestStore
from p1.storage.members_repo import resolve_display_name

ENV_SWITCH = "P1_ANSWER_CHALLENGES"
# What DEB's History lists each answer as: a person's challenge that did or did not change the summary, or a question.
# Only these are rejections of a summary; nothing the agent re-reads by itself is ever recorded as one.
PROPOSAL_TYPES = {CORRECTED: "challenge_corrected", UNCHANGED: "challenge_unchanged", EXPLAINED: "challenge_question"}
MAX_ANSWERS_PER_PERSON = 3  # for one summary: a person and the agent can not go round for ever
MAX_JUDGE_ATTEMPTS = 5
MAX_SEND_ATTEMPTS = 24  # two hours of five-minute passes
_MAX_EVIDENCE = 120
_THREAD_LINES = 10


def enabled(env=None) -> bool:
    return (os.environ if env is None else env).get(ENV_SWITCH, "") == "1"


def run_challenge_tick(
    *,
    channel_id: str,
    gateway,
    publisher,
    db_path: str | Path,
    live_config: Callable[[], ChannelConfig],
    log: Callable[[str], None] = print,
    now: datetime | None = None,
    env=None,
) -> None:
    if not enabled(env) or kill_switch_pressed():  # held, not lost: the messages are still there afterwards
        return
    try:
        _Pass(channel_id, gateway, publisher, db_path, live_config(), log, now or datetime.now(timezone.utc)).run()
    except Exception as exc:  # noqa: BLE001 -- must never stop the poll that called it
        log(f"[challenge] FAILED -- {type(exc).__name__}: {exc}")


class _Pass:
    def __init__(self, channel_id, gateway, publisher, db_path, config, log, now):
        self.channel_id, self.gateway, self.publisher = channel_id, gateway, publisher
        self.db_path, self.config, self.log, self.now = db_path, config, log, now
        self.store = ChallengeStore(db_path)

    def run(self) -> None:
        self.send_waiting()  # an answer that did not get out last time
        messages = load_messages(self.db_path, channel_id=self.channel_id)
        summaries = find_summaries(
            messages, published_days(self.db_path, self.channel_id),
            published_days(self.db_path, self.channel_id, "weekly"),
        )
        if not summaries:
            return
        for candidate in find_candidates(messages, summaries, self.channel_id, self.db_path, self.now):
            try:
                self.handle(candidate, messages)
            except Exception as exc:  # noqa: BLE001 -- one message must not stop the others
                self.log(f"[challenge] could not check message {candidate.message.id} -- {type(exc).__name__}: {exc}")
        self.send_waiting()

    # -- one message -----------------------------------------------------

    def handle(self, candidate: Candidate, messages: list[Message]) -> None:
        message, summary = candidate.message, candidate.summary
        record = self.store.get(message.id) or Challenge(
            message_id=message.id, channel_id=self.channel_id, author_id=message.author_id,
            posted_at=message.posted_at, summary_date=summary.day.isoformat(),
            summary_message_id=summary.message.id, reply_to_id=candidate.reply_to_id,
        )
        given = self.store.answers_given(self.channel_id, message.author_id, summary.message.id)
        if given >= MAX_ANSWERS_PER_PERSON:
            self.store.save(replace(record, outcome=OVER_LIMIT))
            return
        if record.attempts >= MAX_JUDGE_ATTEMPTS:
            self.store.save(replace(record, outcome=FAILED))
            self.log(f"[challenge] gave up on message {message.id} after {record.attempts} attempts")
            return
        record = replace(record, attempts=record.attempts + 1)
        self.store.save(record)  # counted before the model is asked, so a failure is not tried for ever

        digest = DigestStore(self.db_path).get_by_idempotency_key(f"{self.channel_id}:{record.summary_date}:{summary.kind}")
        summary_text = (digest or {}).get("content") or summary.message.text
        labels = self.labels()
        judgement = judge(self.gateway, self.question(candidate, messages, summary_text, labels))

        if not _wants_an_answer(judgement):
            self.store.save(replace(record, outcome=IGNORED, attempts=0))
            return

        decision = decide(judgement, self.facts(candidate, summary_text, labels))
        # A challenge or a question put to the agent is not that person's update.
        corrections = dict(decision.corrections)
        if message.id not in {item.message.id for item in judgement.evidence}:
            corrections[message.id] = None
        for message_id, label in corrections.items():
            self.store.correct(message_id, label, message.id)
        apply_corrections(corrections, self.db_path)

        answer = decision.answer
        if decision.outcome == CORRECTED:
            answer = f"{answer}\n\n{self.corrected_summary(candidate, decision)}"
        self.store.save(replace(record, outcome=decision.outcome, reason=decision.reason, answer=answer, attempts=0))
        self.log(f"[challenge] message {message.id}: {decision.outcome} ({decision.reason})")

    def corrected_summary(self, candidate: Candidate, decision: Decision) -> str:
        weekly = candidate.summary.weekly
        write = generate_and_persist_weekly_rollup if weekly else generate_and_persist_daily_summary
        result = write(self.channel_id, candidate.summary.day, self.config, self.gateway, db_path=self.db_path)
        # The writing step can leave a line out. What was just promised as added is then stated underneath.
        # A roll-up counts updates without listing them, so there is nothing to add underneath it.
        missing = [] if weekly else [item for item in decision.added if item.message.permalink not in result.content]
        added = "".join(
            f"\n- {SECTION_NAMES[item.belongs_in]}: **{self.name_of(item.message.author_id)}:** "
            f"{inert_markdown(item.quote)} ([source]({item.message.permalink}))"
            for item in missing
        )
        corrected = f"Here is the corrected {report_name(candidate.summary)}.\n\n{result.content}"
        return f"{corrected}\n\nAlso added:{added}" if added else corrected

    # -- what the model and the decision are given ------------------------

    def name_of(self, member_id: str | None) -> str:
        return resolve_display_name(member_id, db_path=self.db_path) if member_id else "someone"

    def channel_name(self, channel_id: str) -> str:
        rows = self.query("SELECT display_name FROM channels WHERE id = ?", (channel_id,))
        return rows[0]["display_name"] if rows else "another channel"

    def query(self, sql: str, parameters: tuple = ()) -> list:
        conn = get_connection(self.db_path)
        try:
            return conn.execute(sql, parameters).fetchall()
        finally:
            conn.close()

    def labels(self) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for table in ("classifications", "classification_points"):
            for row in self.query(f"SELECT message_id, label FROM {table}"):
                found.setdefault(row["message_id"], set()).add(row["label"])
        return found

    def local(self, moment: datetime) -> datetime:
        return moment.astimezone(ZoneInfo(self.config.timezone))

    def question(self, candidate, messages, summary_text, labels) -> Question:
        message, summary = candidate.message, candidate.summary
        day, first = summary.day, summary.first_day
        here = [
            m for m in messages
            if not m.is_bot and m.author_id and (first <= self.local(m.at).date() <= day or m.at > summary.message.at)
        ]
        elsewhere = [
            m for m in load_messages(self.db_path)
            if m.channel_id != self.channel_id and m.author_id == message.author_id and self.local(m.at).date() >= first
        ]
        chosen = sorted(here + elsewhere, key=lambda m: (m.at, m.id))[-_MAX_EVIDENCE:]
        if all(m.id != message.id for m in chosen):
            chosen.append(message)
        root = message.thread_root_id
        thread = [
            m for m in messages
            if root and (m.thread_root_id == root or m.id == root) and m.at < message.at and m.id != summary.message.id
        ][-_THREAD_LINES:]
        return Question(
            summary_day=(
                f"{first:%d %b} to {day:%d %b %Y} (the weekly roll-up)" if summary.weekly else day.strftime("%d %b %Y")
            ),
            summary_time=self.local(summary.message.at).strftime("%H:%M"),
            summary_text=summary_text,
            evidence=tuple((m, self.heading(m, candidate, summary_text, labels)) for m in chosen),
            thread=tuple(
                f"{'The agent' if m.is_bot else self.name_of(m.author_id)}: {m.text}" for m in thread
            ),
            arrived="a reply under the summary" if candidate.under_summary else "a new message in the channel",
            author=self.name_of(message.author_id),
            message_text=message.text,
            under_summary=candidate.under_summary,
            message_id=message.id,
        )

    def heading(self, m: Message, candidate: Candidate, summary_text: str, labels) -> str:
        where = "this channel" if m.channel_id == self.channel_id else f"another channel, {self.channel_name(m.channel_id)}"
        counted = ", ".join(sorted(labels.get(m.id, set()))) or "ordinary chat"
        listed = "listed in the summary" if m.permalink and m.permalink in summary_text else "not in the summary"
        timing = "after the summary was posted" if m.at > candidate.summary.message.at else "before the summary was posted"
        own = " (THE MESSAGE itself)" if m.id == candidate.message.id else ""
        return (
            f"{self.name_of(m.author_id)}, {self.local(m.at).strftime('%d %b %H:%M')}, {where}, {timing}, "
            f"{listed} (read as {counted}){own}"
        )

    def facts(self, candidate: Candidate, summary_text: str, labels) -> Facts:
        return Facts(
            author_id=candidate.message.author_id,
            channel_id=self.channel_id,
            summary_day=candidate.summary.day,
            first_day=candidate.summary.first,
            report=report_name(candidate.summary),
            summary_at=candidate.summary.message.at,
            now=self.now,
            timezone=self.config.timezone,
            roster=frozenset(self.config.roster),
            summary_text=summary_text,
            listed_labels=labels,
            name_of=self.name_of,
            channel_name=self.channel_name,
        )

    # -- posting ---------------------------------------------------------

    def send_waiting(self) -> None:
        for record in self.store.unsent(self.channel_id):
            if record.attempts >= MAX_SEND_ATTEMPTS:
                self.store.save(replace(record, outcome=FAILED))
                self.log(f"[challenge] gave up posting the answer to message {record.message_id}")
                continue
            try:
                self.send(record)
            except Exception as exc:  # noqa: BLE001 -- left waiting, tried again on the next pass
                self.store.save(replace(record, attempts=record.attempts + 1))
                self.log(f"[challenge] answer not posted yet -- {type(exc).__name__}: {exc}")

    def send(self, record: Challenge) -> None:
        proposals = ProposalStore(self.db_path)
        payload = {
            "target_channel": self.channel_id, "reply_to": record.reply_to_id, "content": record.answer,
            "outcome": record.outcome, "summary_date": record.summary_date,
        }
        proposal = proposals.create(
            type=PROPOSAL_TYPES[record.outcome], payload=payload, original_model_output=payload,
            source_refs=[record.message_id], idempotency_key=f"{self.channel_id}:{record.message_id}:challenge_reply",
        )
        if proposal.status == PROPOSAL_PENDING:
            proposal = proposals.approve(proposal.id, approver_id=AUTO_APPROVE_APPROVER_ID)
        if proposal.status != APPLIED:
            guarded_send(
                proposal.id,
                action_type="channel_reply",
                target=self.channel_id,
                send_fn=lambda: self.publisher.reply_to_channel_message(
                    self.channel_id, record.reply_to_id, record.answer,
                ),
                store=proposals,
                db_path=self.db_path,
            )
        self.store.mark_answered(record.message_id)


def report_name(summary: Summary) -> str:
    return "weekly roll-up" if summary.weekly else "summary"


def _wants_an_answer(judgement: Judgement) -> bool:
    """Anything about the summary gets one. The judge calls a new message in the channel "other" unless its own words are
    about the summary, so ordinary questions and updates there are left alone."""
    return judgement.kind != OTHER