"""The runner's tick for the blocker agent: one pass, one log line of counts, and never an exception.

The agent looks first. Then, only when P1_BLOCKER_AGENT_SENDS=1 and the runner gave it a publisher and the channel's live config,
each nudge or escalation it judged is sent by the agent itself under p1.blocker_agent.sender's limits.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from p1.blocker_agent.agent import enabled, run_blocker_agent, sends_enabled
from p1.blocker_agent.sender import send_if_allowed

EVERY_MINUTES = 30


def run_blocker_agent_tick(
    *, channel_id: str, gateway, db_path: str | Path, log: Callable[[str], None], publisher=None, live_config=None,
) -> None:
    """Counts only in the log: what was said in a channel never reaches it."""
    if not enabled():
        return
    done = run_blocker_agent(channel_id, gateway=gateway, db_path=db_path)
    if not done:
        return
    counts: dict[str, int] = {}
    for judgement in done:
        counts[judgement.action] = counts.get(judgement.action, 0) + 1
    looked = ", ".join(f"{n} {a}" for a, n in sorted(counts.items()))
    acting = sends_enabled() and publisher is not None and live_config is not None
    sent = 0
    if acting:
        config = live_config()  # the channel as it is now, with whatever was changed in DEB since the runner started
        sent = sum(
            send_if_allowed(j, publisher=publisher, config=config, db_path=db_path).sent
            for j in done if j.action in ("nudge", "escalate")
        )
    log(f"[blocker-agent] looked at {len(done)} blocker(s), {'sent ' + str(sent) if acting else 'observing only'}: {looked}")
