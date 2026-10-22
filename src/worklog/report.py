"""The daily and weekly report text. Deterministic: the same breakdown always gives the same words, and no model writes any of it.

Every entry line shows the source and links to (or names) the original record, and descriptions are the source's own words,
only collapsed to one line and clipped. The report says "recorded", never "worked": it knows what people entered, not what they did.

Three things are marked rather than hidden: time that was derived instead of logged, entries added after their day's report,
and records a source could not read (the report then says it is incomplete).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from worklog.config import ProjectConfig
from worklog.hours import is_late
from worklog.models import (
    DERIVED,
    FULL,
    NONE,
    NOT_EXPECTED,
    SHORT,
    DayBreakdown,
    PersonDay,
    PersonWeek,
    SourceProblem,
    WeekBreakdown,
    WorkEntry,
)

DESCRIPTION_LIMIT = 140
TASKS_PER_PERSON_IN_WEEK = 5
SOURCE_NAMES = {"jira": "Jira", "azure_devops": "Azure DevOps", "excel": "the Excel timesheets", "mock": "the sample records"}
DERIVED_NOTE = (
    "Derived: this time is worked out from changes to a work item's Completed Work, so the person and the day are those of the "
    "edit, not necessarily of the work."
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


def _entry_line(config: ProjectConfig, entry: WorkEntry) -> str:
    marks = []
    if entry.kind == DERIVED:
        marks.append("derived")
    if is_late(config, entry):
        marks.append(f"added after the {config.daily_report_time} report")
    suffix = f" · {' · '.join(marks)}" if marks else ""
    return f"  - {fmt(entry.minutes)} · {_clip(entry.label)} ({_link(entry)}){suffix}"


def _person_lines(config: ProjectConfig, person: PersonDay) -> list[str]:
    return [_entry_line(config, e) for e in person.entries]


def _derived_part(person: PersonDay) -> str:
    return f" ({fmt(person.derived_minutes)} derived)" if person.derived_minutes else ""


def _name(person: PersonDay | PersonWeek) -> str:
    return f"{person.display_name} ({person.timezone})" if person.timezone else person.display_name


def _unmatched_lines(entries: tuple[WorkEntry, ...]) -> list[str]:
    lines = [f"## Records that match nobody on the project ({len(entries)})"]
    if not entries:
        return [*lines, "- none"]
    lines.append("These are shown so nothing is silently dropped. Add the identity to the project's people to count them.")
    for e in entries:
        lines.append(f"- {e.identity!r} on {_day_label(e.work_date)}: {fmt(e.minutes)} · {_clip(e.label)} ({_link(e)})")
    return lines


def _missing_task_lines(config: ProjectConfig, entries: Sequence[WorkEntry]) -> list[str]:
    """For a project that expects every Excel row to name its ticket: the rows that do not, by person. Empty when the project does not ask for it."""
    if not config.require_task:
        return []
    missing = [e for e in entries if e.source == "excel" and not e.task_key]
    lines = ["", f"## Excel rows with no ticket number ({len(missing)})"]
    if not missing:
        return [*lines, "- none"]
    lines.append("The ticket (PBI) column is empty on these rows, so it is not clear what the time was spent on. They are counted above.")
    by_person: dict[str, list[WorkEntry]] = {}
    for e in missing:
        by_person.setdefault(e.identity_display or e.identity, []).append(e)
    for name, rows in sorted(by_person.items()):
        lines.append(f"- {name}: {len(rows)} row(s), {fmt(sum(e.minutes for e in rows))}")
    return lines


def _problem_lines(problems: Sequence[SourceProblem]) -> list[str]:
    lines = [f"## Records that could not be read ({len(problems)})"]
    if not problems:
        return [*lines, "- none"]
    lines.append("These are not counted anywhere above, so the report is incomplete until they are fixed.")
    for p in problems:
        lines.append(f"- {p.source}, {p.where}: {_clip(p.reason)}")
    return lines


TIMEZONE_NOTE = "Each person's day is counted in their own timezone, shown next to their name."


def _note(config: ProjectConfig) -> str:
    """The standing sentence under the title. It names only the sources this project reads, so an Excel-only project does not mention Jira."""
    names = [SOURCE_NAMES.get(source, source) for source in config.sources]
    where = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return (
        f"This lists what people recorded in {where}. It does not say what anyone worked: "
        "time that was not recorded, or was recorded elsewhere, is not counted. Every line links to its record."
    )


def _header(title: str, problems: Sequence[SourceProblem], config: ProjectConfig, zones: bool = False) -> list[str]:
    lines = [f"**{title}**", "", _note(config)]
    if zones:
        lines += ["", TIMEZONE_NOTE]  # bold, not "# ": Teams shows a single-hash heading as plain text with the hash in front
    if problems:
        lines += ["", f"**Incomplete:** {len(problems)} record(s) could not be read and are not counted. See the end of this report."]
    return [*lines, ""]


def _footer_notes(entries: list[WorkEntry]) -> list[str]:
    return ["", DERIVED_NOTE] if any(e.kind == DERIVED for e in entries) else []


def render_daily(config: ProjectConfig, breakdown: DayBreakdown, problems: Sequence[SourceProblem] = ()) -> str:
    lines = _header(f"{config.display_name}: time recorded on {_day_label(breakdown.day)}", problems, config, any(p.timezone for p in breakdown.people))

    full = breakdown.with_status(FULL)
    lines.append(f"## Recorded a full day ({len(full)})")
    if not full:
        lines.append("- none")
    for p in full:
        lines.append(f"- **{_name(p)}**: {fmt(p.recorded_minutes)} of {fmt(p.expected_minutes)}{_derived_part(p)}")
        lines.extend(_person_lines(config, p))

    short = breakdown.with_status(SHORT)
    lines += ["", f"## Recorded less than a full day ({len(short)})"]
    if not short:
        lines.append("- none")
    for p in short:
        lines.append(
            f"- **{_name(p)}**: {fmt(p.recorded_minutes)} of {fmt(p.expected_minutes)} ({fmt(p.shortfall_minutes)} short){_derived_part(p)}"
        )
        lines.extend(_person_lines(config, p))

    none = breakdown.with_status(NONE)
    lines += ["", f"## Recorded nothing ({len(none)})"]
    lines += [f"- {_name(p)}" for p in none] or ["- none"]

    away = breakdown.with_status(NOT_EXPECTED)
    lines += ["", f"## Not expected to record ({len(away)})"]
    if not away:
        lines.append("- none")
    for p in away:
        tail = f", and recorded {fmt(p.recorded_minutes)} anyway" if p.recorded_minutes else ""
        lines.append(f"- {_name(p)}: {p.not_expected_reason}{tail}")
        if p.recorded_minutes:
            lines.extend(_person_lines(config, p))

    shown = [e for p in breakdown.people for e in p.entries]
    lines += ["", *_unmatched_lines(breakdown.unmatched), *_missing_task_lines(config, shown), "", *_problem_lines(problems)]
    lines += _footer_notes(shown)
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


def render_weekly(config: ProjectConfig, week: WeekBreakdown, problems: Sequence[SourceProblem] = ()) -> str:
    span = f"{_day_label(week.first_day)} to {_day_label(week.last_day)}"
    lines = _header(f"{config.display_name}: time recorded, {span}", problems, config, any(p.timezone for p in week.people))
    lines.append("## Each person against the expected days")
    for person in week.people:
        expected = person.expected_minutes
        if expected == 0 and person.recorded_minutes == 0:
            lines.append(f"- **{_name(person)}**: nothing expected this week")
            continue
        gap = f", {fmt(person.shortfall_minutes)} short" if person.shortfall_minutes else ""
        derived = sum(d.derived_minutes for d in person.days)
        derived_part = f" ({fmt(derived)} derived)" if derived else ""
        lines.append(f"- **{_name(person)}**: {fmt(person.recorded_minutes)} recorded of {fmt(expected)} expected{gap}{derived_part}")
        lines.append("  - " + " · ".join(_day_cell(d) for d in person.days))
        for description, minutes in person.task_minutes[:TASKS_PER_PERSON_IN_WEEK]:
            lines.append(f"  - {fmt(minutes)} · {_clip(description)}")
        extra = len(person.task_minutes) - TASKS_PER_PERSON_IN_WEEK
        if extra > 0:
            lines.append(f"  - and {extra} more")

    nothing = [p for p in week.people if p.recorded_minutes == 0 and p.expected_minutes > 0]
    lines += ["", f"## Recorded nothing all week ({len(nothing)})"]
    lines += [f"- {_name(p)}" for p in nothing] or ["- none"]

    shown = [e for d in week.days for p in d.people for e in p.entries]
    late = sorted((e for e in shown if is_late(config, e)), key=lambda e: (e.work_date, e.source, e.entry_id))
    lines += ["", f"## Added after the daily report ({len(late)})"]
    if not late:
        lines.append("- none")
    else:
        lines.append(f"Recorded after {config.daily_report_time} on the day they are for, so a daily report would not have shown them.")
        names = {p.person_id: p.display_name for p in week.people}
        owner = {e.key: names[p.person_id] for d in week.days for p in d.people for e in p.entries}
        for e in late:
            lines.append(f"- {owner[e.key]}, {_day_label(e.work_date)}: {fmt(e.minutes)} · {_clip(e.label)} ({_link(e)})")

    lines += ["", *_unmatched_lines(week.unmatched), *_missing_task_lines(config, shown), "", *_problem_lines(problems)]
    lines += _footer_notes(shown)
    return "\n".join(lines) + "\n"


def source_refs(entries: list[WorkEntry]) -> list[str]:
    """What the proposal cites: one reference per entry the report shows."""
    return sorted({f"{e.source}:{e.entry_id}" for e in entries})

