"""The one normal shape every source's records are turned into, and the shapes the hours calculation produces.

Time is whole minutes, never floats, so sums are exact and a 7h 30m day is never 7.499999 hours.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

FULL = "full"  # recorded at least the expected time
SHORT = "short"  # recorded something, but less than expected
NONE = "none"  # expected to record, recorded nothing
NOT_EXPECTED = "not_expected"  # on leave or a non-working day

LOGGED = "logged"  # the source records this time directly
DERIVED = "derived"  # worked out from other data, such as the change in an Azure DevOps Completed Work field


@dataclass(frozen=True)
class WorkEntry:
    """One record of time spent, exactly as a source gave it, with the day it was done on in the project's timezone."""

    entry_id: str  # unique within its source
    source: str  # jira | azure_devops | excel | mock
    identity: str  # who the source says did it: a Jira account id, an Azure DevOps name, a name in a timesheet
    work_date: date
    minutes: int
    description: str  # verbatim from the source: issue key and title, work note, timesheet row text
    ref: str  # a link, or an id, that opens the original record
    kind: str = LOGGED  # LOGGED or DERIVED
    task_key: str | None = None  # the issue or work item the time was spent on
    project_key: str | None = None
    source_version: str | None = None  # for a file: which version of it was read
    identity_display: str | None = None  # the name the source shows for the person
    recorded_at: datetime | None = None  # when the entry was created or last edited, with a timezone
    started_at: datetime | None = None  # the exact moment the work is dated to, with a timezone; None for a plain date such as an Excel row

    def __post_init__(self) -> None:
        if self.minutes < 0:
            raise ValueError(f"{self.source} entry {self.entry_id}: minutes cannot be negative ({self.minutes})")
        if self.kind not in (LOGGED, DERIVED):
            raise ValueError(f"{self.source} entry {self.entry_id}: kind must be {LOGGED!r} or {DERIVED!r}, got {self.kind!r}")
        if self.recorded_at is not None and self.recorded_at.tzinfo is None:
            raise ValueError(f"{self.source} entry {self.entry_id}: recorded_at needs a timezone")
        if self.started_at is not None and self.started_at.tzinfo is None:
            raise ValueError(f"{self.source} entry {self.entry_id}: started_at needs a timezone")

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.entry_id)

    @property
    def label(self) -> str:
        """What a report shows for the entry: the description, with the ticket number in front unless the description already holds it."""
        if self.task_key and not re.search(rf"(?<!\w){re.escape(self.task_key)}(?!\w)", self.description, re.IGNORECASE):
            return f"{self.task_key}: {self.description}"
        return self.description


@dataclass(frozen=True)
class SourceProblem:
    """Something a source read but could not use, such as a timesheet row with an unreadable date. It is reported, never skipped quietly."""

    source: str
    where: str  # for example "Sharon-timesheet.xlsx, sheet Timesheet, row 14"
    reason: str


@dataclass(frozen=True)
class PersonDay:
    person_id: str
    display_name: str
    day: date
    status: str  # FULL | SHORT | NONE | NOT_EXPECTED
    expected_minutes: int
    recorded_minutes: int
    entries: tuple[WorkEntry, ...] = ()
    not_expected_reason: str | None = None  # "on leave" | "non-working day" when status is NOT_EXPECTED
    timezone: str | None = None  # the person's own timezone, when it differs from the project's, so the report can say whose day this is

    @property
    def shortfall_minutes(self) -> int:
        """What is missing against the expected day. Time recorded beyond it on one day never covers another day."""
        return max(0, self.expected_minutes - self.recorded_minutes)

    @property
    def derived_minutes(self) -> int:
        return sum(e.minutes for e in self.entries if e.kind == DERIVED)


@dataclass(frozen=True)
class DayBreakdown:
    day: date
    people: tuple[PersonDay, ...]
    unmatched: tuple[WorkEntry, ...] = ()  # entries whose identity belongs to nobody on the roster: shown, never dropped

    def with_status(self, status: str) -> tuple[PersonDay, ...]:
        return tuple(p for p in self.people if p.status == status)


@dataclass(frozen=True)
class PersonWeek:
    person_id: str
    display_name: str
    days: tuple[PersonDay, ...]
    task_minutes: tuple[tuple[str, int], ...] = field(default=())  # (description, minutes), largest first
    timezone: str | None = None

    @property
    def expected_minutes(self) -> int:
        return sum(d.expected_minutes for d in self.days if d.status != NOT_EXPECTED)

    @property
    def recorded_minutes(self) -> int:
        return sum(d.recorded_minutes for d in self.days)

    @property
    def shortfall_minutes(self) -> int:
        return sum(d.shortfall_minutes for d in self.days if d.status != NOT_EXPECTED)


@dataclass(frozen=True)
class WeekBreakdown:
    first_day: date
    last_day: date
    days: tuple[DayBreakdown, ...]
    people: tuple[PersonWeek, ...]
    unmatched: tuple[WorkEntry, ...] = ()
