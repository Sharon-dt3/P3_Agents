"""The roster of a channel added in DEB: everyone in the channel's member list.

The list is read from Teams, which needs the ChannelMember.Read.All permission. While it cannot be read, the roster is
whoever has posted, so the channel is still summarised; a roster already taken from the member list is kept through a
failed read, never shrunk to the posters. Once a person has changed the roster (DEB's Channels page, the Streamlit
page), it is theirs and this never touches it again.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from p1.config.loader import ChannelConfigStore
from p1.config.schema import NOBODY_YET
from p1.storage.db import get_connection
from p1.storage.members_repo import update_display_names

FROM_MEMBERS = "system:roster-from-members"
FROM_POSTERS = "system:roster-from-posters"
RETRY_SECONDS = 3600


class ChannelRoster:
    def __init__(
        self, *, store: ChannelConfigStore | None = None, retry_seconds: int = RETRY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._retry_seconds = retry_seconds
        self._clock = clock
        self._retry_at = 0.0

    def keep(self, reader, channel_id: str, db_path: str | Path, log: Callable[[str], None]) -> None:
        """Never raises: a roster left as it was is better than a read that failed."""
        try:
            self._keep(reader, channel_id, db_path, log)
        except (sqlite3.Error, OSError, KeyError, ValueError) as exc:
            log(f"[roster] not brought up to date -- {type(exc).__name__}: {exc}")

    def _keep(self, reader, channel_id, db_path, log) -> None:
        written_by = _writers(channel_id, db_path)
        if written_by - {FROM_MEMBERS, FROM_POSTERS}:
            return  # a person has set it
        members = self._members(reader, channel_id, db_path, log)
        if members:
            self._write(channel_id, members, FROM_MEMBERS, db_path, log, "in the channel's member list")
        elif FROM_MEMBERS not in written_by:
            self._write(channel_id, _posters(channel_id, db_path), FROM_POSTERS, db_path, log, "who have posted")

    def _members(self, reader, channel_id, db_path, log) -> list[str]:
        """The member ids, or none when the list cannot be read now. Their names are kept as they are read."""
        if self._clock() < self._retry_at:
            return []
        try:
            found = reader.list_channel_members(channel_id)
        except Exception as exc:  # noqa: BLE001 -- Graph, a refusal or the network: the read of messages goes on
            self._retry_at = self._clock() + self._retry_seconds
            log(
                f"[roster] the channel's member list cannot be read ({type(exc).__name__}); it needs the "
                "ChannelMember.Read.All permission. Until then the roster is whoever has posted."
            )
            return []
        update_display_names({m.id: m.display_name for m in found if m.id}, db_path=db_path)
        return sorted({m.id for m in found if m.id})

    def _write(self, channel_id, people, actor, db_path, log, who: str) -> None:
        store = self._store or ChannelConfigStore()
        if not people or set(people) == set(store.get_effective_config(channel_id, db_path=db_path).roster):
            return
        store.update_channel_config(channel_id, roster=people, updated_by=actor, db_path=db_path)
        log(f"[roster] now the {len(people)} {who}")


def nobody_yet(roster: list[str]) -> bool:
    return roster == [NOBODY_YET]


def _writers(channel_id: str, db_path: str | Path) -> set[str]:
    """Everyone who has ever changed this channel's roster."""
    conn = get_connection(db_path)
    try:
        return {
            row["actor"]
            for row in conn.execute(
                "SELECT DISTINCT actor FROM audit WHERE action = 'channel_config.updated' AND entity_id = ? "
                "AND json_extract(details, '$.roster') IS NOT NULL",
                (channel_id,),
            )
        }
    finally:
        conn.close()


def _posters(channel_id: str, db_path: str | Path) -> list[str]:
    conn = get_connection(db_path)
    try:
        return [
            row["author_id"]
            for row in conn.execute(
                "SELECT DISTINCT author_id FROM messages WHERE channel_id = ? AND is_deleted = 0 AND is_bot = 0 "
                "AND is_system = 0 AND author_id IS NOT NULL AND author_id != '' ORDER BY author_id",
                (channel_id,),
            )
        ]
    finally:
        conn.close()
