"""Which messages might be a challenge to a posted summary, and to which one. No model here.

A message is looked at when a person wrote it and it is one of:

- a reply under a posted summary;
- a reply in a thread where the agent has already answered a challenge;
- a new message posted after a summary: it is about the latest daily one at the time it was posted, or the latest
  weekly roll-up when it speaks of the week's report.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from spine.config.calendar import parse_instant

from p1.reporting.blocker_followup import plain_text
from p1.storage.challenges_repo import PENDING, ChallengeStore
from p1.storage.db import get_connection

LOOK_BACK = timedelta(hours=72)  # long enough for a weekend the machine slept through, not for old history
_TITLE = re.compile(r"— Daily Summary \((\d{4}-\d{2}-\d{2})\)")
_WEEKLY_TITLE = re.compile(r"— Weekly Roll-up \((\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})\)")
_ABOUT_BRIEF = re.compile(r"\b(?:brief|end[- ]of[- ]day)\b", re.IGNORECASE)  # the project agent's report, not this one's
_ABOUT_WEEKLY = re.compile(r"\b(?:weekly|roll[- ]?up)\b", re.IGNORECASE)
_TITLE_WITHIN = 200  # characters: a summary's title is its first line


@dataclass(frozen=True)
class Message:
    id: str
    channel_id: str
    author_id: str | None
    posted_at: str
    thread_root_id: str | None
    body: str
    permalink: str
    is_bot: bool

    @property
    def at(self) -> datetime:
        return parse_instant(self.posted_at)

    @property
    def text(self) -> str:
        return plain_text(self.body)


@dataclass(frozen=True)
class Summary:
    message: Message
    day: date  # the day it is for; a weekly roll-up's last day
    first: date | None = None  # a weekly roll-up's first day

    @property
    def weekly(self) -> bool:
        return self.first is not None

    @property
    def first_day(self) -> date:
        return self.first or self.day

    @property
    def kind(self) -> str:
        return "weekly" if self.weekly else "daily"


@dataclass(frozen=True)
class Candidate:
    message: Message
    summary: Summary
    under_summary: bool  # a reply in the summary's thread, or in one the agent answered: it is about the summary

    @property
    def reply_to_id(self) -> str:
        return self.message.thread_root_id or self.message.id


def load_messages(db_path: str | Path, *, channel_id: str | None = None) -> list[Message]:
    """Every message still on file, oldest first; one channel's, or every channel this agent reads."""
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT id, channel_id, author_id, posted_at, thread_root_id, body_raw, permalink, is_bot "
            "FROM messages WHERE is_deleted = 0 AND is_system = 0 AND (:channel IS NULL OR channel_id = :channel)",
            {"channel": channel_id},
        ).fetchall()
    finally:
        conn.close()
    found = [
        Message(
            row["id"], row["channel_id"], row["author_id"], row["posted_at"], row["thread_root_id"],
            row["body_raw"] or "", row["permalink"] or "", bool(row["is_bot"]),
        )
        for row in rows
    ]
    return sorted(found, key=lambda message: (message.at, message.id))


def published_days(db_path: str | Path, channel_id: str, kind: str = "daily") -> set[str]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT date FROM digests WHERE channel_id = ? AND type = ? AND published_at IS NOT NULL",
            (channel_id, kind),
        ).fetchall()
    finally:
        conn.close()
    return {row["date"] for row in rows}


def find_summaries(messages: list[Message], published: set[str], weekly: set[str] = frozenset()) -> list[Summary]:
    """This agent's posted daily summaries and weekly roll-ups among the channel's messages: a top-level bot post
    with the report's title, for a day the agent's own record says it published (`weekly`: a roll-up's last day)."""
    found = []
    for message in messages:
        if not message.is_bot or message.thread_root_id is not None:
            continue
        title = _TITLE.search(message.text[:_TITLE_WITHIN])
        if title and title.group(1) in published:
            found.append(Summary(message, date.fromisoformat(title.group(1))))
        week = _WEEKLY_TITLE.search(message.text[:_TITLE_WITHIN])
        if week and week.group(2) in weekly:
            found.append(Summary(message, date.fromisoformat(week.group(2)), date.fromisoformat(week.group(1))))
    return found


def find_candidates(
    messages: list[Message], summaries: list[Summary], channel_id: str, db_path: str | Path, now: datetime,
) -> list[Candidate]:
    """Messages not yet dealt with that could be a challenge, oldest first."""
    store = ChallengeStore(db_path)
    by_id = {summary.message.id: summary for summary in summaries}
    answered = store.answered_threads(channel_id)
    candidates = []
    for message in messages:
        if message.is_bot or message.author_id is None or now - message.at > LOOK_BACK:
            continue
        root = message.thread_root_id
        under = root is not None and (root in by_id or root in answered)
        if under:
            summary = by_id.get(root) or by_id.get(answered[root])
        elif root is None and not _ABOUT_BRIEF.search(message.text):
            # a new message is about the daily summary unless it speaks of the weekly one
            wanted = bool(_ABOUT_WEEKLY.search(message.text))
            earlier = [s for s in summaries if s.message.at < message.at and s.weekly == wanted]
            summary = earlier[-1] if earlier else None
        else:
            summary = None  # a reply in some other conversation
        if summary is None or summary.message.at >= message.at:
            continue
        known = store.get(message.id)
        if known is not None and known.outcome != PENDING:
            continue
        candidates.append(Candidate(message, summary, under))
    return candidates
