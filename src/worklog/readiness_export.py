"""The facts DEB's data-readiness panel counts (PL-15), written for DEB to read: for every work item of the Azure DevOps projects, its owner, estimate, remaining
work, closed date and last change, and for each person and day the time recorded. Read-only against Azure DevOps; it writes one SQLite file in this agent's own
folder, in the standard in DEB's docs/READINESS_EXPORT.md, and nothing else.

What is written is what Azure DevOps holds, as it holds it. A missing value is written as missing (NULL), never filled in from another field: a closed date is the
work item's own ClosedDate and not its resolved or state-change date, because a fallback would hide the very gap the panel exists to show. DEB decides what is
counted and how it is worded.

Time is the same inference as the time source (the change in Completed Work at each edit, by the person who made it, on the day of the edit), so it is derived, not
logged. A project whose time cannot be read, or one it cannot open, is listed in `problems`, and the file is still written for the rest.

The file is written whole and moved into place, so DEB never reads half of one. A run that cannot read Azure DevOps at all writes nothing and leaves the last file
where it was; DEB says how old it is.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from worklog.azure_devops_activity import AzureDevOpsActivityReader, _identity
from worklog.http import HttpError
from worklog.jira_activity import DONE
from worklog.sources.azure_devops import BATCH_SIZE, AzureDevOpsSource, parse_ado_time
from worklog.sources.base import SourceError

ORIGINAL_ESTIMATE = "Microsoft.VSTS.Scheduling.OriginalEstimate"
REMAINING_WORK = "Microsoft.VSTS.Scheduling.RemainingWork"
CLOSED_DATE = "Microsoft.VSTS.Common.ClosedDate"
FIELDS = [
    "System.Id",
    "System.Title",
    "System.WorkItemType",
    "System.State",
    "System.AssignedTo",
    "System.ChangedDate",
    CLOSED_DATE,
    ORIGINAL_ESTIMATE,
    REMAINING_WORK,
]
VERSION = "1"
DEFAULT_KINDS = ("Task", "Bug")
"""The work item types the readiness export covers unless told otherwise. Azure DevOps does not use an estimate or an owner on an Epic, a Feature or a User Story, so counting them
would report as "not recorded" what the tracker never expected to hold (decided 10 Dec 2026). The command can still export every type."""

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


def _hours(value: Any) -> float | None:
    """A number of hours, or None when Azure DevOps holds none. A zero is a value."""
    if value is None or isinstance(value, bool):
        return None
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return None
    return hours if hours >= 0 else None


class AzureDevOpsReadinessReader(AzureDevOpsActivityReader):
    """Reads work items and time for the export. Raises SourceError when Azure DevOps cannot be read, so a half-read organisation is never exported as if it were all
    of it; a project the token cannot open is listed in `problems` and left out."""

    def read_readiness(self, *, now: datetime, window_days: int, kinds: tuple[str, ...] = ()) -> ReadinessData:
        try:
            return self._read_readiness(now, window_days, tuple(k.casefold() for k in kinds))
        except HttpError as exc:
            raise SourceError(self._explain(exc)) from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SourceError(f"Azure DevOps' reply was not in the expected shape ({type(exc).__name__}: {exc})") from None

    def _read_readiness(self, now: datetime, window_days: int, kinds: tuple[str, ...]) -> ReadinessData:
        names = self._project_names()
        if not names:
            raise SourceError("this Azure DevOps token can see no projects")
        last_day = self._local(now)
        first_day = last_day - timedelta(days=window_days - 1)
        items: list[ReadinessItem] = []
        effort: list[ReadinessEffort] = []
        problems: list[str] = []
        read_any = False
        for name in names:
            try:
                items += self._items_of(name, kinds, problems)
                effort += self._effort_of(name, first_day, last_day, problems)
            except HttpError as exc:
                if exc.status in (403, 404):
                    problems.append(f"project {name}: it cannot be read (HTTP {exc.status}), so it is missing from this export")
                    continue
                raise
            read_any = True
        if not read_any:
            raise SourceError("none of the Azure DevOps projects could be read: " + "; ".join(problems))
        return ReadinessData(now.astimezone(timezone.utc), items, effort, problems)

    def _items_of(self, project: str, kinds: tuple[str, ...], problems: list[str]) -> list[ReadinessItem]:
        known = self._categories(project, problems)
        ids = self._all_ids(project)
        found: list[ReadinessItem] = []
        for start in range(0, len(ids), BATCH_SIZE):
            body = {"ids": ids[start : start + BATCH_SIZE], "fields": FIELDS}
            for raw in self._client.request("POST", self._url(project, "wit/workitemsbatch"), params=self._params(), json=body).json()["value"]:
                item = self._item(project, raw, known, kinds)
                if item is not None:
                    found.append(item)
        return found

    def _item(self, project: str, raw: dict[str, Any], known: dict[tuple[str, str], str | None], kinds: tuple[str, ...]) -> ReadinessItem | None:
        f = raw["fields"]
        kind, state = str(f.get("System.WorkItemType") or ""), str(f.get("System.State") or "")
        category = self._category(kind, state, known)
        if category is None or (kinds and kind.casefold() not in kinds):  # removed work items are not part of the project's work
            return None
        owner = str(_identity(f.get("System.AssignedTo")).get("displayName") or "").strip() or None
        closed = f.get(CLOSED_DATE)
        changed = f.get("System.ChangedDate")
        item_id = str(raw["id"])
        return ReadinessItem(
            project=project,
            item_id=item_id,
            title=str(f.get("System.Title") or "").strip(),
            kind=kind,
            state=state,
            done=category == DONE,
            owner=owner,
            estimate_hours=_hours(f.get(ORIGINAL_ESTIMATE)),
            remaining_hours=_hours(f.get(REMAINING_WORK)),
            closed_on=self._local(parse_ado_time(str(closed))) if closed else None,
            updated_on=self._local(parse_ado_time(str(changed))) if changed else None,
            url=f"{self._org}/{quote(project, safe='')}/_workitems/edit/{item_id}",
        )

    def _effort_of(self, project: str, first_day: date, last_day: date, problems: list[str]) -> list[ReadinessEffort]:
        source = AzureDevOpsSource(self._client, replace(self._s, project=project, projects=()))
        result = source.read(project, first_day, last_day)
        problems += [f"project {project}, {p.where}: {p.reason}" for p in result.problems]
        minutes: dict[tuple[str, date], int] = {}
        for entry in result.entries:
            person = (entry.identity_display or entry.identity).strip()
            if person and entry.minutes > 0:
                minutes[(person, entry.work_date)] = minutes.get((person, entry.work_date), 0) + entry.minutes
        return [ReadinessEffort(project, person, day, total) for (person, day), total in sorted(minutes.items(), key=lambda kv: (kv[0][1], kv[0][0]))]


def write_readiness_database(path: Path, data: ReadinessData) -> None:
    """The export, whole, moved into place: a reader sees the old file or the new one and never half of either."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".writing")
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
