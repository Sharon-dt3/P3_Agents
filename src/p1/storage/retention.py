"""Retention: delete message text once it is older than the agreed period.

Deleted, for messages posted before the cutoff: the message itself, its classification and its
classification points (the search index follows through the `messages_fts_ad` trigger). Also deleted:
cached model responses older than the cutoff, because they carry quotes from those messages.

Kept: digests, proposals, the write log, the audit trail, participation and nudge records. Those are
the system's own record of what it did and of what it posted. Digests and proposals do quote people,
so agree separately whether they need a limit of their own. Database backups (`*.bak.*`) are copies
of the whole database and are not touched here.

There is no default period. `P1_RETENTION_DAYS` must be set on purpose, because the right value is a
decision for whoever owns the client's data. Unset, nothing is deleted.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from p1.storage.db import DEFAULT_DB_PATH, get_connection

logger = logging.getLogger(__name__)

RETENTION_ENV = "P1_RETENTION_DAYS"
DEFAULT_CACHE_DIR = Path("data/cache/llm")

# Tables with one row (or more) per message, cleared before the messages themselves.
_PER_MESSAGE_TABLES = ("classification_points", "classifications")

_OLD_MESSAGE_IDS = "SELECT id FROM messages WHERE julianday(posted_at) < julianday(?)"


class RetentionConfigError(ValueError):
    """P1_RETENTION_DAYS is set to something that is not a positive whole number of days."""


@dataclass(frozen=True)
class RetentionResult:
    cutoff: str
    messages: int
    classifications: int
    classification_points: int
    cache_files: int
    dry_run: bool


def retention_days_from_env(environ: Mapping[str, str] | None = None) -> int | None:
    """The configured period in days, or None when retention is not configured."""
    raw = (os.environ if environ is None else environ).get(RETENTION_ENV, "").strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError as exc:
        raise RetentionConfigError(f"{RETENTION_ENV} must be a whole number of days, got {raw!r}") from exc
    if days < 1:
        raise RetentionConfigError(f"{RETENTION_ENV} must be at least 1 day, got {days}")
    return days


def purge_expired(
    retention_days: int,
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    cache_dir: str | Path | None = DEFAULT_CACHE_DIR,
    now: datetime | None = None,
    dry_run: bool = False,
) -> RetentionResult:
    """Delete (or, with dry_run, only count) everything past the cutoff. Safe to run repeatedly."""
    if retention_days < 1:
        raise RetentionConfigError("retention_days must be at least 1")
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = moment - timedelta(days=retention_days)
    # posted_at is ISO text with whatever offset Graph or a fixture used ("+05:30", "Z", none), and such
    # text does not sort by instant. Both sides go through julianday(), which reads the offset, so the
    # comparison is between real instants. A posted_at it cannot read gives NULL, which never matches:
    # an unreadable row is kept, not deleted.
    cutoff_text = cutoff.strftime("%Y-%m-%dT%H:%M:%S+00:00")

    counts = _purge_messages(db_path, cutoff_text, dry_run)
    cache_files = _purge_cache(cache_dir, cutoff, dry_run)

    result = RetentionResult(
        cutoff=cutoff_text, messages=counts["messages"], classifications=counts["classifications"],
        classification_points=counts["classification_points"], cache_files=cache_files, dry_run=dry_run,
    )
    logger.info(
        "[retention] %s cutoff %s: %d message(s), %d classification(s), %d point(s), %d cached response(s)",
        "would delete" if dry_run else "deleted", cutoff_text, result.messages, result.classifications,
        result.classification_points, result.cache_files,
    )
    return result


def _purge_messages(db_path: str | Path, cutoff_text: str, dry_run: bool) -> dict[str, int]:
    conn = get_connection(db_path)
    counts: dict[str, int] = {}
    try:
        for table in _PER_MESSAGE_TABLES:
            where = f"message_id IN ({_OLD_MESSAGE_IDS})"
            counts[table] = _count_or_delete(conn, table, where, cutoff_text, dry_run)
        counts["messages"] = _count_or_delete(
            conn, "messages", "julianday(posted_at) < julianday(?)", cutoff_text, dry_run,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return counts


def _count_or_delete(conn, table: str, where: str, cutoff_text: str, dry_run: bool) -> int:
    if dry_run:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", (cutoff_text,)).fetchone()[0]
    return conn.execute(f"DELETE FROM {table} WHERE {where}", (cutoff_text,)).rowcount


def _purge_cache(cache_dir: str | Path | None, cutoff: datetime, dry_run: bool) -> int:
    """Cached model responses last written before the cutoff. A response is never rewritten, so its age is
    the age of the messages it was made from (give or take a day)."""
    if cache_dir is None or not Path(cache_dir).is_dir():
        return 0
    limit = cutoff.timestamp()
    old = [path for path in Path(cache_dir).glob("*.json") if path.stat().st_mtime < limit]
    if not dry_run:
        for path in old:
            path.unlink(missing_ok=True)
    return len(old)
