"""The period message text is kept for, as a person set it (in DEB), and who set it.

The setting lives in the `audit` table: every change is one `retention.set` row, so the history of who
changed the period, to what, and when, is kept and nothing needs a new table. The current setting is the
newest row. With no row at all, the period falls back to the P1_RETENTION_DAYS environment variable (see
retention.py), and with neither nothing is deleted.

A period shorter than MIN_RETENTION_DAYS is refused: the weekly roll-up compares this week with the weeks
before it, and needs this week's own messages too.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from p1.storage.db import DEFAULT_DB_PATH, get_connection
from p1.storage.retention import RetentionConfigError, retention_days_from_env

ACTION = "retention.set"
ENTITY = "retention"
MIN_RETENTION_DAYS = 35
MAX_RETENTION_DAYS = 3650


@dataclass(frozen=True)
class RetentionSetting:
    days: int | None
    """How many days are kept; None means a person turned deletion off."""
    set_by: str
    set_at: str


def validate_days(days: int | None) -> None:
    """Raises RetentionConfigError, saying why in a sentence, for a period that cannot be used."""
    if days is None:
        return
    if not MIN_RETENTION_DAYS <= days <= MAX_RETENTION_DAYS:
        raise RetentionConfigError(
            f"Keep messages for between {MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS} days "
            f"(shorter would leave the weekly roll-up without the weeks it compares), or turn it off."
        )


def current_setting(db_path: str | Path = DEFAULT_DB_PATH) -> RetentionSetting | None:
    """The newest person-made setting, or None when nobody has set one."""
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT actor, details, created_at FROM audit WHERE action = ? ORDER BY id DESC LIMIT 1", (ACTION,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return RetentionSetting(json.loads(row["details"])["days"], row["actor"], row["created_at"])


def save_setting(days: int | None, set_by: str, db_path: str | Path = DEFAULT_DB_PATH) -> None:
    """Record a new setting. Raises RetentionConfigError for a period that is not allowed."""
    validate_days(days)
    conn = get_connection(db_path)
    try:
        conn.execute(
            "INSERT INTO audit (actor, action, entity_type, entity_id, details) VALUES (?, ?, ?, ?, ?)",
            (set_by, ACTION, ENTITY, ENTITY, json.dumps({"days": days})),
        )
        conn.commit()
    finally:
        conn.close()


def effective_days(db_path: str | Path = DEFAULT_DB_PATH, environ: Mapping[str, str] | None = None) -> int | None:
    """The period in force: a person's setting when there is one, else P1_RETENTION_DAYS, else None."""
    setting = current_setting(db_path)
    if setting is not None:
        return setting.days
    return retention_days_from_env(environ)
