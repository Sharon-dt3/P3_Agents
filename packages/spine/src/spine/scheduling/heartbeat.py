"""A heartbeat: a small file a running agent touches, so a console can tell a working agent from a stopped one.

The file holds the time of the last beat. Its absence means the agent is not running, and a beat older
than the console's allowed silence means it is stuck. The heartbeat only watches: it can never stop the
agent it watches.
"""

from __future__ import annotations

import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 30
"""How often a running agent touches its heartbeat. The console allows several times this much silence."""


def scheduler_is_working(scheduler: object) -> bool:
    """True while the scheduler is running and, where it can be seen, its thread is alive. The heartbeat is
    written only then: it vouches for the scheduler, not just for a program that is still waiting."""
    if not getattr(scheduler, "running", False):
        return False
    thread = getattr(scheduler, "_thread", None)
    return thread is None or thread.is_alive()


class Heartbeat:
    """A file holding the time of the last beat."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def beat(self) -> None:
        """Write the current time, replacing the last beat in one step so a reader never sees half.
        A beat that cannot be written is logged and skipped, so the console then reports the agent
        unhealthy, which is true."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).isoformat()
            with tempfile.NamedTemporaryFile(
                "w", dir=self.path.parent, delete=False, encoding="utf-8"
            ) as handle:
                handle.write(stamp + "\n")
            os.replace(handle.name, self.path)
        except OSError as error:
            logger.warning("heartbeat not written to %s: %s: %s", self.path, type(error).__name__, error)

    def remove(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("heartbeat not removed from %s: %s: %s", self.path, type(error).__name__, error)
