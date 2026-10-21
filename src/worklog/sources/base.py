"""The interface every source implements, and what happens when one cannot be read.

A source that cannot be read is an error, never an empty list. An empty list would turn "Jira was unreachable" into "nobody
recorded any time", which is a false statement about real people. The job reports the failure and posts nothing.

A source that can be read but has parts it cannot use (a timesheet row with an unreadable date) returns those parts as
problems next to the entries. The report lists them, says it is incomplete, and is not eligible for auto-approval.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from worklog.models import SourceProblem, WorkEntry


class SourceError(Exception):
    """A source could not be read. The message names the source and what went wrong."""


@dataclass(frozen=True)
class SourceResult:
    entries: list[WorkEntry]
    problems: list[SourceProblem] = field(default_factory=list)


class WorkRecordSource(Protocol):
    name: str

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        """Every entry for the project whose work_date falls from first_day to last_day inclusive. Raises SourceError, never returns a partial list."""
        ...


def read_source(source: WorkRecordSource, project_id: str, first_day: date, last_day: date) -> SourceResult:
    """Read a source the richest way it offers: its own read() if it has one, otherwise fetch() with no problems."""
    reader = getattr(source, "read", None)
    if reader is not None:
        return reader(project_id, first_day, last_day)
    return SourceResult(list(source.fetch(project_id, first_day, last_day)))


class CompositeSource:
    """Several sources read as one. If any of them fails the whole read fails: a report missing one source's records would be wrong."""

    name = "composite"

    def __init__(self, sources: list[WorkRecordSource]) -> None:
        self._sources = list(sources)

    def read(self, project_id: str, first_day: date, last_day: date) -> SourceResult:
        entries: list[WorkEntry] = []
        problems: list[SourceProblem] = []
        for source in self._sources:
            try:
                result = read_source(source, project_id, first_day, last_day)
            except SourceError as exc:
                raise SourceError(f"{source.name}: {exc}") from exc
            entries.extend(result.entries)
            problems.extend(result.problems)
        return SourceResult(entries, problems)

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        return self.read(project_id, first_day, last_day).entries
