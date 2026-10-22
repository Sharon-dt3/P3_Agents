"""A read-only summary of what people recorded in their Excel timesheets, daily and weekly: the hours each person logged each day, against the day, with the project
and the task (PBI) each row was for, how long, what they wrote, and which tasks are done.

Where the timesheets come from is a choice in the project file: a folder on this machine (to try it now, on one person's file), or each person's OneDrive through
Microsoft Graph (worklog.graph) once the app has been given Files.Read.All. Everything after that is the same.

The timesheet has no project column. The project comes from the PBI: when it is a Jira key (RSA-42) the prefix is the project and Jira says the title and whether it is
done. A layout that does have a project column uses it. A row whose PBI is empty, or is not a Jira key, is shown under "no project" and counted, never guessed.

What it says, and does not:
  * It lists what was typed in the timesheets: "recorded", never "worked". Hours are each person's own.
  * A person whose timesheet cannot be found, or whose file cannot be read, is named, and the report is marked Incomplete when a file or row could not be read.
  * A day is the date written on the row. Nothing is known about when it was typed.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from worklog.graph import GraphClient, GraphError, GraphNotFound, GraphPermissionError
from worklog.hours import dedupe
from worklog.http import HttpClient, HttpError
from worklog.models import SourceProblem, WorkEntry
from worklog.sources.base import SourceError
from worklog.sources.excel import ExcelTimesheetSource, TimesheetTemplate
from worklog.timesheet_settings import GraphSettings

_KEY = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]+)-(\d+)(?![A-Za-z0-9])")
MAX_LOOKUPS = 300
TASKS_SHOWN = 6
PEOPLE_SHOWN = 6
DONE_SHOWN = 12
PROBLEMS_SHOWN = 10
NO_PROJECT = "(no project)"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def extract_key(text: str | None) -> str | None:
    """The first Jira-style key in a PBI cell (RSA-42), upper-cased, or None for a plain number or empty cell."""
    match = _KEY.search(text or "")
    return f"{match.group(1).upper()}-{match.group(2)}" if match else None


def project_of(entry: WorkEntry, issues: dict[str, IssueInfo | None] | None = None) -> str | None:
    """The project a row is for: the layout's own project column; else the project Jira says the PBI's issue is in; else, when Jira could not be asked about it, the prefix of
    the key. A key Jira says does not exist (PBI-48213, a typo) gives no project, so a made-up prefix never becomes a project."""
    if entry.project_key:
        return entry.project_key.strip().upper()
    key = extract_key(entry.task_key)
    if key is None:
        return None
    if issues is not None and key in issues:
        info = issues[key]
        return info.project_key if info is not None else None
    return key.split("-")[0]


# ---- where the timesheets come from


@dataclass(frozen=True)
class FoundFile:
    owner: str  # who it belongs to: a sign-in name, or a file name for a local folder
    key: str  # unique across people, so that two people's "Timesheet.xlsx" never share row ids
    display: str
    url: str | None
    data: bytes


@dataclass
class LibraryResult:
    files: list[FoundFile] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # people with no timesheet found
    problems: list[SourceProblem] = field(default_factory=list)


class Library(Protocol):
    label: str

    def find(self) -> LibraryResult: ...


class LocalLibrary:
    label = "a folder on this machine"

    def __init__(self, folder: str | Path, name_pattern: str) -> None:
        self._folder = Path(folder)
        self._pattern = re.compile(name_pattern)

    def find(self) -> LibraryResult:
        if not self._folder.is_dir():
            raise SourceError(f"the timesheet folder {self._folder} does not exist")
        result = LibraryResult()
        for path in sorted(self._folder.glob("*.xlsx")):
            if path.name.startswith("~$") or not self._pattern.search(path.name):
                continue
            try:
                result.files.append(FoundFile(path.stem, path.name, path.name, None, path.read_bytes()))
            except OSError as exc:
                result.problems.append(SourceProblem("excel", path.name, f"cannot read it: {exc.strerror or exc}"))
        if not result.files:
            raise SourceError(f"no timesheet files matching {self._pattern.pattern!r} in {self._folder}")
        return result


class GraphLibrary:
    label = "OneDrive"

    def __init__(self, client: GraphClient, settings: GraphSettings, name_pattern: str) -> None:
        self._client = client
        self._settings = settings
        self._pattern = re.compile(name_pattern)

    def find(self) -> LibraryResult:
        result = LibraryResult()
        for person in self._settings.people:
            label = person.name or person.email
            try:
                files = self._client.timesheets(person.email, folder=self._settings.folder, name_pattern=self._pattern, search_text=self._settings.search_text)
            except GraphNotFound:
                result.missing.append(label)
                continue
            except GraphPermissionError as exc:
                raise SourceError(str(exc)) from None
            except GraphError as exc:
                result.problems.append(SourceProblem("onedrive", person.email, str(exc)))
                continue
            if not files:
                result.missing.append(label)
            for file in files:
                try:
                    result.files.append(FoundFile(person.email, f"{person.email}/{file.name}", file.name, file.web_url, self._client.download(file)))
                except GraphPermissionError as exc:
                    raise SourceError(str(exc)) from None
                except GraphError as exc:
                    result.problems.append(SourceProblem("onedrive", f"{person.email}/{file.name}", str(exc)))
        return result


# ---- Jira, to say what a PBI is


@dataclass(frozen=True)
class IssueInfo:
    key: str
    title: str
    status: str
    done: bool
    project_key: str
    project_name: str


class JiraIssueLookup:
    """Looks up the Jira issues named by PBIs: title, status and project. Read-only. A key Jira does not know is simply not described; a Jira that cannot be reached
    is said once in the report, and the report still goes out without the titles."""

    def __init__(self, client: HttpClient, *, api_version: str = "3", limit: int = MAX_LOOKUPS) -> None:
        self._client, self._api, self._limit = client, api_version, limit

    def lookup(self, keys: Iterable[str]) -> tuple[dict[str, IssueInfo | None], str | None]:
        found: dict[str, IssueInfo | None] = {}
        wanted = sorted(set(keys))
        for key in wanted[: self._limit]:
            try:
                data = self._client.get_json(f"/rest/api/{self._api}/issue/{key}", params={"fields": "summary,status,project"})
            except HttpError as exc:
                if exc.status in (403, 404):
                    found[key] = None
                    continue
                return found, "Jira could not be read, so task titles and done status are missing."
            try:
                f = data["fields"]
                found[key] = IssueInfo(
                    key=str(data.get("key", key)),
                    title=str(f.get("summary") or "").strip(),
                    status=str((f.get("status") or {}).get("name") or ""),
                    done=((f.get("status") or {}).get("statusCategory") or {}).get("key") == "done",
                    project_key=str((f.get("project") or {}).get("key") or key.split("-")[0]),
                    project_name=str((f.get("project") or {}).get("name") or ""),
                )
            except (KeyError, TypeError, AttributeError):
                return found, "Jira's reply was not in the expected shape, so task titles and done status are missing."
        note = f"Titles and done status were looked up for the first {self._limit} tasks only." if len(wanted) > self._limit else None
        return found, note


# ---- reading


@dataclass
class FileResult:
    owner: str
    display: str
    url: str | None
    person: str | None  # the name written in the sheet, when it had rows in the period
    rows: int  # rows in the period
    readable: bool = True


@dataclass
class TimesheetSummary:
    first_day: date
    last_day: date
    today: date
    as_of: datetime
    timezone: str
    source_label: str
    entries: list[WorkEntry]
    problems: list[SourceProblem]
    files: list[FileResult]
    missing: list[str]
    issues: dict[str, IssueInfo | None]
    lookup_note: str | None


class TimesheetReader:
    """Reads every timesheet the library finds. Raises SourceError when nothing can be read at all (no permission, no folder), so a read that failed is never
    reported as "nobody recorded anything"."""

    def __init__(self, library: Library, template: TimesheetTemplate, *, timezone: str, issues: JiraIssueLookup | None = None) -> None:
        self._library, self._template, self._timezone, self._issues = library, template, timezone, issues

    def _anyone_in(self, source: ExcelTimesheetSource, file: FoundFile) -> list[WorkEntry]:
        """A timesheet with no rows in the period is still a person: read the whole file once to learn the name written in it."""
        try:
            return source.read_bytes(file.key, file.data, self._template, date(2000, 1, 1), date(2100, 12, 31), ref_url=file.url)[0]
        except SourceError:
            return []

    def read(self, first_day: date, last_day: date, *, now: datetime) -> TimesheetSummary:
        found = self._library.find()
        source = ExcelTimesheetSource([])
        entries: list[WorkEntry] = []
        problems = list(found.problems)
        files: list[FileResult] = []
        for file in found.files:
            try:
                rows, file_problems = source.read_bytes(file.key, file.data, self._template, first_day, last_day, ref_url=file.url)
            except SourceError as exc:  # one person's file that cannot be read does not stop everyone else's
                problems.append(SourceProblem("excel", file.display, str(exc)))
                files.append(FileResult(file.owner, file.display, file.url, None, 0, readable=False))
                continue
            names = Counter(e.identity_display or e.identity for e in (rows or self._anyone_in(source, file)))
            files.append(FileResult(file.owner, file.display, file.url, names.most_common(1)[0][0] if names else None, len(rows)))
            entries.extend(rows)
            problems.extend(file_problems)
        entries = dedupe(entries)
        keys = {k for e in entries if (k := extract_key(e.task_key))}
        issues: dict[str, IssueInfo | None] = {}
        note = None
        if self._issues is not None and keys:
            issues, note = self._issues.lookup(keys)
        zone = ZoneInfo(self._timezone)
        return TimesheetSummary(first_day, last_day, now.astimezone(zone).date(), now, self._timezone, self._library.label, entries, problems, files, found.missing, issues, note)


# ---- rendering


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def _hours(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h}h {m}m" if h and m else (f"{h}h" if h else f"{m}m")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _people(n: int) -> str:
    return "1 person" if n == 1 else f"{n} people"


def _clip(text: str, limit: int = 100) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _expected_days(summary: TimesheetSummary, working_days: tuple[str, ...], non_working: frozenset[date]) -> list[date]:
    last = min(summary.last_day, summary.today)
    days = (summary.first_day + timedelta(days=n) for n in range((last - summary.first_day).days + 1))
    return [d for d in days if WEEKDAYS[d.weekday()] in working_days and d not in non_working]


def render_timesheets(
    summary: TimesheetSummary,
    *,
    working_days: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri"),
    non_working_dates: frozenset[date] = frozenset(),
    expected_minutes: int = 480,
) -> str:
    zone = ZoneInfo(summary.timezone)
    span = _day(summary.first_day) if summary.first_day == summary.last_day else f"{_day(summary.first_day)} to {_day(summary.last_day)}"
    weekly = summary.first_day != summary.last_day
    readable = [f for f in summary.files if f.readable]
    includes_today = summary.first_day <= summary.today <= summary.last_day
    lines = [
        f"**Timesheet activity: {span}**",
        "",
        (
            f"Read {_plural(len(readable), 'timesheet')} from {summary.source_label} at {summary.as_of.astimezone(zone):%H:%M} ({summary.timezone})"
            f"{', today included' if includes_today else ''}. This lists what people recorded in their timesheets: hours are as each person typed them, and "
            "it does not say what anyone worked."
        ),
    ]
    if summary.problems:
        lines += ["", f"**Incomplete:** {_plural(len(summary.problems), 'timesheet or row')} could not be read and are not counted. See the end of this report."]

    days = _expected_days(summary, working_days, non_working_dates)
    expected = len(days) * expected_minutes
    issues = summary.issues

    def key_of(e: WorkEntry) -> str | None:
        return extract_key(e.task_key)

    def project_label(code: str | None) -> str:
        if code is None:
            return NO_PROJECT
        names = {i.project_key: i.project_name for i in issues.values() if i and i.project_name}
        return f"{code}, {names[code]}" if code in names else code

    by_person: dict[str, list[WorkEntry]] = defaultdict(list)
    for e in summary.entries:
        by_person[e.identity_display or e.identity].append(e)
    silent = sorted({f.person or f.owner for f in readable if f.rows == 0} - set(by_person))

    # ---- hours by person
    lines += ["", "## Hours by person, against the day"]
    lines.append(f"Expected: {_hours(expected_minutes)} a day for {_plural(len(days), 'working day')} ({_hours(expected)}). Leave is not known, so a person on leave shows as short.")
    if not by_person and not silent:
        lines.append("- No hours were recorded in these timesheets for the period.")
    ordered = sorted(by_person, key=lambda n: (sum(e.minutes for e in by_person[n]), n))
    for name in [*ordered, *silent]:
        rows = by_person.get(name, [])
        total = sum(e.minutes for e in rows)
        gap = ""
        if expected and total < expected:
            gap = f" ({_hours(expected - total)} short)"
        elif expected and total > expected:
            gap = f" ({_hours(total - expected)} over)"
        per_project = Counter()
        for e in rows:
            per_project[project_label(project_of(e, issues))] += e.minutes
        where = ": " + ", ".join(f"{p} {_hours(m)}" for p, m in sorted(per_project.items(), key=lambda kv: (kv[0] == NO_PROJECT, -kv[1], kv[0]))) if per_project else ". No rows in the period"
        lines.append(f"- **{name}**: {_hours(total) if total else '0m'} logged of {_hours(expected)} expected{gap}{where}")
        if weekly and rows:
            by_day: dict[date, int] = defaultdict(int)
            for e in rows:
                by_day[e.work_date] += e.minutes
            cells = []
            for d in days:
                m = by_day.get(d, 0)
                cells.append(f"{d:%a} {_hours(m)}" + (" (short)" if 0 < m < expected_minutes else "") if m else f"{d:%a} nothing")
            extra = [f"{d:%a} {_hours(m)} (not a working day)" for d, m in sorted(by_day.items()) if d not in days]
            lines.append("  - " + " · ".join([*cells, *extra]))
        tasks: dict[tuple[str, str], list[WorkEntry]] = defaultdict(list)
        for e in rows:
            tasks[(key_of(e) or e.task_key or "", "" if key_of(e) or e.task_key else e.description[:40])].append(e)
        ranked = sorted(tasks.values(), key=lambda g: (-sum(e.minutes for e in g), g[0].work_date))
        for group in ranked[:TASKS_SHOWN]:
            first = group[0]
            key = key_of(first)
            info = issues.get(key) if key else None
            minutes = sum(e.minutes for e in group)
            said = _clip(first.description)
            if info:
                label = _clip(f"{info.key} {info.title}", 90) + (" (done in Jira)" if info.done else "")  # clip the title, never the "done" mark after it
                lines.append(f"  - {_hours(minutes)} · {label}" + (f": {said}" if said and said.casefold() != info.title.casefold() else ""))
            else:
                lines.append(f"  - {_hours(minutes)} · {_clip(first.label, 130)}")
            link = first.ref if first.ref.startswith("http") else None
            if link and group is ranked[0]:
                lines[-1] += f" ([timesheet]({link}))"
        if len(ranked) > TASKS_SHOWN:
            lines.append(f"  - and {len(ranked) - TASKS_SHOWN} more")

    # ---- hours by project
    lines += ["", "## Hours by project"]
    projects: dict[str | None, list[WorkEntry]] = defaultdict(list)
    for e in summary.entries:
        projects[project_of(e, issues)].append(e)
    if not projects:
        lines.append("- none")
    for code, rows in sorted(projects.items(), key=lambda kv: (kv[0] is None, -sum(e.minutes for e in kv[1]), str(kv[0]))):
        per_person = Counter()
        for e in rows:
            per_person[e.identity_display or e.identity] += e.minutes
        tasks = {key_of(e) or e.task_key or e.description[:40] for e in rows}
        who = ", ".join(f"{n} {_hours(m)}" for n, m in per_person.most_common(PEOPLE_SHOWN))
        more = f", and {len(per_person) - PEOPLE_SHOWN} more" if len(per_person) > PEOPLE_SHOWN else ""
        lines.append(f"- **{project_label(code)}**: {_hours(sum(e.minutes for e in rows))} by {_people(len(per_person))} on {_plural(len(tasks), 'task')} ({who}{more})")

    # ---- completed tasks
    finished = {k: info for k, info in issues.items() if info is not None and info.done}
    done: dict[str, list[WorkEntry]] = defaultdict(list)
    for e in summary.entries:
        key = key_of(e)
        if key in finished:
            done[key].append(e)
    lines += ["", f"## Tasks done in Jira that people logged time on ({len(done)})"]
    if not done:
        lines.append("- none")
    for key in sorted(done)[:DONE_SHOWN]:
        per_person = Counter()
        for e in done[key]:
            per_person[e.identity_display or e.identity] += e.minutes
        lines.append(f"- {key} {_clip(finished[key].title, 80)}: " + ", ".join(f"{n} {_hours(m)}" for n, m in per_person.most_common(PEOPLE_SHOWN)))
    if len(done) > DONE_SHOWN:
        lines.append(f"- and {len(done) - DONE_SHOWN} more")

    # ---- rows without a PBI
    no_pbi = [e for e in summary.entries if not e.task_key]
    if no_pbi:
        counts = Counter(e.identity_display or e.identity for e in no_pbi)
        lines += ["", f"## Rows with no PBI ({len(no_pbi)})", "The PBI cell is empty, so it is not clear which task or project the time was for. They are counted above."]
        lines += [f"- {n}: {_plural(c, 'row')}, {_hours(sum(e.minutes for e in no_pbi if (e.identity_display or e.identity) == n))}" for n, c in sorted(counts.items())]
    not_keys = [e for e in summary.entries if e.task_key and not e.project_key and project_of(e, issues) is None]
    if not_keys:
        lines += [
            "",
            f"## PBIs that do not name a Jira issue ({_plural(len(not_keys), 'row')})",
            "These are shown under no project, because only a PBI that is a Jira issue (such as RSA-42) says which project the time was for. Examples: "
            + ", ".join(sorted({e.task_key for e in not_keys if e.task_key})[:4]),
        ]

    # ---- timesheets not found, and rows that could not be read
    if summary.missing:
        lines += ["", f"## Timesheets not found ({len(summary.missing)})", "No timesheet file was found in their OneDrive, so nothing is known about their hours:"]
        lines += [f"- {n}" for n in summary.missing]
    if summary.problems:
        lines += ["", f"## Could not be read ({len(summary.problems)})", "These are not counted anywhere above, so the report is incomplete until they are fixed."]
        lines += [f"- {p.source}, {p.where}: {_clip(p.reason, 160)}" for p in summary.problems[:PROBLEMS_SHOWN]]
        if len(summary.problems) > PROBLEMS_SHOWN:
            lines.append(f"- and {len(summary.problems) - PROBLEMS_SHOWN} more")
    if summary.lookup_note:
        lines += ["", summary.lookup_note]
    return "\n".join(lines) + "\n"
