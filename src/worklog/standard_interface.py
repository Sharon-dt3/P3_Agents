"""What DEB, the delivery console, expects of every agent: a mode switch and a heartbeat.

Neither changes what the worker does. `--mode` names the publisher choice the worker already has
(`--publisher shadow|teams`) in the words DEB uses for every agent, and the heartbeat is a small
file the worker touches while its scheduler is working, so a console can tell a working worker from a stopped one.
"""

from __future__ import annotations

import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from worklog.publishers import SHADOW, TEAMS

logger = logging.getLogger(__name__)

MODES: dict[str, str] = {"log-only": SHADOW, "live": TEAMS}
"""DEB's two modes, and the publisher each one selects. Nothing reaches Teams unless it is `live`."""

DEFAULT_HEARTBEAT_FILE = "data/heartbeat/worker.beat"
HEARTBEAT_SECONDS = 30
"""How often the running worker touches the heartbeat. DEB allows several times this much silence."""

_PUBLISHER_ENVIRONMENT = ("TEAMS_PUBLISHER_MODE", "power_automate")


def publisher_for(mode: str | None, publisher: str | None) -> str:
    """The publisher to use: the one the mode names, else the older `--publisher` flag, else shadow.
    A mode and a flag that disagree are refused, so a run is never half live."""
    from_mode = MODES[mode] if mode is not None else None
    if from_mode is not None and publisher is not None and publisher != from_mode:
        raise ValueError(f"--mode {mode} means --publisher {from_mode}, but --publisher {publisher} was given")
    return from_mode or publisher or SHADOW


def apply_mode(mode: str | None) -> None:
    """`live` selects Power Automate for this process, which is what posting to Teams requires. With no
    mode, or `log-only`, the environment is left as it is, because the shadow publisher posts nothing."""
    if mode == "live":
        os.environ[_PUBLISHER_ENVIRONMENT[0]] = _PUBLISHER_ENVIRONMENT[1]


def scheduler_is_working(scheduler: object) -> bool:
    """True while the scheduler is running and, where it can be seen, its thread is alive. The heartbeat is
    written only then: it vouches for the scheduler, not just for a program that is still waiting."""
    if not getattr(scheduler, "running", False):
        return False
    thread = getattr(scheduler, "_thread", None)
    return thread is None or thread.is_alive()


class Heartbeat:
    """A file holding the time of the last beat. Its absence means the worker is not running."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def beat(self) -> None:
        """Write the current time, replacing the last beat in one step so a reader never sees half.
        A beat that cannot be written is logged and skipped: the heartbeat watches the worker, so it
        must never be able to stop it. The console then reports the worker unhealthy, which is true."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).isoformat()
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False, encoding="utf-8") as handle:
                handle.write(stamp + "\n")
            Path(handle.name).replace(self.path)
        except OSError as error:
            logger.warning("heartbeat not written to %s: %s: %s", self.path, type(error).__name__, error)

    def remove(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("heartbeat not removed from %s: %s: %s", self.path, type(error).__name__, error)
