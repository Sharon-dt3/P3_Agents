"""Real names for the digest's lines, refreshed on every ingest tick.

A message usually carries its author's name, which is stored as it is read (p1.storage.messages_repo). Two more
sources cover the people it does not, in this order:

- the channel's Graph member list, when the app has ChannelMember.Read.All (Graph is the source of
  truth for a name, so it overwrites a placeholder or an older name);
- config/known_member_names.yaml, a human-confirmed mapping, which only ever replaces a name that is
  still the placeholder (see members_repo.apply_known_names).

Nothing here may stop an ingest: a missing name only means an id is shown. A failed Graph member
list is logged once and not asked for again for ``retry_seconds``, so a permission that is not
granted does not add a failing call to every five-minute tick.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from p1.storage.members_repo import apply_known_names, update_display_names

RETRY_SECONDS = 3600


class MemberNameRefresher:
    def __init__(self, *, retry_seconds: int = RETRY_SECONDS, clock: Callable[[], float] = time.monotonic):
        self._retry_seconds = retry_seconds
        self._clock = clock
        self._retry_at: dict[str, float] = {}

    def refresh(self, reader, channel_id: str, db_path: str | Path, log: Callable[[str], None]) -> None:
        """Never raises. ``log`` is the runner's own log function, which already names the channel."""
        if self._clock() >= self._retry_at.get(channel_id, 0.0):
            self._from_graph(reader, channel_id, db_path, log)
        try:
            apply_known_names(db_path=db_path)
        except Exception as exc:  # noqa: BLE001 -- a name must never stop an ingest
            log(f"[names] known_member_names.yaml not applied -- {type(exc).__name__}: {exc}")

    def _from_graph(self, reader, channel_id, db_path, log) -> None:
        try:
            members = reader.list_channel_members(channel_id)
            changed = update_display_names({m.id: m.display_name for m in members}, db_path=db_path)
        except Exception as exc:  # noqa: BLE001 -- see the module note
            if channel_id not in self._retry_at:
                log(
                    f"[names] Graph member list unavailable ({type(exc).__name__}: {exc}) -- "
                    "using config/known_member_names.yaml; grant ChannelMember.Read.All to fix"
                )
            self._retry_at[channel_id] = self._clock() + self._retry_seconds
            return
        self._retry_at.pop(channel_id, None)
        if changed:
            log(f"[names] {changed} name(s) updated from Graph")
