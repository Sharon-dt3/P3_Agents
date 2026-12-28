"""
Sync state store (CHN-05): persists each channel's delta token between
ingestion runs, so an incremental sync can resume where the last one
left off.
"""

from __future__ import annotations

from pathlib import Path

from p1.storage.db import DEFAULT_DB_PATH, get_connection


class SyncStateStore:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH):
        self._db_path = db_path

    def get_delta_token(self, channel_id: str) -> str | None:
        conn = get_connection(self._db_path)
        try:
            row = conn.execute(
                "SELECT delta_token FROM sync_state WHERE channel_id = ?", (channel_id,)
            ).fetchone()
        finally:
            conn.close()
        return row["delta_token"] if row else None

    def save_delta_token(self, channel_id: str, delta_token: str) -> None:
        conn = get_connection(self._db_path)
        try:
            conn.execute(
                """
                INSERT INTO sync_state (channel_id, delta_token, last_synced_at)
                VALUES (:channel_id, :delta_token, datetime('now'))
                ON CONFLICT(channel_id) DO UPDATE SET
                    delta_token = excluded.delta_token,
                    last_synced_at = excluded.last_synced_at
                """,
                {"channel_id": channel_id, "delta_token": delta_token},
            )
            conn.commit()
        finally:
            conn.close()

    def clear_delta_token(self, channel_id: str) -> None:
        """Used on DeltaTokenExpiredError -- forces the next sync to start
        from scratch (delta_token=None)."""
        conn = get_connection(self._db_path)
        try:
            conn.execute("DELETE FROM sync_state WHERE channel_id = ?", (channel_id,))
            conn.commit()
        finally:
            conn.close()

    def remember_old_roots(self, channel_id: str, roots: list[tuple[str, str]]) -> None:
        """roots: (message_id, posted_at) of root messages skipped for being before the channel's history_start,
        kept only so their new replies can still be fetched."""
        if not roots:
            return
        conn = get_connection(self._db_path)
        try:
            conn.executemany(
                "INSERT OR IGNORE INTO old_thread_roots (message_id, channel_id, posted_at) VALUES (?, ?, ?)",
                [(message_id, channel_id, posted_at) for message_id, posted_at in roots],
            )
            conn.commit()
        finally:
            conn.close()

    def list_old_root_ids(self, channel_id: str) -> list[str]:
        conn = get_connection(self._db_path)
        try:
            rows = conn.execute(
                "SELECT message_id FROM old_thread_roots WHERE channel_id = ? ORDER BY posted_at", (channel_id,)
            ).fetchall()
        finally:
            conn.close()
        return [row["message_id"] for row in rows]
