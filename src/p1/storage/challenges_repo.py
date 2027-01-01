"""The record of challenges to posted summaries, and of the corrections they led to."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from p1.storage.db import DEFAULT_DB_PATH, get_connection

PENDING = "pending"  # being worked on: it is tried again on the next tick
IGNORED = "ignored"  # ordinary chat: no answer
CORRECTED = "corrected"
UNCHANGED = "unchanged"
EXPLAINED = "explained"  # a question about the summary, answered: not a rejection
OVER_LIMIT = "over_limit"
FAILED = "failed"

ANSWERED_OUTCOMES = (CORRECTED, UNCHANGED, EXPLAINED)


@dataclass(frozen=True)
class Challenge:
    message_id: str
    channel_id: str
    author_id: str | None
    posted_at: str
    summary_date: str
    summary_message_id: str
    reply_to_id: str
    outcome: str = PENDING
    reason: str | None = None
    answer: str | None = None
    attempts: int = 0
    answered_at: str | None = None


_COLUMNS = (
    "message_id, channel_id, author_id, posted_at, summary_date, summary_message_id, reply_to_id, "
    "outcome, reason, answer, attempts, answered_at"
)


class ChallengeStore:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH):
        self._db_path = db_path

    def _rows(self, sql: str, parameters: tuple = ()) -> list:
        conn = get_connection(self._db_path)
        try:
            return conn.execute(sql, parameters).fetchall()
        finally:
            conn.close()

    def _write(self, sql: str, parameters) -> None:
        conn = get_connection(self._db_path)
        try:
            conn.execute(sql, parameters)
            conn.commit()
        finally:
            conn.close()

    def get(self, message_id: str) -> Challenge | None:
        rows = self._rows(f"SELECT {_COLUMNS} FROM summary_challenges WHERE message_id = ?", (message_id,))
        return Challenge(**dict(rows[0])) if rows else None

    def save(self, challenge: Challenge) -> None:
        values = {name.strip(): getattr(challenge, name.strip()) for name in _COLUMNS.split(",")}
        names = ", ".join(values)
        slots = ", ".join(f":{name}" for name in values)
        updates = ", ".join(f"{name} = excluded.{name}" for name in values if name != "message_id")
        self._write(
            f"INSERT INTO summary_challenges ({names}) VALUES ({slots}) "
            f"ON CONFLICT(message_id) DO UPDATE SET {updates}",
            values,
        )

    def unsent(self, channel_id: str) -> list[Challenge]:
        """Answers written but not yet posted, oldest first."""
        marks = ", ".join("?" for _ in ANSWERED_OUTCOMES)
        rows = self._rows(
            f"SELECT {_COLUMNS} FROM summary_challenges WHERE channel_id = ? AND outcome IN ({marks}) "
            "AND answered_at IS NULL ORDER BY posted_at, message_id",
            (channel_id, *ANSWERED_OUTCOMES),
        )
        return [Challenge(**dict(row)) for row in rows]

    def mark_answered(self, message_id: str) -> None:
        self._write(
            "UPDATE summary_challenges SET answered_at = ? WHERE message_id = ?",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), message_id),
        )

    def answers_given(self, channel_id: str, author_id: str, summary_message_id: str) -> int:
        marks = ", ".join("?" for _ in ANSWERED_OUTCOMES)
        rows = self._rows(
            f"SELECT COUNT(*) FROM summary_challenges WHERE channel_id = ? AND author_id = ? "
            f"AND summary_message_id = ? AND outcome IN ({marks})",
            (channel_id, author_id, summary_message_id, *ANSWERED_OUTCOMES),
        )
        return rows[0][0]

    def answered_threads(self, channel_id: str) -> dict[str, str]:
        """{thread the agent has answered in: the summary that thread is about}."""
        marks = ", ".join("?" for _ in ANSWERED_OUTCOMES)
        rows = self._rows(
            f"SELECT reply_to_id, summary_message_id FROM summary_challenges WHERE channel_id = ? "
            f"AND outcome IN ({marks}) ORDER BY posted_at",
            (channel_id, *ANSWERED_OUTCOMES),
        )
        return {row["reply_to_id"]: row["summary_message_id"] for row in rows}

    def correct(self, message_id: str, label: str | None, challenge_message_id: str) -> None:
        self._write(
            "INSERT INTO summary_corrections (message_id, label, challenge_message_id) VALUES (?, ?, ?) "
            "ON CONFLICT(message_id) DO UPDATE SET label = excluded.label, "
            "challenge_message_id = excluded.challenge_message_id",
            (message_id, label, challenge_message_id),
        )

    def corrections(self) -> dict[str, str | None]:
        """message id -> the section it now belongs to, or None when it belongs to none."""
        return {row["message_id"]: row["label"] for row in self._rows("SELECT message_id, label FROM summary_corrections")}
