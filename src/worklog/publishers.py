"""Where an approved report goes.

Shadow mode is the default and the safe one: the report is written to a local file and nothing leaves the machine, so a project can run for
days and the output can be compared with a manual check before anyone sees a real post. The Teams publisher is P1's own, picked by the
same TEAMS_PUBLISHER_MODE setting and flow address P1 uses.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SHADOW = "shadow"
TEAMS = "teams"


class ShadowPublisher:
    """Writes each report to a file instead of sending it. It has the same post_channel_message() as a real publisher."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def post_channel_message(self, channel_id: str, content: str) -> str:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n===== {stamp} would post to {channel_id} =====\n{content}\n")
        return "shadow"


def build_publisher(kind: str, *, shadow_path: str | Path) -> Any:
    if kind == SHADOW:
        return ShadowPublisher(shadow_path)
    if kind == TEAMS:
        from p1.adapters.factory import get_teams_publisher

        return get_teams_publisher()
    raise ValueError(f"publisher must be {SHADOW} or {TEAMS}, got {kind!r}")
