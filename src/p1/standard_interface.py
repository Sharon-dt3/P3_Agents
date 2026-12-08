"""What DEB, the delivery console, expects of every agent: a mode switch, a heartbeat and a full cycle.

None of it changes what P1 does. `--mode` names the setting P1 already has (TEAMS_PUBLISHER_MODE) in the
words DEB uses for every agent, the heartbeat is a file the running runner touches while its scheduler
is working, and `--once` runs one full cycle (see p1.full_cycle) and exits.
"""

from __future__ import annotations

import argparse
import os
import time
from collections.abc import Callable
from pathlib import Path

from spine.scheduling.heartbeat import (
    HEARTBEAT_SECONDS,
    Heartbeat,
    scheduler_is_working,
)

PUBLISHER_VARIABLE = "TEAMS_PUBLISHER_MODE"
FLOW_VARIABLE = "POWER_AUTOMATE_FLOW_URL"
MODES: dict[str, str] = {"log-only": "mock", "live": "power_automate"}
"""DEB's two modes, and the publisher each one selects. Nothing reaches Teams unless it is `live`."""

HEARTBEAT_FOLDER = Path("data") / "heartbeat"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mode", choices=sorted(MODES),
        help="log-only posts nothing to Teams; live posts through Power Automate. Without it the "
             f"{PUBLISHER_VARIABLE} setting is used as before.",
    )
    parser.add_argument(
        "--once", action="store_true",
        help="run one full cycle (pull messages, then what is due: digests, nudges), print it and exit",
    )
    parser.add_argument("--heartbeat-file", type=Path, help="where the runner records that it is working")


def apply_mode(mode: str | None) -> None:
    """Select the publisher for this process. With no mode, the environment is left as it is."""
    if mode is not None:
        os.environ[PUBLISHER_VARIABLE] = MODES[mode]


def live_mode_problem(mode: str | None) -> str | None:
    """Why `--mode live` cannot work here, or None. Live posts through the Power Automate flow, so without its
    address nothing would reach Teams: better to refuse to start than to run as if it were live."""
    if mode == "live" and not os.environ.get(FLOW_VARIABLE, "").strip():
        return f"--mode live needs {FLOW_VARIABLE} (set it in .env), so nothing was started."
    return None


def heartbeat_for(runner: str, override: Path | None) -> Heartbeat:
    """The heartbeat of one runner: `data/heartbeat/<runner>.beat` unless the caller chose a file."""
    return Heartbeat(override or HEARTBEAT_FOLDER / f"{runner}.beat")


def progress_for(runner: str, override: Path | None) -> Heartbeat:
    """The progress file of one runner: `data/heartbeat/<runner>.ingest`, or beside the heartbeat file the caller
    chose. The heartbeat says the scheduler is alive; this one is touched when the runner starts and after each
    good read of its channel, so it goes stale when the runner is alive but getting nothing done (8 Dec 2026: ten
    hours with a fresh heartbeat and no read). DEB's manifest names it as the agent's `progress`."""
    return Heartbeat(override.with_suffix(".ingest") if override else HEARTBEAT_FOLDER / f"{runner}.ingest")


def serve(
    scheduler: object, heartbeat: Heartbeat, *, log: Callable[[str], None], sleep: Callable[[float], None] = time.sleep
) -> None:
    """Keep the process alive while the scheduler works, beating while it does, until Ctrl+C. The beat
    is removed on the way out, so a stopped runner is never reported as working."""
    try:
        while True:
            if scheduler_is_working(scheduler):
                heartbeat.beat()
            sleep(HEARTBEAT_SECONDS)
    except KeyboardInterrupt:
        log("Stopping...")
        scheduler.shutdown()  # type: ignore[attr-defined]
    finally:
        heartbeat.remove()
