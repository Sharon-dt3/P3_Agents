"""What the agent is shown about one open blocker: the blocker, what came after it, who is in the channel and how it has behaved.

Everything here is read from P1's own database. People are shown as ids, never as names, so a name cannot
end up in a model call or in a draft (the draft carries {person} where a name goes).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median

from p1.reporting.blocker_followup import plain_text
from p1.storage.db import get_connection

LOOKBACK_DAYS = 3
"""Only blockers raised this recently are looked at."""
LATER_MESSAGES = 25
"""The most later messages shown for one blocker."""
HISTORY_DAYS = 14
TEXT_LIMIT = 600
EARLIER_BLOCKERS = 8


@dataclass(frozen=True)
class Said:
    message_id: str
    author_id: str
    posted_at: datetime
    text: str


@dataclass(frozen=True)
class History:
    nudges_sent: int
    escalations_sent: int
    earlier_blockers: int
    median_hours_to_first_reply: float | None


@dataclass(frozen=True)
class Situation:
    channel_id: str
    blocker: Said
    later: tuple[Said, ...]
    people: dict[str, str]
    """person_id -> role (channel owner, or member)."""
    history: History

    def said(self) -> dict[str, Said]:
        return {self.blocker.message_id: self.blocker, **{m.message_id: m for m in self.later}}


def moment(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _said(row) -> Said:
    return Said(str(row[0]), str(row[1]), moment(row[2]), plain_text(row[3] or "")[:TEXT_LIMIT])


HUMAN = "m.is_bot = 0 AND m.is_system = 0 AND m.is_deleted = 0 AND m.author_id IS NOT NULL"


def open_blockers(db_path, channel_id: str, now: datetime) -> list[Said]:
    """The blockers raised in the last LOOKBACK_DAYS days, oldest first."""
    since = (now - timedelta(days=LOOKBACK_DAYS)).isoformat()
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT m.id, m.author_id, m.posted_at, m.body_raw FROM messages m "
            f"JOIN classifications c ON c.message_id = m.id "
            f"WHERE m.channel_id = ? AND c.label = 'blocker' AND {HUMAN} AND m.posted_at >= ? ORDER BY m.posted_at",
            (channel_id, since),
        ).fetchall()
    finally:
        conn.close()
    return [_said(r) for r in rows]


def situation_for(db_path, channel_id: str, blocker: Said, now: datetime) -> Situation:
    conn = get_connection(db_path)
    try:
        later = conn.execute(
            f"SELECT m.id, m.author_id, m.posted_at, m.body_raw FROM messages m "
            f"WHERE m.channel_id = ? AND {HUMAN} AND m.posted_at > ? AND m.id != ? ORDER BY m.posted_at LIMIT ?",
            (channel_id, blocker.posted_at.isoformat(), blocker.message_id, LATER_MESSAGES),
        ).fetchall()
        people = _people(conn, channel_id)
        history = _history(conn, channel_id, blocker, now)
    finally:
        conn.close()
    said = tuple(_said(r) for r in later)
    for person in {blocker.author_id, *(m.author_id for m in said)}:
        people.setdefault(person, "member")
    return Situation(channel_id, blocker, said, people, history)


def _people(conn, channel_id: str) -> dict[str, str]:
    row = conn.execute("SELECT roster, channel_owner_id FROM channel_config WHERE channel_id = ?", (channel_id,)).fetchone()
    if row is None:
        return {}
    people = {str(member): "member" for member in json.loads(row[0] or "[]")}
    people[str(row[1])] = "channel owner"
    return people


def _history(conn, channel_id: str, blocker: Said, now: datetime) -> History:
    since = (now - timedelta(days=HISTORY_DAYS)).date().isoformat()
    nudges = conn.execute("SELECT COUNT(*) FROM nudges WHERE channel_id = ? AND date >= ? AND sent_at IS NOT NULL", (channel_id, since)).fetchone()[0]
    escalations = conn.execute(
        "SELECT COUNT(*) FROM escalations WHERE channel_id = ? AND date >= ? AND sent_at IS NOT NULL", (channel_id, since)
    ).fetchone()[0]
    earlier = conn.execute(
        f"SELECT m.id, m.author_id, m.posted_at FROM messages m JOIN classifications c ON c.message_id = m.id "
        f"WHERE m.channel_id = ? AND c.label = 'blocker' AND {HUMAN} AND m.posted_at < ? ORDER BY m.posted_at DESC LIMIT ?",
        (channel_id, blocker.posted_at.isoformat(), EARLIER_BLOCKERS),
    ).fetchall()
    waits = []
    for message_id, author, posted in earlier:
        reply = conn.execute(
            f"SELECT MIN(m.posted_at) FROM messages m WHERE m.channel_id = ? AND {HUMAN} AND m.author_id != ? AND m.posted_at > ?",
            (channel_id, author, posted),
        ).fetchone()[0]
        if reply is not None:
            waits.append((moment(reply) - moment(posted)).total_seconds() / 3600)
    return History(int(nudges), int(escalations), len(earlier), round(median(waits), 1) if waits else None)
