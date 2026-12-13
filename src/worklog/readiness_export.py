"""The facts DEB's data-readiness panel counts (PL-15), written for DEB to read: for every Jira issue, its owner, estimate, remaining work, time spent, due date, start date, sprint, resolution date and
last change, for each person and day the time logged, and (PL-16) what Jira recognises: the statuses of each project, its sprints and the people who can be assigned to it.
Jira holds no capacity, so none is written. Read-only against Jira; it writes one SQLite file in this agent's own folder, in the standard in DEB's
docs/READINESS_EXPORT.md, and nothing else. (The Azure DevOps agent writes the same file from its own tracker; the two are copies of one design.)

Two facts come from Jira's history and boards rather than an issue's own fields: the day each issue entered the status it is in now (its latest status change, else the day
it was created), and each sprint's dates and state.

What is written is what Jira holds, as it holds it. A list Jira will not give (the account cannot read boards, say) is left out and named in `problems`, and DEB then says
the check was not made, never that nothing was found. A start date is a custom field in Jira: the one named "Start date" is used, and where there is none the dates are written as missing. A missing value is written as missing (NULL), never filled in from another field: a closed date is the issue's own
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

VERSION = "2"
DEFAULT_WINDOW_DAYS = 28
EXPORT_TIME = time(6, 0)  # when the worker writes the export each day, in Jira's project timezone
LEFTOVER_AFTER = timedelta(hours=1)
STALE_AFTER = timedelta(hours=20)  # a worker that starts with an older (or no) file writes a new one at once
DEFAULT_KINDS: tuple[str, ...] = ()
"""The issue types the export covers unless told otherwise; empty means every type."""
ISSUE_FIELDS = "summary,status,assignee,updated,resolutiondate,project,issuetype,timeoriginalestimate,timeestimate,timespent,duedate,created"
AGILE_API = "/rest/agile/1.0"
PAGE = 100

SCHEMA = """
CREATE TABLE readiness_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE readiness_items (
    project TEXT NOT NULL, item_id TEXT NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL,
    state TEXT NOT NULL, done INTEGER NOT NULL, owner TEXT, estimate_hours REAL,
    remaining_hours REAL, closed_on TEXT, updated_on TEXT, url TEXT,
    start_on TEXT, end_on TEXT, actual_hours REAL, sprint TEXT, state_since TEXT,
    PRIMARY KEY (project, item_id)
);
CREATE TABLE readiness_effort (
    project TEXT NOT NULL, person TEXT NOT NULL, day TEXT NOT NULL, minutes INTEGER NOT NULL
);
CREATE TABLE readiness_known (project TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE readiness_capacity (project TEXT NOT NULL, person TEXT NOT NULL, hours REAL NOT NULL);
CREATE TABLE readiness_sprints (project TEXT NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL, start_on TEXT NOT NULL, end_on TEXT NOT NULL);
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
    start_on: date | None = None
    end_on: date | None = None
    actual_hours: float | None = None
    sprint: str | None = None
    """The name of the sprint the issue is in (the active one when it is in several); None when it is in none."""
    state_since: date | None = None
    """The day it entered the status it is in now."""


@dataclass(frozen=True)
class ReadinessKnown:
    project: str
    kind: str
    """state, sprint or person."""
    name: str


@dataclass(frozen=True)
class ReadinessCapacity:
    project: str
    person: str
    hours: float


@dataclass(frozen=True)
class ReadinessSprint:
    project: str
    name: str
    state: str
    """As Jira says: active, closed or future."""
    start_on: date
    end_on: date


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
    known: list[ReadinessKnown] = field(default_factory=list)
    capacity: list[ReadinessCapacity] = field(default_factory=list)
    sprints: list[ReadinessSprint] = field(default_factory=list)


def _hours(seconds: Any) -> float | None:
    """Hours from Jira's seconds, or None when Jira holds none. A zero is a value."""
    if seconds is None or isinstance(seconds, bool):
        return None
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return None
    return value / 3600 if value >= 0 else None


def _plain_day(value: Any) -> date | None:
    """A date Jira holds as a plain day (a due date, a start date), or None when it holds none."""
    return date.fromisoformat(str(value)[:10]) if value else None


def _sprint(value: Any) -> str | None:
    """The sprint an issue is in: Jira lists every sprint it was in, the one it is in now being the active one, else the latest."""
    sprints = [s for s in value or [] if isinstance(s, dict) and str(s.get("name") or "").strip()]
    active = [s for s in sprints if str(s.get("state", "")).casefold() == "active"]
    chosen = (active or sprints[-1:] or [None])[-1]
    return str(chosen["name"]).strip() if chosen else None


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
        problems: list[str] = []
        start_field, sprint_field = self._custom_fields(problems)
        fields = ",".join(part for part in (ISSUE_FIELDS, start_field, sprint_field) if part)
        items = [
            item
            for raw in self._search(f"project in ({', '.join(keys)}) ORDER BY created ASC", fields, changelog=True)
            if (item := self._item(raw, names, kinds, start_field, sprint_field)) is not None
        ]
        entries = JiraSource(self._client, replace(self._s, project_keys=tuple(keys))).read("readiness", first_day, last_day).entries
        minutes: dict[tuple[str, str, date], int] = {}
        for entry in entries:
            person = (entry.identity_display or entry.identity).strip()
            if person and entry.minutes > 0 and entry.project_key in names:
                key = (names[entry.project_key], person, entry.work_date)
                minutes[key] = minutes.get(key, 0) + entry.minutes
        effort = [ReadinessEffort(project, person, day, total) for (project, person, day), total in sorted(minutes.items(), key=lambda kv: (kv[0][2], kv[0][1], kv[0][0]))]
        sprints = [s for key in keys for s in self._sprints_of(key, names[key], problems)]
        known = [k for key in keys for k in self._known_of(key, names[key], sprints, problems)]
        dated = [s for s in map(self._dated, sprints) if s is not None]
        return ReadinessData(now.astimezone(timezone.utc), items, effort, problems, known, sprints=dated)

    def _optional(self, what: str, project: str, problems: list[str], url: str, params: dict[str, Any] | None = None) -> Any:
        """A read DEB's checks can do without: when Jira will not answer it, the project is still exported and the gap is named."""
        try:
            return self._client.get_json(url, params=params or {})
        except HttpError as exc:
            if exc.status in (400, 401, 403, 404):
                problems.append(f"{project}: {what} could not be read (HTTP {exc.status}), so DEB will not check against it")
                return None
            raise

    def _custom_fields(self, problems: list[str]) -> tuple[str, str]:
        """The ids of the custom fields that hold a start date and a sprint: Jira names them differently on every site, so they are found by what they are."""
        listed = self._optional("the field list", "Jira", problems, f"{self._api}/field") or []
        start = next((f["id"] for f in listed if f.get("custom") and str(f.get("name", "")).strip().casefold() == "start date"), "")
        sprint = next((f["id"] for f in listed if f.get("custom") and str((f.get("schema") or {}).get("custom", "")).endswith("gh-sprint")), "")
        return start, sprint

    def _known_of(self, key: str, project: str, sprints: list[dict[str, Any]], problems: list[str]) -> list[ReadinessKnown]:
        """What Jira recognises in this project: the statuses of its issue types, its sprints and the people who can be assigned to it."""
        found = [ReadinessKnown(project, "state", state) for state in self._statuses_of(key, project, problems)]
        found += [ReadinessKnown(project, "sprint", name) for name in sorted({s["name"] for s in sprints if s["project"] == project}, key=str.casefold)]
        found += [ReadinessKnown(project, "person", name) for name in self._people_of(key, project, problems)]
        return found

    def _statuses_of(self, key: str, project: str, problems: list[str]) -> list[str]:
        kinds = self._optional("its statuses", project, problems, f"{self._api}/project/{quote(key)}/statuses") or []
        return sorted({str(state["name"]) for kind in kinds for state in kind.get("statuses") or []}, key=str.casefold)

    def _sprints_of(self, key: str, project: str, problems: list[str]) -> list[dict[str, Any]]:
        """This project's sprints as Jira gives them, each once however many boards show it."""
        found: dict[str, dict[str, Any]] = {}
        boards = self._pages("its boards", project, problems, f"{AGILE_API}/board", {"projectKeyOrId": key})
        for board in boards:
            # a kanban board has no sprints and says so with a 400: that board is simply left out
            for sprint in self._pages("a board's sprints", project, [], f"{AGILE_API}/board/{board['id']}/sprint"):
                found[str(sprint["name"])] = {**sprint, "name": str(sprint["name"]), "project": project}
        return list(found.values())

    def _dated(self, sprint: dict[str, Any]) -> ReadinessSprint | None:
        """A sprint with both its dates; one without them (not yet planned) has no days to be running on."""
        if not (sprint.get("startDate") and sprint.get("endDate")):
            return None
        start, end = (self._local(parse_jira_time(sprint[name])) for name in ("startDate", "endDate"))
        return ReadinessSprint(sprint["project"], sprint["name"], str(sprint.get("state") or ""), start, end)

    def _state_since(self, raw: dict[str, Any]) -> date | None:
        """The day of the latest status change, else the day the issue was created. A search carries only part of a long history, so the rest is asked for."""
        changelog = raw.get("changelog") or {}
        histories = changelog.get("histories") or []
        if changelog.get("total", len(histories)) > len(histories):
            histories = self._history(raw["key"])
        moves = [parse_jira_time(h["created"]) for h in histories if any(c.get("field") == "status" for c in h.get("items", []))]
        created = raw["fields"].get("created")
        entered = max(moves, default=None) or (parse_jira_time(created) if created else None)
        return self._local(entered) if entered else None

    def _history(self, key: str) -> list[dict[str, Any]]:
        values: list[dict[str, Any]] = []
        while True:
            page = self._client.get_json(f"{self._api}/issue/{quote(key)}/changelog", params={"startAt": len(values), "maxResults": PAGE})
            values += page["values"]
            if page.get("isLast", True) or not page["values"]:
                return values

    def _people_of(self, key: str, project: str, problems: list[str]) -> list[str]:
        names: set[str] = set()
        start = 0
        while True:
            page = self._optional("who can be assigned", project, problems, f"{self._api}/user/assignable/search", {"project": key, "startAt": start, "maxResults": PAGE})
            for user in page or []:
                name = str(user.get("displayName") or "").strip()
                if name and user.get("accountType", "atlassian") == "atlassian":  # an app or a customer is not a person who can be given work
                    names.add(name)
            if not page or len(page) < PAGE:
                return sorted(names, key=str.casefold)
            start += len(page)

    def _pages(self, what: str, project: str, problems: list[str], url: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Every value of a paged Jira Agile list; what Jira will not give is left out, as with the other optional reads."""
        values: list[dict[str, Any]] = []
        start = 0
        while True:
            page = self._optional(what, project, problems, url, {**(params or {}), "startAt": start, "maxResults": 50})
            if not page:
                return values
            values += page["values"]
            if page.get("isLast", True) or not page["values"]:
                return values
            start += len(page["values"])

    def _item(self, raw: dict[str, Any], names: dict[str, str], kinds: tuple[str, ...], start_field: str = "", sprint_field: str = "") -> ReadinessItem | None:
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
            start_on=_plain_day(f.get(start_field)) if start_field else None,
            end_on=_plain_day(f.get("duedate")),
            actual_hours=_hours(f.get("timespent")),
            sprint=_sprint(f.get(sprint_field)) if sprint_field else None,
            state_since=self._state_since(raw),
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
                "INSERT INTO readiness_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        i.project, i.item_id, i.title, i.kind, i.state, int(i.done), i.owner, i.estimate_hours, i.remaining_hours,
                        i.closed_on.isoformat() if i.closed_on else None, i.updated_on.isoformat() if i.updated_on else None, i.url,
                        i.start_on.isoformat() if i.start_on else None, i.end_on.isoformat() if i.end_on else None, i.actual_hours, i.sprint,
                        i.state_since.isoformat() if i.state_since else None,
                    )
                    for i in data.items
                ],
            )
            db.executemany("INSERT INTO readiness_sprints VALUES (?,?,?,?,?)", [(s.project, s.name, s.state, s.start_on.isoformat(), s.end_on.isoformat()) for s in data.sprints])
            db.executemany("INSERT INTO readiness_known VALUES (?,?,?)", [(k.project, k.kind, k.name) for k in data.known])
            db.executemany("INSERT INTO readiness_capacity VALUES (?,?,?)", [(c.project, c.person, c.hours) for c in data.capacity])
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
            for problem in data.problems:
                logger.warning("readiness export is not complete: %s", problem)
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
        known: list[ReadinessKnown] = []
        capacity: list[ReadinessCapacity] = []
        sprints: list[ReadinessSprint] = []
        problems: list[str] = []
        for reader in self._readers:
            data = reader.read_readiness(now=now, window_days=self._window_days, kinds=self._kinds)
            fresh = {i.project for i in data.items} - taken
            items += [i for i in data.items if i.project in fresh]
            effort += [e for e in data.effort if e.project not in taken]
            known += [k for k in data.known if k.project not in taken]
            capacity += [c for c in data.capacity if c.project not in taken]
            sprints += [s for s in data.sprints if s.project not in taken]
            problems += data.problems
            taken |= fresh | {e.project for e in data.effort}
        return ReadinessData(now.astimezone(timezone.utc), items, effort, problems, known, capacity, sprints)
