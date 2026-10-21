"""The daily and weekly report text. Deterministic: the same breakdown always gives the same words, and no model writes any of it.

Every entry line shows the source and links to (or names) the original record, and descriptions are the source's own words,
only collapsed to one line and clipped. The report says "recorded", never "worked": it knows what people entered, not what they did.
"""

from __future__ import annotations

from datetime import date

from worklog.config import ProjectConfig
from worklog.models import (
    FULL,
    NONE,
    NOT_EXPECTED,
    SHORT,
    DayBreakdown,
    PersonDay,
    WeekBreakdown,
    WorkEntry,
)

DESCRIPTION_LIMIT = 140
TASKS_PER_PERSON_IN_WEEK = 5
NOTE = (
    "This lists what people recorded in Jira, Azure DevOps and the customer timesheets. It does not say what anyone worked: "
    "time that was not recorded, or was recorded elsewhere, is not counted. Every line links to its record."
)


def fmt(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours}h {rest}m"
    if hours:
        return f"{hours}h"
    return f"{rest}m"


def _day_label(day: date) -> str:
    return f"{day.strftime('%a')} {day.day} {day.strftime('%b')}"


def _clip(text: str, limit: int = DESCRIPTION_LIMIT) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1].rstrip() + "…"


def _link(entry: WorkEntry) -> str:
    if entry.ref.startswith(("http://", "https://")):
        return f"[{entry.source}]({entry.ref})"
    return f"{entry.source} {entry.ref}"


def _entry_line(entry: WorkEntry) -> str:
    return f"  - {fmt(entry.minutes)} · {_clip(entry.description)} ({_link(entry)})"


def _person_lines(person: PersonDay) -> list[str]:
    return [_entry_line(e) for e in person.entries]


def _unmatched_lines(entries: tuple[WorkEntry, ...]) -> list[str]:
    lines = [f"## Records that match nobody on the project ({len(entries)})"]
    if not entries:
        return [*lines, "- none"]
    lines.append("These are shown so nothing is silently dropped. Add the identity to the project's people to count them.")
    for e in entries:
        lines.append(f"- {e.identity!r} on {_day_label(e.work_date)}: {fmt(e.minutes)} · {_clip(e.description)} ({_link(e)})")
    return lines


def render_daily(config: ProjectConfig, breakdown: DayBreakdown) -> str:
    lines = [f"# {config.display_name}: time recorded on {_day_label(breakdown.day)}", "", NOTE, ""]

    full = breakdown.with_status(FULL)
    lines.append(f"## Recorded a full day ({len(full)})")
    if not full:
        lines.append("- none")
    for p in full:
        lines.append(f"- **{p.display_name}**: {fmt(p.recorded_minutes)} of {fmt(p.expected_minutes)}")
        lines.extend(_person_lines(p))

    short = breakdown.with_status(SHORT)
    lines += ["", f"## Recorded less than a full day ({len(short)})"]
    if not short:
        lines.append("- none")
    for p in short:
        lines.append(f"- **{p.display_name}**: {fmt(p.recorded_minutes)} of {fmt(p.expected_minutes)} ({fmt(p.shortfall_minutes)} short)")
        lines.extend(_person_lines(p))

    none = breakdown.with_status(NONE)
    lines += ["", f"## Recorded nothing ({len(none)})"]
    lines += [f"- {p.display_name}" for p in none] or ["- none"]

    away = breakdown.with_status(NOT_EXPECTED)
    lines += ["", f"## Not expected to record ({len(away)})"]
    if not away:
        lines.append("- none")
    for p in away:
        tail = f", and recorded {fmt(p.recorded_minutes)} anyway" if p.recorded_minutes else ""
        lines.append(f"- {p.display_name}: {p.not_expected_reason}{tail}")
        if p.recorded_minutes:
            lines.extend(_person_lines(p))

    lines += ["", *_unmatched_lines(breakdown.unmatched)]
    return "\n".join(lines) + "\n"


def _day_cell(person: PersonDay) -> str:
    name = person.day.strftime("%a")
    if person.status == NOT_EXPECTED:
        extra = f" {fmt(person.recorded_minutes)}" if person.recorded_minutes else ""
        return f"{name} {person.not_expected_reason}{extra}"
    if person.status == NONE:
        return f"{name} nothing"
    if person.status == SHORT:
        return f"{name} {fmt(person.recorded_minutes)} (short)"
    return f"{name} {fmt(person.recorded_minutes)}"


def render_weekly(config: ProjectConfig, week: WeekBreakdown) -> str:
    span = f"{_day_label(week.first_day)} to {_day_label(week.last_day)}"
    lines = [f"# {config.display_name}: time recorded, {span}", "", NOTE, "", "## Each person against the expected days"]
    for person in week.people:
        expected = person.expected_minutes
        if expected == 0 and person.recorded_minutes == 0:
            lines.append(f"- **{person.display_name}**: nothing expected this week")
            continue
        gap = f", {fmt(person.shortfall_minutes)} short" if person.shortfall_minutes else ""
        lines.append(f"- **{person.display_name}**: {fmt(person.recorded_minutes)} recorded of {fmt(expected)} expected{gap}")
        lines.append("  - " + " · ".join(_day_cell(d) for d in person.days))
        for description, minutes in person.task_minutes[:TASKS_PER_PERSON_IN_WEEK]:
            lines.append(f"  - {fmt(minutes)} · {_clip(description)}")
        extra = len(person.task_minutes) - TASKS_PER_PERSON_IN_WEEK
        if extra > 0:
            lines.append(f"  - and {extra} more")

    nothing = [p for p in week.people if p.recorded_minutes == 0 and p.expected_minutes > 0]
    lines += ["", f"## Recorded nothing all week ({len(nothing)})"]
    lines += [f"- {p.display_name}" for p in nothing] or ["- none"]
    lines += ["", *_unmatched_lines(week.unmatched)]
    return "\n".join(lines) + "\n"


def source_refs(entries: list[WorkEntry]) -> list[str]:
    """What the proposal cites: one reference per entry the report shows."""
    return sorted({f"{e.source}:{e.entry_id}" for e in entries})
