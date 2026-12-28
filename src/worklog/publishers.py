"""Where an approved report goes.

Shadow mode is the default and the safe one: the report is written to a local file and nothing leaves the machine, so a project can run for
days and the output can be compared with a manual check before anyone sees a real post. The Teams publisher is P1's own, picked by the
same TEAMS_PUBLISHER_MODE setting and flow address P1 uses.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from worklog.audit import scrub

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


class PublishFailedError(Exception):
    """A post failed. The message names the kind of failure and carries no web address, because the real publisher's own errors include the flow's secret address."""


class ScrubbedPublisher:
    """Wraps a real publisher so that nothing it raises can carry a secret into the write log, the audit trail or a log line."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def post_channel_message(self, channel_id: str, content: str) -> object:
        try:
            return self._inner.post_channel_message(channel_id, content)
        except Exception as exc:  # noqa: BLE001 -- whatever the publisher raised is replaced by a clean error; the original is deliberately not chained
            raise PublishFailedError(scrub(f"{type(exc).__name__}: {exc}")) from None


def teams_of(configs: Iterable[Any]) -> dict[str, str]:
    """The team of each project's channel that names one. A channel without is in the posting flow's own team."""
    return {config.target_channel_id: config.team_id for config in configs if config.team_id}


def build_publisher(kind: str, *, shadow_path: str | Path, team_id: str | None = None, teams: Mapping[str, str] | None = None) -> Any:
    if kind == SHADOW:
        return ShadowPublisher(shadow_path)
    if kind == TEAMS:
        mode = os.environ.get("TEAMS_PUBLISHER_MODE", "mock")
        if mode != "power_automate":
            raise ValueError(
                f"Teams posting needs TEAMS_PUBLISHER_MODE=power_automate (it is {mode!r}), so nothing would actually be posted. "
                "Set it in .env, together with POWER_AUTOMATE_FLOW_URL."
            )
        from p1.adapters.factory import get_teams_publisher

        where = {"team_id": team_id} if team_id else {"team_id_for": teams.get} if teams else {}
        return ScrubbedPublisher(get_teams_publisher(**where))
    raise ValueError(f"publisher must be {SHADOW} or {TEAMS}, got {kind!r}")
