"""Per-project configuration: who is on the project, what a full day is, when reports run, where they are posted.

A project's identities are the part nobody can guess: the same person is a Jira account id, an Azure DevOps name and a name
in a customer timesheet. They are listed by hand here, and a loading error names exactly what is wrong.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml
from spine.config.calendar import WEEKDAY_NAMES

DEFAULT_EXPECTED_MINUTES = 480
KNOWN_SOURCES = ("jira", "azure_devops", "excel", "mock")


class ConfigError(ValueError):
    """The project file cannot be used, and the message says which part and why."""


def normalise_identity(value: str) -> str:
    return " ".join(value.split()).casefold()


@dataclass(frozen=True)
class PersonConfig:
    person_id: str
    display_name: str
    identities: tuple[tuple[str, str], ...]  # (source, identity as that source writes it)
    expected_minutes_per_day: int | None = None  # None means the project's own
    leave_dates: frozenset[date] = frozenset()


@dataclass(frozen=True)
class ProjectConfig:
    project_id: str
    display_name: str
    timezone: str
    working_days: tuple[str, ...]
    non_working_dates: frozenset[date]
    expected_minutes_per_day: int
    full_day_tolerance_minutes: int
    people: tuple[PersonConfig, ...]
    sources: tuple[str, ...]
    target_channel_id: str
    daily_report_time: str  # local HH:MM
    weekly_report_day: str
    weekly_report_time: str
    auto_approve_after_first: bool

    def expected_for(self, person: PersonConfig) -> int:
        return person.expected_minutes_per_day if person.expected_minutes_per_day is not None else self.expected_minutes_per_day


def _require(data: dict, key: str, where: str):
    if key not in data or data[key] in (None, ""):
        raise ConfigError(f"{where}: '{key}' is required")
    return data[key]


def _minutes(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: must be a number of hours, got {value!r}")
    minutes = round(float(value) * 60)
    if minutes <= 0 or minutes > 24 * 60:
        raise ConfigError(f"{where}: {value} hours is not a possible day")
    return minutes


def _dates(values, where: str) -> frozenset[date]:
    out = set()
    for value in values or []:
        if isinstance(value, date):
            out.add(value)
            continue
        try:
            out.add(date.fromisoformat(str(value)))
        except ValueError:
            raise ConfigError(f"{where}: {value!r} is not a date like 2026-10-12") from None
    return frozenset(out)


def _hhmm(value, where: str) -> str:
    text = str(value)
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts) or not (0 <= int(parts[0]) < 24 and 0 <= int(parts[1]) < 60):
        raise ConfigError(f"{where}: {value!r} is not a time like 17:30")
    return f"{int(parts[0]):02d}:{int(parts[1]):02d}"


def parse_project_config(data: dict) -> ProjectConfig:
    if not isinstance(data, dict):
        raise ConfigError("the project file must be a mapping of settings")
    project_id = str(_require(data, "project_id", "project"))
    where = f"project {project_id}"

    working_days = tuple(data.get("working_days") or ("Mon", "Tue", "Wed", "Thu", "Fri"))
    unknown_days = [d for d in working_days if d not in WEEKDAY_NAMES]
    if unknown_days:
        raise ConfigError(f"{where}: working_days has {unknown_days}, expected names like Mon, Tue")

    sources = tuple(data.get("sources") or ())
    if not sources:
        raise ConfigError(f"{where}: 'sources' must list at least one of {', '.join(KNOWN_SOURCES)}")
    bad_sources = [s for s in sources if s not in KNOWN_SOURCES]
    if bad_sources:
        raise ConfigError(f"{where}: unknown source {bad_sources}; known sources are {', '.join(KNOWN_SOURCES)}")

    expected = _minutes(data.get("expected_hours_per_day", DEFAULT_EXPECTED_MINUTES / 60), f"{where} expected_hours_per_day")
    tolerance = data.get("full_day_tolerance_minutes", 0)
    if isinstance(tolerance, bool) or not isinstance(tolerance, int) or tolerance < 0:
        raise ConfigError(f"{where}: full_day_tolerance_minutes must be a whole number of minutes, 0 or more")

    people: list[PersonConfig] = []
    owners: dict[tuple[str, str], str] = {}
    seen_ids: set[str] = set()
    raw_people = data.get("people") or []
    if not raw_people:
        raise ConfigError(f"{where}: 'people' must list everyone the report is about")
    for raw in raw_people:
        person_id = str(_require(raw, "person_id", f"{where} person"))
        pwhere = f"{where} person {person_id}"
        if person_id in seen_ids:
            raise ConfigError(f"{pwhere}: listed twice")
        seen_ids.add(person_id)
        identities: list[tuple[str, str]] = []
        for source, names in (raw.get("identities") or {}).items():
            if source not in KNOWN_SOURCES:
                raise ConfigError(f"{pwhere}: identities for unknown source '{source}'")
            for name in names if isinstance(names, list) else [names]:
                key = (source, normalise_identity(str(name)))
                if key in owners and owners[key] != person_id:
                    raise ConfigError(f"{pwhere}: {source} identity {name!r} already belongs to {owners[key]}")
                owners[key] = person_id
                identities.append((source, str(name)))
        if not identities:
            raise ConfigError(f"{pwhere}: needs at least one identity, or nothing they record can be matched to them")
        own_expected = raw.get("expected_hours_per_day")
        people.append(
            PersonConfig(
                person_id=person_id,
                display_name=str(raw.get("display_name") or person_id),
                identities=tuple(identities),
                expected_minutes_per_day=_minutes(own_expected, f"{pwhere} expected_hours_per_day") if own_expected is not None else None,
                leave_dates=_dates(raw.get("leave_dates"), f"{pwhere} leave_dates"),
            )
        )

    publish = data.get("publish") or {}
    schedule = data.get("schedule") or {}
    weekly_day = str(schedule.get("weekly_report_day", "Fri"))
    if weekly_day not in WEEKDAY_NAMES:
        raise ConfigError(f"{where}: weekly_report_day {weekly_day!r} is not one of {', '.join(WEEKDAY_NAMES)}")

    return ProjectConfig(
        project_id=project_id,
        display_name=str(data.get("display_name") or project_id),
        timezone=str(_require(data, "timezone", where)),
        working_days=working_days,
        non_working_dates=_dates(data.get("non_working_dates"), f"{where} non_working_dates"),
        expected_minutes_per_day=expected,
        full_day_tolerance_minutes=tolerance,
        people=tuple(people),
        sources=sources,
        target_channel_id=str(_require(publish, "target_channel_id", f"{where} publish")),
        daily_report_time=_hhmm(schedule.get("daily_report_time", "17:30"), f"{where} daily_report_time"),
        weekly_report_day=weekly_day,
        weekly_report_time=_hhmm(schedule.get("weekly_report_time", "17:45"), f"{where} weekly_report_time"),
        auto_approve_after_first=bool(publish.get("auto_approve_after_first", False)),
    )


def load_project_config(path: str | Path) -> ProjectConfig:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    return parse_project_config(data)
