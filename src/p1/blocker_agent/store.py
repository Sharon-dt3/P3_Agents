"""The agent's own record of what it judged: the one write path into blocker_judgements (P1's database, written only by P1)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from p1.blocker_agent.judgement import Judgement
from p1.storage.db import DEFAULT_DB_PATH, get_connection


@dataclass(frozen=True)
class Costs:
    model: str
    prompt_version: str
    prompt_tokens: int
    completion_tokens: int
    cache_hit: bool


@dataclass(frozen=True)
class LastLook:
    judged_at: str
    later_seen: int
    status: str


class JudgementStore:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self._db_path = db_path

    def record(self, judgement: Judgement, *, now: datetime, later_seen: int, costs: Costs) -> None:
        conn = get_connection(self._db_path)
        try:
            conn.execute(
                """
                INSERT INTO blocker_judgements (
                    channel_id, message_id, judged_at, later_seen, status, answered_by, action, who_member_id, urgency,
                    wording, evidence, confidence, why, note, model, prompt_version, prompt_tokens, completion_tokens, cache_hit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    judgement.channel_id, judgement.message_id, now.isoformat(), later_seen, judgement.status, judgement.answered_by,
                    judgement.action, judgement.who, judgement.urgency, judgement.wording,
                    json.dumps([{"message_id": e.message_id, "quote": e.quote} for e in judgement.evidence]),
                    judgement.confidence, judgement.why, judgement.note, costs.model, costs.prompt_version,
                    costs.prompt_tokens, costs.completion_tokens, int(costs.cache_hit),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def mark_sent(self, channel_id: str, message_id: str, *, sent_at: datetime, sent_to: str, proposal_id: str) -> None:
        """Say on the newest look at this blocker that the agent acted on it, and how."""
        conn = get_connection(self._db_path)
        try:
            conn.execute(
                "UPDATE blocker_judgements SET sent_at = ?, sent_to = ?, proposal_id = ? WHERE id = ("
                "SELECT MAX(id) FROM blocker_judgements WHERE channel_id = ? AND message_id = ?)",
                (sent_at.isoformat(), sent_to, proposal_id, channel_id, message_id),
            )
            conn.commit()
        finally:
            conn.close()

    def sent_on(self, channel_id: str, day_start: datetime) -> int:
        """How many messages the agent has sent in this channel since `day_start`."""
        conn = get_connection(self._db_path)
        try:
            return int(conn.execute(
                "SELECT COUNT(*) FROM blocker_judgements WHERE channel_id = ? AND sent_at >= ?",
                (channel_id, day_start.isoformat()),
            ).fetchone()[0])
        finally:
            conn.close()

    def person_sent_on(self, sent_to: str, day_start: datetime) -> int:
        """How many messages the agent has sent to one person, in any channel, since `day_start`."""
        conn = get_connection(self._db_path)
        try:
            return int(conn.execute(
                "SELECT COUNT(*) FROM blocker_judgements WHERE sent_to = ? AND sent_at >= ?", (sent_to, day_start.isoformat()),
            ).fetchone()[0])
        finally:
            conn.close()

    def sent_for(self, channel_id: str, message_id: str, action: str) -> bool:
        """Whether this kind of message was already sent about this blocker."""
        conn = get_connection(self._db_path)
        try:
            return conn.execute(
                "SELECT 1 FROM blocker_judgements WHERE channel_id = ? AND message_id = ? AND action = ? AND sent_at IS NOT NULL LIMIT 1",
                (channel_id, message_id, action),
            ).fetchone() is not None
        finally:
            conn.close()

    def last_look(self, channel_id: str, message_id: str) -> LastLook | None:
        conn = get_connection(self._db_path)
        try:
            row = conn.execute(
                "SELECT judged_at, later_seen, status FROM blocker_judgements WHERE channel_id = ? AND message_id = ? ORDER BY id DESC LIMIT 1",
                (channel_id, message_id),
            ).fetchone()
        finally:
            conn.close()
        return None if row is None else LastLook(str(row[0]), int(row[1]), str(row[2]))

    def looks_since(self, since: datetime) -> int:
        """How many looks were made at or after `since` (the model calls the day's cap counts)."""
        conn = get_connection(self._db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM blocker_judgements WHERE judged_at >= ?", (since.isoformat(),)).fetchone()[0])
        finally:
            conn.close()
