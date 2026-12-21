"""The runner's tick for the blocker agent: one pass, one log line of counts, and never an exception."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from p1.blocker_agent.agent import enabled, run_blocker_agent

EVERY_MINUTES = 30


def run_blocker_agent_tick(*, channel_id: str, gateway, db_path: str | Path, log: Callable[[str], None]) -> None:
    """Counts only in the log: what was said in a channel never reaches it."""
    if not enabled():
        return
    done = run_blocker_agent(channel_id, gateway=gateway, db_path=db_path)
    if not done:
        return
    counts: dict[str, int] = {}
    for judgement in done:
        counts[judgement.action] = counts.get(judgement.action, 0) + 1
    log(f"[blocker-agent] looked at {len(done)} blocker(s), observing only: " + ", ".join(f"{n} {a}" for a, n in sorted(counts.items())))
