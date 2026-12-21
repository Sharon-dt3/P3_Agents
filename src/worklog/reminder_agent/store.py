"""The agent's own record of what it judged: the one write path into reminder_judgements (the worklog database, written only by this agent)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from p1.storage.db import DEFAULT_DB_PATH, get_connection, run_migrations
from worklog.reminder_agent.judgement import Judgement


@dataclass(frozen=True)
class Costs:
    model: str
    prompt_version: str
    prompt_tokens: int
    completion_tokens: int
    cache_hit: bool


class JudgementStore:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        run_migrations(db_path)
        self._db_path = db_path

    def record(self, judgement: Judgement, *, now: datetime, costs: Costs) -> bool:
        """Write the judgement unless this person's day was already judged. Returns whether it was written."""
        conn = get_connection(self._db_path)
        try:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO reminder_judgements (
                    project_id, person_key, day, judged_at, recorded_minutes, expected_minutes, action, urgency, wording, evidence,
                    confidence, why, note, model, prompt_version, prompt_tokens, completion_tokens, cache_hit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    judgement.project_id, judgement.person_key, judgement.day, now.isoformat(), judgement.recorded_minutes,
                    judgement.expected_minutes, judgement.action, judgement.urgency, judgement.wording,
                    json.dumps([{"fact_id": e.fact_id, "quote": e.quote} for e in judgement.evidence]), judgement.confidence,
                    judgement.why, judgement.note, costs.model, costs.prompt_version, costs.prompt_tokens, costs.completion_tokens,
                    int(costs.cache_hit),
                ),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()

    def already_judged(self, project_id: str, person_key: str, day: date) -> bool:
        conn = get_connection(self._db_path)
        try:
            return conn.execute(
                "SELECT 1 FROM reminder_judgements WHERE project_id = ? AND person_key = ? AND day = ?",
                (project_id, person_key, day.isoformat()),
            ).fetchone() is not None
        finally:
            conn.close()

    def last_reminders(self, project_id: str, before: date) -> dict[str, date]:
        """For each person, the latest day before `before` on which a reminder was judged due."""
        conn = get_connection(self._db_path)
        try:
            rows = conn.execute(
                "SELECT person_key, MAX(day) FROM reminder_judgements WHERE project_id = ? AND action = 'remind' AND day < ? GROUP BY person_key",
                (project_id, before.isoformat()),
            ).fetchall()
        finally:
            conn.close()
        return {str(key): date.fromisoformat(str(day)) for key, day in rows}

    def looks_since(self, since: datetime) -> int:
        """How many looks were made at or after `since` (the model calls the day's cap counts)."""
        conn = get_connection(self._db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM reminder_judgements WHERE judged_at >= ?", (since.isoformat(),)).fetchone()[0])
        finally:
            conn.close()
