"""The work items each sent activity report read, kept so a later report can name those that are no longer there.

A deleted or moved item leaves no change in the tracker to report, so it can only be seen by comparing what is there now with what was there before."""

from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path

DAYS_KEPT = 14
FOLDER = "activity_seen"

Items = dict[str, dict[str, str]]  # project -> work item -> title


class SeenItems:
    """One report's copies, in a file beside its database. `compare` says what has gone since the last day before the report's period; `keep`, once the report is
    out, holds what that report read."""

    def __init__(self, db_path: str | Path, report_id: str) -> None:
        self._path = Path(db_path).parent / FOLDER / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', report_id)}.json"
        self._read_now: Items | None = None

    def _days(self) -> dict[str, Items]:
        try:
            held = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return held if isinstance(held, dict) else {}

    def compare(self, items: Items, first_day: date) -> tuple[date | None, Items]:
        """The day of the copy compared with, and the items in it that are not among `items`. Only projects read both times are compared: one the account can no
        longer see is not a list of deleted items."""
        self._read_now = items
        days = self._days()
        earlier = max((day for day in days if day < first_day.isoformat()), default=None)
        if earlier is None:
            return None, {}
        gone = {project: {key: title for key, title in days[earlier].get(project, {}).items() if key not in held} for project, held in items.items()}
        return date.fromisoformat(earlier), {project: missing for project, missing in gone.items() if missing}

    def keep(self, day: date) -> None:
        """Hold what was last compared, as `day`'s copy. A day already held stays as its first report read it, so nothing that went after it is lost."""
        days = self._days()
        if self._read_now is None or day.isoformat() in days:
            return
        days[day.isoformat()] = self._read_now
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(dict(sorted(days.items())[-DAYS_KEPT:])), encoding="utf-8")
        os.replace(temporary, self._path)
