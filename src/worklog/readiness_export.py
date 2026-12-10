"""The facts DEB's data-readiness panel counts (PL-15), written for DEB to read: for every Jira issue, its owner, estimate, remaining work, resolution date and last
change, and for each person and day the time logged. Read-only against Jira; it writes one SQLite file in this agent's own folder, in the standard in DEB's
docs/READINESS_EXPORT.md, and nothing else. (The Azure DevOps agent writes the same file from its own tracker; the two are copies of one design.)

What is written is what Jira holds, as it holds it. A missing value is written as missing (NULL), never filled in from another field: a closed date is the issue's own
resolution date and not its last update or its creation, because a fallback would hide the very gap the panel exists to show. DEB decides what is counted and how it
is worded. An estimate or remaining work of 0 is a value and stays 0.

Time is the time logged in Jira (worklogs), by the person who logged it, on the day the work started in the project's timezone.

The file is written whole and moved into place, so DEB never reads half of one. A run that cannot read Jira at all writes nothing and leaves the last file where it
was; DEB says how old it is.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from worklog.http import HttpError
from worklog.jira_activity import JiraActivityReader
from worklog.sources.base import SourceError
from worklog.sources.jira import JiraSource, parse_jira_time

logger = logging.getLogger(__name__)

VERSION = "1"
DEFAULT_WINDOW_DAYS = 28
EXPORT_TIME = time(6, 0)  # when the worker writes the export each day, in Jira's project timezone
LEFTOVER_AFTER = timedelta(hours=1)
STALE_AFTER = timedelta(hours=20)  # a worker that starts with an older (or no) file writes a new one at once
DEFAULT_KINDS: tuple[str, ...] = ()
"""The issue types the export covers unless told otherwise; empty means every type."""
ISSUE_FIELDS = "summary,status,assignee,updated,resolutiondate,project,issuetype,timeoriginalestimate,timeestimate"

SCHEMA = """
CREATE TABLE readiness_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE readiness_items (
    project TEXT NOT NULL, item_id TEXT NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL,
    state TEXT NOT NULL, done INTEGER NOT NULL, owner TEXT, estimate_hours REAL,
    remaining_hours REAL, closed_on TEXT, updated_on TEXT, url TEXT,
    PRIMARY KEY (project, item_id)
);
CREATE TABLE readiness_effort (
    project TEXT NOT NULL, person TEXT NOT NULL, day TEXT NOT NULL, minutes INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class ReadinessItem:
    project: str
    item_id: str
    title: str
    kind: str
    state: str
    done: bool
    owner: str | None
    estimate_hours: float | None
    remaining_hours: float | None
    closed_on: date | None
    updated_on: date | None
    url: str


@dataclass(frozen=True)
class ReadinessEffort:
    project: str
    person: str
    day: date
    minutes: int


@dataclass(frozen=True)
class ReadinessData:
    exported_at: datetime
    items: list[ReadinessItem]
    effort: list[ReadinessEffort]
    problems: list[str] = field(default_factory=list)


def _hours(seconds: Any) -> float | None:
    """Hours from Jira's seconds, or None when Jira holds none. A zero is a value."""
    if seconds is None or isinstance(seconds, bool):
        return None
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return None
    return value / 3600 if value >= 0 else None


class JiraReadinessReader(JiraActivityReader):
    """Reads issues and worklogs for the export. Raises SourceError when Jira cannot be read, so a half-read Jira is never exported as if it were all of it."""

    @classmethod
    def of(cls, reader: JiraActivityReader) -> JiraReadinessReader:
        """A readiness reader that signs in as the given activity reader does, so the worker needs no second credential."""
        return cls(reader._client, reader._s)

    @property
    def timezone(self) -> str:
        return self._s.timezone

    def read_readiness(self, *, now: datetime, window_days: int, kinds: tuple[str, ...] = ()) -> ReadinessData:
        try:
            return self._read_readiness(now, window_days, tuple(k.casefold() for k in kinds))
        except HttpError as exc:
            raise SourceError(self._explain(exc)) from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SourceError(f"Jira's reply was not in the expected shape ({type(exc).__name__}: {exc})") from None

    def _read_readiness(self, now: datetime, window_days: int, kinds: tuple[str, ...]) -> ReadinessData:
        names = self._projects()
        keys = sorted(names)
        if not keys:
            raise SourceError("this Jira account can browse no projects")
        last_day = self._local(now)
        first_day = last_day - timedelta(days=window_days - 1)
        items = [item for raw in self._search(f"project in ({', '.join(keys)}) ORDER BY created ASC", ISSUE_FIELDS) if (item := self._item(raw, names, kinds)) is not None]
        entries = JiraSource(self._client, replace(self._s, project_keys=tuple(keys))).read("readiness", first_day, last_day).entries
        minutes: dict[tuple[str, str, date], int] = {}
        for entry in entries:
            person = (entry.identity_display or entry.identity).strip()
            if person and entry.minutes > 0 and entry.project_key in names:
                key = (names[entry.project_key], person, entry.work_date)
                minutes[key] = minutes.get(key, 0) + entry.minutes
        effort = [ReadinessEffort(project, person, day, total) for (project, person, day), total in sorted(minutes.items(), key=lambda kv: (kv[0][2], kv[0][1], kv[0][0]))]
        return ReadinessData(now.astimezone(timezone.utc), items, effort)

    def _item(self, raw: dict[str, Any], names: dict[str, str], kinds: tuple[str, ...]) -> ReadinessItem | None:
        f = raw["fields"]
        kind = str((f.get("issuetype") or {}).get("name") or "").strip()
        if kinds and kind.casefold() not in kinds:
            return None
        status = f.get("status") or {}
        assignee = ((f.get("assignee") or {}).get("displayName") or "").strip() or None
        resolved = f.get("resolutiondate")
        updated = f.get("updated")
        key = raw["key"]
        return ReadinessItem(
            project=names[f["project"]["key"]],
            item_id=key,
            title=str(f.get("summary") or "").strip(),
            kind=kind,
            state=str(status.get("name") or ""),
            done=((status.get("statusCategory") or {}).get("key")) == "done",
            owner=assignee,
            estimate_hours=_hours(f.get("timeoriginalestimate")),
            remaining_hours=_hours(f.get("timeestimate")),
            closed_on=self._local(parse_jira_time(resolved)) if resolved else None,
            updated_on=self._local(parse_jira_time(updated)) if updated else None,
            url=f"{self._s.base_url.rstrip('/')}/browse/{quote(key)}",
        )


def _remove_old_leftovers(path: Path) -> None:
    """A writer that was stopped part-way leaves its temporary file behind; one over an hour old belongs to no run still going."""
    cutoff = datetime.now(timezone.utc).timestamp() - LEFTOVER_AFTER.total_seconds()
    for leftover in path.parent.glob(f"{path.name}.*.writing"):
        try:
            if leftover.stat().st_mtime < cutoff:
                leftover.unlink(missing_ok=True)
        except OSError:
            continue


def write_readiness_database(path: Path, data: ReadinessData) -> None:
    """The export, whole, moved into place: a reader sees the old file or the new one and never half of either."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _remove_old_leftovers(path)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.writing")  # one per process: the worker's daily job and a refresh from DEB may overlap
    temporary.unlink(missing_ok=True)
    db = sqlite3.connect(temporary)
    try:
        with db:
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO readiness_meta VALUES (?, ?)", [("exported_at", data.exported_at.isoformat()), ("version", VERSION)])
            db.executemany(
                "INSERT INTO readiness_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        i.project, i.item_id, i.title, i.kind, i.state, int(i.done), i.owner, i.estimate_hours, i.remaining_hours,
                        i.closed_on.isoformat() if i.closed_on else None, i.updated_on.isoformat() if i.updated_on else None, i.url,
                    )
                    for i in data.items
                ],
            )
            db.executemany("INSERT INTO readiness_effort VALUES (?,?,?,?)", [(e.project, e.person, e.day.isoformat(), e.minutes) for e in data.effort])
    finally:
        db.close()
    os.replace(temporary, path)


class ReadinessExporter:
    """The daily export the worker runs. It only reads Jira and writes the one file; it posts nothing, touches no proposal, ledger or alert, and never raises, so it
    cannot stop or delay a report. A run that fails is logged and leaves the last file where it was (DEB says how old that is)."""

    def __init__(
        self,
        readers: list[JiraReadinessReader],
        path: Path,
        *,
        window_days: int = DEFAULT_WINDOW_DAYS,
        kinds: tuple[str, ...] = DEFAULT_KINDS,
        now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if not readers:
            raise ValueError("an export needs at least one Jira reader")
        self._readers = readers
        self.path = path
        self.timezone = readers[0].timezone
        self._window_days = window_days
        self._kinds = kinds
        self._now = now_fn
        self._running = threading.Lock()

    @classmethod
    def from_sources(cls, sources: Iterable[object], path: Path, **options: Any) -> ReadinessExporter | None:
        """An exporter over the Jira readers among the worker's sources (sharing their sign-in), or None when it has none."""
        readers = [JiraReadinessReader.of(source) for source in sources if isinstance(source, JiraActivityReader)]
        return cls(readers, path, **options) if readers else None

    def is_stale(self, now: datetime | None = None) -> bool:
        """True when there is no file or it was written more than STALE_AFTER ago."""
        try:
            written = datetime.fromtimestamp(self.path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            return True
        return (now or self._now()) - written > STALE_AFTER

    def export(self) -> str:
        """Read and write once. Returns one line saying what happened (counts only: no name and no title). Never raises."""
        if not self._running.acquire(blocking=False):
            return "an export is already running"
        try:
            data = self._read()
            write_readiness_database(self.path, data)
            line = f"readiness export: {len(data.items)} issues and {len(data.effort)} days of time written to {self.path.name}"
            logger.info(line)
            return line
        except SourceError as exc:
            line = f"readiness export failed, the last file is unchanged: {exc}"
        except Exception:
            logger.exception("readiness export raised")
            return "readiness export failed, the last file is unchanged (see the log)"
        finally:
            self._running.release()
        logger.warning(line)
        return line

    def _read(self) -> ReadinessData:
        """Every reader's data in one export; a project two readers both cover is taken from the first, so the file never holds it twice."""
        now = self._now()
        taken: set[str] = set()
        items: list[ReadinessItem] = []
        effort: list[ReadinessEffort] = []
        for reader in self._readers:
            data = reader.read_readiness(now=now, window_days=self._window_days, kinds=self._kinds)
            fresh = {i.project for i in data.items} - taken
            items += [i for i in data.items if i.project in fresh]
            effort += [e for e in data.effort if e.project not in taken]
            taken |= fresh | {e.project for e in data.effort}
        return ReadinessData(now.astimezone(timezone.utc), items, effort)
