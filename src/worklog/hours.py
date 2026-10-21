"""Hours per person per day and per week, against an expected day. Pure arithmetic over records: no model, no clock, no I/O.

Rules, each of which a report states or a test pins:
  * An entry belongs to the person whose configured identity for that source matches it. An entry that matches nobody is kept
    and reported as unmatched, never dropped, because dropping it would quietly under-count someone.
  * The same (source, entry id) read twice counts once.
  * A day is FULL when the recorded minutes reach the expected minutes (less the project's tolerance), SHORT when something was
    recorded but not enough, NONE when nothing was. On a non-working day or a leave day nothing is expected (NOT_EXPECTED), and
    anything recorded is still shown.
  * Time recorded beyond the expected day never makes up a shortfall on another day.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from spine.config.calendar import is_working_day

from worklog.config import PersonConfig, ProjectConfig, normalise_identity
from worklog.models import (
    FULL,
    NONE,
    NOT_EXPECTED,
    SHORT,
    DayBreakdown,
    PersonDay,
    PersonWeek,
    WeekBreakdown,
    WorkEntry,
)


def dedupe(entries: list[WorkEntry]) -> list[WorkEntry]:
    seen: set[tuple[str, str]] = set()
    out: list[WorkEntry] = []
    for entry in entries:
        if entry.key in seen:
            continue
        seen.add(entry.key)
        out.append(entry)
    return out


def _directory(config: ProjectConfig) -> dict[tuple[str, str], PersonConfig]:
    return {(source, normalise_identity(name)): person for person in config.people for source, name in person.identities}


@lru_cache(maxsize=64)
def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def effective_date(config: ProjectConfig, person: PersonConfig, entry: WorkEntry) -> date:
    """The day this record counts for, for this person: the date of its exact moment in the person's own timezone.

    A record that is only a plain date (an Excel row) is the day the person wrote, which is already their own day, so it is used as it is."""
    if entry.started_at is None:
        return entry.work_date
    return entry.started_at.astimezone(_zone(config.timezone_for(person))).date()


def _people_in_order(config: ProjectConfig) -> list[PersonConfig]:
    return sorted(config.people, key=lambda p: (p.display_name.casefold(), p.person_id))


def breakdown_for_day(config: ProjectConfig, entries: list[WorkEntry], day: date) -> DayBreakdown:
    directory = _directory(config)
    by_person: dict[str, list[WorkEntry]] = defaultdict(list)
    unmatched: list[WorkEntry] = []
    for entry in dedupe(entries):
        owner = directory.get((entry.source, normalise_identity(entry.identity)))
        if owner is None:
            if entry.work_date == day:  # nobody's timezone is known, so the project's day is used
                unmatched.append(entry)
            continue
        own_day = effective_date(config, owner, entry)
        if own_day == day:
            by_person[owner.person_id].append(entry if own_day == entry.work_date else replace(entry, work_date=own_day))

    working = is_working_day(day, config)
    people: list[PersonDay] = []
    for person in _people_in_order(config):
        mine = tuple(sorted(by_person.get(person.person_id, []), key=lambda e: (e.source, e.entry_id)))
        recorded = sum(e.minutes for e in mine)
        own_zone = person.timezone if person.timezone and person.timezone != config.timezone else None
        reason = None
        if not working:
            reason = "non-working day"
        elif day in person.leave_dates:
            reason = "on leave"
        if reason is not None:
            people.append(PersonDay(person.person_id, person.display_name, day, NOT_EXPECTED, 0, recorded, mine, reason, own_zone))
            continue
        expected = config.expected_for(person)
        if recorded + config.full_day_tolerance_minutes >= expected:
            status = FULL
        elif recorded > 0:
            status = SHORT
        else:
            status = NONE
        people.append(PersonDay(person.person_id, person.display_name, day, status, expected, recorded, mine, None, own_zone))
    return DayBreakdown(day, tuple(people), tuple(sorted(unmatched, key=lambda e: (e.source, e.entry_id))))


def report_cutoff(config: ProjectConfig, day: date) -> datetime:
    """The moment after which an entry for `day` was recorded too late to be in that day's report: the report time, in the project's timezone."""
    hour, minute = (int(part) for part in config.daily_report_time.split(":"))
    return datetime.combine(day + timedelta(days=config.day_offset), time(hour, minute), tzinfo=ZoneInfo(config.timezone))


def is_late(config: ProjectConfig, entry: WorkEntry) -> bool:
    """True when the entry was created or edited after its day's report time. An entry that does not say when it was recorded is never called late."""
    return entry.recorded_at is not None and entry.recorded_at > report_cutoff(config, entry.work_date)


def week_start_for(day: date) -> date:
    return day - timedelta(days=day.weekday())


def breakdown_for_week(config: ProjectConfig, entries: list[WorkEntry], last_day: date) -> WeekBreakdown:
    """Monday of last_day's week through last_day."""
    first_day = week_start_for(last_day)
    unique = dedupe(entries)
    days = tuple(breakdown_for_day(config, unique, first_day + timedelta(days=n)) for n in range((last_day - first_day).days + 1))

    people: list[PersonWeek] = []
    for person in _people_in_order(config):
        person_days = tuple(p for d in days for p in d.people if p.person_id == person.person_id)
        minutes_by_task: dict[str, int] = defaultdict(int)
        for pd in person_days:
            for entry in pd.entries:
                minutes_by_task[entry.description] += entry.minutes
        tasks = tuple(sorted(minutes_by_task.items(), key=lambda item: (-item[1], item[0])))
        own_zone = person.timezone if person.timezone and person.timezone != config.timezone else None
        people.append(PersonWeek(person.person_id, person.display_name, person_days, tasks, own_zone))

    seen: set[tuple[str, str]] = set()
    unmatched: list[WorkEntry] = []
    for d in days:
        for entry in d.unmatched:
            if entry.key not in seen:
                seen.add(entry.key)
                unmatched.append(entry)
    return WeekBreakdown(first_day, last_day, days, tuple(people), tuple(unmatched))
