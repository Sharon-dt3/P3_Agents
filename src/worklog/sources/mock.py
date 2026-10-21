"""A source that reads records from a JSON file, so the whole agent runs end to end with no Jira, Azure DevOps or Excel access.

The file is {"project_id": "...", "entries": [{entry_id, source, identity, work_date, minutes, description, ref}, ...]}.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from worklog.models import WorkEntry
from worklog.sources.base import SourceError

_FIELDS = ("entry_id", "source", "identity", "work_date", "minutes", "description", "ref")


class MockWorkRecordSource:
    name = "mock"

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def _load(self) -> tuple[str, list[WorkEntry]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise SourceError(f"cannot read {self._path}: {exc.strerror or exc}") from exc
        except json.JSONDecodeError as exc:
            raise SourceError(f"{self._path} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise SourceError(f"{self._path} must be an object with an 'entries' list")
        entries: list[WorkEntry] = []
        for index, raw in enumerate(data["entries"]):
            missing = [f for f in _FIELDS if f not in raw]
            if missing:
                raise SourceError(f"{self._path} entry {index} is missing {', '.join(missing)}")
            try:
                entries.append(
                    WorkEntry(
                        entry_id=str(raw["entry_id"]),
                        source=str(raw["source"]),
                        identity=str(raw["identity"]),
                        work_date=date.fromisoformat(str(raw["work_date"])),
                        minutes=int(raw["minutes"]),
                        description=str(raw["description"]),
                        ref=str(raw["ref"]),
                        kind=str(raw.get("kind", "logged")),
                        task_key=raw.get("task_key"),
                        project_key=raw.get("project_key"),
                        source_version=raw.get("source_version"),
                        identity_display=raw.get("identity_display"),
                        recorded_at=datetime.fromisoformat(raw["recorded_at"]) if raw.get("recorded_at") else None,
                        started_at=datetime.fromisoformat(raw["started_at"]) if raw.get("started_at") else None,
                    )
                )
            except (ValueError, TypeError) as exc:
                raise SourceError(f"{self._path} entry {index}: {exc}") from exc
        return str(data.get("project_id", "")), entries

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        file_project, entries = self._load()
        if file_project and file_project != project_id:
            raise SourceError(f"{self._path} holds records for project {file_project!r}, not {project_id!r}")
        return [e for e in entries if first_day <= e.work_date <= last_day]
