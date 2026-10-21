"""The interface every source implements, and what happens when one cannot be read.

A source that cannot be read is an error, never an empty list. An empty list would turn "Jira was unreachable" into "nobody
recorded any time", which is a false statement about real people. The job reports the failure and posts nothing.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol

from worklog.models import WorkEntry


class SourceError(Exception):
    """A source could not be read. The message names the source and what went wrong."""


class WorkRecordSource(Protocol):
    name: str

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        """Every entry for the project whose work_date falls from first_day to last_day inclusive. Raises SourceError, never returns a partial list."""
        ...


class CompositeSource:
    """Several sources read as one. If any of them fails the whole read fails: a report missing one source's records would be wrong."""

    name = "composite"

    def __init__(self, sources: list[WorkRecordSource]) -> None:
        self._sources = list(sources)

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        entries: list[WorkEntry] = []
        for source in self._sources:
            try:
                entries.extend(source.fetch(project_id, first_day, last_day))
            except SourceError as exc:
                raise SourceError(f"{source.name}: {exc}") from exc
        return entries
