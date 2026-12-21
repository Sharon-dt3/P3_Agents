"""What the agent is shown about one person's day: how much they did in Jira, how much time they recorded, and the pattern over the last working days.

Everything is worked out here from one read of Jira's activity. A person is a key (a short hash of their name) and never appears by name in anything
the model sees or the table keeps; the name stays in this process. Issue keys are shown, titles and comment text are not: a reminder does not need them.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from worklog.config import ProjectConfig, normalise_identity
from worklog.jira_activity import ActivitySummary
from worklog.models import WorkEntry

WINDOW_WORKING_DAYS = 10
KEYS_SHOWN = 8
FIELDS_SHOWN = 3
MIN_ACTIVITY = 1
"""A person with less activity than this on the day is not asked about: nothing shows they worked."""


def person_key(name: str) -> str:
    """The same key DEB's coordinator uses for a person: the first 16 hex characters of the sha256 of the casefolded, whitespace-collapsed name."""
    return hashlib.sha256(normalise_identity(name).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Fact:
    id: str
    text: str


@dataclass(frozen=True)
class Situation:
    project_id: str
    person: str
    key: str
    day: date
    recorded_minutes: int
    expected_minutes: int
    activity: int
    facts: tuple[Fact, ...]
    reminded_recently: bool

    @property
    def short_minutes(self) -> int:
        return max(0, self.expected_minutes - self.recorded_minutes)

    def said(self) -> dict[str, Fact]:
        return {fact.id: fact for fact in self.facts}


def working_days_ending(config: ProjectConfig, day: date, count: int = WINDOW_WORKING_DAYS) -> list[date]:
    """The last `count` working days up to and including `day`, oldest first (days off for the whole project excluded)."""
    found: list[date] = []
    cursor = day
    for _ in range(count * 3 + 7):
        if len(found) == count:
            break
        if cursor.strftime("%a") in config.working_days and cursor not in config.non_working_dates:
            found.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(found)


def _local_day(when: datetime, zone: ZoneInfo) -> date:
    return when.astimezone(zone).date()


def _recorded(entries: list[WorkEntry]) -> dict[tuple[str, date], int]:
    minutes: Counter[tuple[str, date]] = Counter()
    for entry in entries:
        name = entry.identity_display or entry.identity
        if name:
            minutes[(normalise_identity(name), entry.work_date)] += entry.minutes
    return dict(minutes)


def _activity(summary: ActivitySummary, zone: ZoneInfo) -> dict[tuple[str, date], dict]:
    seen: dict[tuple[str, date], dict] = {}

    def slot(name: str, day: date) -> dict:
        return seen.setdefault((normalise_identity(name), day), {"name": name, "changes": 0, "comments": 0, "issues": set(), "fields": Counter()})

    for project in summary.projects:
        for change in project.changes:
            if change.author.endswith("(app)"):
                continue
            entry = slot(change.author, _local_day(change.when, zone))
            entry["changes"] += 1
            entry["issues"].add(change.issue_key)
            entry["fields"][change.field] += 1
        for when, author, issue_key in project.comments:
            if author.endswith("(app)"):
                continue
            entry = slot(author, _local_day(when, zone))
            entry["comments"] += 1
            entry["issues"].add(issue_key)
    return seen


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _day_label(day: date) -> str:
    return f"{day:%a} {day.day} {day:%b}"


def situations_for(
    summary: ActivitySummary, config: ProjectConfig, day: date, *, reminded: dict[str, date | None],
) -> list[Situation]:
    """One situation for each person who was active on `day` and recorded less than a full day (within the project's tolerance).
    `reminded` maps a person key to the latest day the agent would have reminded them, when it did."""
    zone = ZoneInfo(summary.timezone)
    recorded, activity = _recorded(summary.time_entries), _activity(summary, zone)
    window = working_days_ending(config, day)
    expected = config.expected_minutes_per_day
    out: list[Situation] = []
    for (norm, when), today in sorted(activity.items(), key=lambda item: item[0][0]):
        if when != day or today["changes"] + today["comments"] < MIN_ACTIVITY:
            continue
        minutes = recorded.get((norm, day), 0)
        if minutes + config.full_day_tolerance_minutes >= expected:
            continue
        key = person_key(today["name"])
        active_days = [d for d in window if (norm, d) in activity]
        logged_days = [d for d in window if recorded.get((norm, d), 0) > 0]
        unlogged_active = [d for d in active_days if recorded.get((norm, d), 0) == 0]
        last_logged = max(logged_days, default=None)
        top = ", ".join(f"{name} {n}" for name, n in today["fields"].most_common(FIELDS_SHOWN))
        keys = sorted(today["issues"])
        shown = ", ".join(keys[:KEYS_SHOWN]) + (f" and {len(keys) - KEYS_SHOWN} more" if len(keys) > KEYS_SHOWN else "")
        last_reminded = reminded.get(key)
        facts = (
            Fact(f"day:{key}:{day.isoformat()}", (
                f"On {_day_label(day)} the person made {_plural(today['changes'], 'change')} and {_plural(today['comments'], 'comment')} "
                f"on {_plural(len(keys), 'issue')} ({shown}; fields changed: {top or 'none'}), and recorded {minutes} minutes of time against an expected {expected}."
            )),
            Fact(f"pattern:{key}", (
                f"Over the last {len(window)} working days the person was active on {len(active_days)} and recorded time on {len(logged_days)}; "
                f"{len(unlogged_active)} of the active days had no time recorded; the last day with time recorded was "
                f"{_day_label(last_logged) if last_logged else 'not in this window'}."
            )),
            Fact(f"reminders:{key}", (
                f"The agent last judged a reminder was due for this person on {_day_label(last_reminded)}." if last_reminded
                else "The agent has not judged a reminder due for this person before."
            )),
        )
        recently = last_reminded is not None and (day - last_reminded).days <= 2
        out.append(Situation(config.project_id, today["name"], key, day, minutes, expected, today["changes"] + today["comments"], facts, recently))
    return out
