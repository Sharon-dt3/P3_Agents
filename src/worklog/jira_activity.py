"""A read-only summary of what happened in Jira over a period, today included: which projects moved, who changed what, how issues progressed,
who has what assigned, and the time logged.

The work-record reports answer "who recorded time". This answers the wider question "what is going on in Jira", because at DT3 most work shows up as issue
changes and very little as logged time. It reads only: the projects the account can browse, their issues with their change history and comments, and the
worklogs. Nothing is written to Jira.

What it can and cannot say, and the report says so too:
  * It sees what the account can see. A project the account cannot browse does not appear, and Jira gives no error for it.
  * "Progress" is the status each issue is in and the status changes in the period. It is not an estimate of how finished anything is.
  * A day is the project timezone's calendar day, taken from each change's own timestamp.
  * Changes made by apps and automations are shown under the app's name with "(app)", not hidden and not counted as a person.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from worklog.http import HttpClient, HttpError
from worklog.models import WorkEntry
from worklog.sources.base import SourceError
from worklog.sources.jira import JiraSettings, JiraSource, parse_jira_time

PAGE = 100
MAX_ISSUES = 20000
TO_DO, IN_PROGRESS, DONE = "To Do", "In Progress", "Done"
CATEGORY_NAMES = {"new": TO_DO, "indeterminate": IN_PROGRESS, "done": DONE}
STATUS_MOVES_SHOWN = 10
RESOLVED_SHOWN = 8
FIELDS_SHOWN = 4
ISSUE_FIELDS = "summary,status,assignee,created,updated,resolutiondate,project,comment"


@dataclass(frozen=True)
class Change:
    when: datetime
    author: str
    issue_key: str
    issue_title: str
    project: str
    field: str
    before: str
    after: str


@dataclass(frozen=True)
class IssueRow:
    key: str
    title: str
    project: str
    category: str  # To Do, In Progress or Done
    status: str
    assignee: str | None
    created: datetime
    resolved: datetime | None


@dataclass
class ProjectActivity:
    key: str
    name: str
    issues: list[IssueRow] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    comments: list[tuple[datetime, str, str]] = field(default_factory=list)  # when, author, issue key
    created: list[IssueRow] = field(default_factory=list)
    resolved: list[IssueRow] = field(default_factory=list)
    touched: set[str] = field(default_factory=set)

    @property
    def counts(self) -> dict[str, int]:
        c = Counter(i.category for i in self.issues)
        return {TO_DO: c[TO_DO], IN_PROGRESS: c[IN_PROGRESS], DONE: c[DONE]}

    @property
    def active(self) -> bool:
        return bool(self.changes or self.comments or self.created or self.resolved or self.counts[IN_PROGRESS])


@dataclass
class ActivitySummary:
    first_day: date
    last_day: date
    today: date
    as_of: datetime
    host: str
    timezone: str
    projects: list[ProjectActivity]
    time_entries: list[WorkEntry]  # in the period
    last_time_logged: WorkEntry | None  # the most recent worklog on any visible project, whenever it was


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


class JiraActivityReader:
    """Reads the activity. Raises SourceError when Jira cannot be read, so a half-read Jira is never summarised as if it were all of it."""

    def __init__(self, client: HttpClient, settings: JiraSettings) -> None:
        self._client = client
        self._s = settings
        self._zone = ZoneInfo(settings.timezone)
        self._api = f"/rest/api/{settings.api_version}"

    def read(self, first_day: date, last_day: date, *, now: datetime, only: tuple[str, ...] = ()) -> ActivitySummary:
        try:
            return self._read(first_day, last_day, now, only)
        except HttpError as exc:
            raise SourceError(self._explain(exc)) from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SourceError(f"Jira's reply was not in the expected shape ({type(exc).__name__}: {exc})") from None

    def _explain(self, exc: HttpError) -> str:
        if exc.status in (401, 403):
            return f"Jira refused access (HTTP {exc.status}). Check JIRA_EMAIL and JIRA_API_TOKEN, and that the account can browse the projects."
        return str(exc)

    # ---- reading

    def _read(self, first_day: date, last_day: date, now: datetime, only: tuple[str, ...]) -> ActivitySummary:
        names = self._projects()
        keys = [k for k in sorted(names) if not only or k in only]
        projects = {k: ProjectActivity(k, names[k]) for k in keys}
        if not keys:
            raise SourceError("this Jira account can browse no projects" + (f" among {', '.join(only)}" if only else ""))
        in_list = ", ".join(keys)

        for raw in self._search(f"project in ({in_list}) ORDER BY created ASC", ISSUE_FIELDS):
            row = self._row(raw)
            projects[row.project].issues.append(row)
            if first_day <= self._local(row.created) <= last_day:
                projects[row.project].created.append(row)
            if row.resolved and first_day <= self._local(row.resolved) <= last_day:
                projects[row.project].resolved.append(row)

        since = (first_day - timedelta(days=1)).isoformat()
        for raw in self._search(f'project in ({in_list}) AND updated >= "{since}" ORDER BY updated DESC', ISSUE_FIELDS, changelog=True):
            self._record_activity(raw, projects, first_day, last_day)

        settings = replace(self._s, project_keys=tuple(keys))
        wide = JiraSource(self._client, settings).read("activity", date(first_day.year - 1, 1, 1), last_day).entries
        in_period = [e for e in wide if first_day <= e.work_date <= last_day]
        latest = max(wide, key=lambda e: (e.work_date, e.recorded_at or datetime.min.replace(tzinfo=self._zone)), default=None)
        return ActivitySummary(first_day, last_day, now.astimezone(self._zone).date(), now, urlsplit(self._s.base_url).netloc, self._s.timezone, list(projects.values()), in_period, latest)

    def _projects(self) -> dict[str, str]:
        out: dict[str, str] = {}
        start = 0
        while True:
            data = self._client.get_json(f"{self._api}/project/search", params={"startAt": start, "maxResults": PAGE})
            for p in data["values"]:
                out[p["key"]] = p["name"]
            if data.get("isLast", True):
                return out
            start += len(data["values"])

    def _search(self, jql: str, fields: str, *, changelog: bool = False):
        token = None
        seen = 0
        while True:
            params: dict[str, Any] = {"jql": jql, "fields": fields, "maxResults": PAGE}
            if changelog:
                params["expand"] = "changelog"
            if token:
                params["nextPageToken"] = token
            data = self._client.get_json(f"{self._api}/search/jql", params=params)
            for issue in data["issues"]:
                seen += 1
                if seen > MAX_ISSUES:
                    raise SourceError(f"more than {MAX_ISSUES} issues; narrow it with --only")
                yield issue
            token = data.get("nextPageToken")
            if data.get("isLast", True) or not token:
                return

    def _local(self, moment: datetime) -> date:
        return moment.astimezone(self._zone).date()

    def _row(self, raw: dict[str, Any]) -> IssueRow:
        f = raw["fields"]
        status = f.get("status") or {}
        category = CATEGORY_NAMES.get(((status.get("statusCategory") or {}).get("key")), TO_DO)
        assignee = f.get("assignee")
        return IssueRow(
            key=raw["key"],
            title=str(f.get("summary") or "").strip(),
            project=f["project"]["key"],
            category=category,
            status=str(status.get("name") or ""),
            assignee=assignee.get("displayName") if assignee else None,
            created=parse_jira_time(f["created"]),
            resolved=parse_jira_time(f["resolutiondate"]) if f.get("resolutiondate") else None,
        )

    @staticmethod
    def _person(user: dict[str, Any] | None) -> str:
        user = user or {}
        name = str(user.get("displayName") or "unknown")
        return name if user.get("accountType", "atlassian") == "atlassian" else f"{name} (app)"

    def _record_activity(self, raw: dict[str, Any], projects: dict[str, ProjectActivity], first_day: date, last_day: date) -> None:
        row = self._row(raw)
        project = projects[row.project]
        for history in (raw.get("changelog") or {}).get("histories", []):
            when = parse_jira_time(history["created"])
            if not (first_day <= self._local(when) <= last_day):
                continue
            who = self._person(history.get("author"))
            for item in history.get("items", []):
                project.changes.append(Change(when, who, row.key, row.title, row.project, str(item.get("field")), str(item.get("fromString") or ""), str(item.get("toString") or "")))
            project.touched.add(row.key)
        for comment in ((raw["fields"].get("comment") or {}).get("comments") or []):
            when = parse_jira_time(comment["created"])
            if first_day <= self._local(when) <= last_day:
                project.comments.append((when, self._person(comment.get("author")), row.key))
                project.touched.add(row.key)


# ---- rendering


def _hours(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h}h {m}m" if h and m else (f"{h}h" if h else f"{m}m")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _top_fields(changes: list[Change]) -> str:
    counts = Counter(c.field for c in changes).most_common()
    shown = ", ".join(f"{name} {n}" for name, n in counts[:FIELDS_SHOWN])
    return shown + (f", and {len(counts) - FIELDS_SHOWN} more" if len(counts) > FIELDS_SHOWN else "")


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _expected_days(summary: ActivitySummary, working_days: tuple[str, ...], non_working: frozenset[date]) -> int:
    """Working days in the period that have started, so a Friday report on Thursday does not expect Friday's hours."""
    last = min(summary.last_day, summary.today)
    days = (summary.first_day + timedelta(days=n) for n in range((last - summary.first_day).days + 1))
    return sum(1 for d in days if WEEKDAYS[d.weekday()] in working_days and d not in non_working)


def _is_person(name: str) -> bool:
    return not name.endswith("(app)")


def render_activity(
    summary: ActivitySummary,
    zone: ZoneInfo | None = None,
    *,
    working_days: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri"),
    non_working_dates: frozenset[date] = frozenset(),
    expected_minutes: int = 480,
) -> str:
    zone = zone or ZoneInfo(summary.timezone)
    local = lambda m: m.astimezone(zone)
    span = _day(summary.first_day) if summary.first_day == summary.last_day else f"{_day(summary.first_day)} to {_day(summary.last_day)}"
    includes_today = summary.first_day <= summary.today <= summary.last_day
    lines = [
        f"**Jira activity: {span}**",
        "",
        (
            f"Read from {summary.host} at {local(summary.as_of):%H:%M} ({summary.timezone}){', today included' if includes_today else ''}. "
            f"This is what the Jira account used can see: {_plural(len(summary.projects), 'project')}. "
            "It shows who changed what and the status each issue is in; it does not measure how finished anything is."
        ),
    ]

    # effort logged in Jira, by person and project, and who was active
    logged: dict[tuple[str, str], int] = defaultdict(int)  # (person, project) -> minutes
    for e in summary.time_entries:
        logged[(e.identity_display or e.identity, e.project_key or "?")] += e.minutes
    activity: dict[tuple[str, str], int] = defaultdict(int)  # (person, project) -> changes and comments
    for pr in summary.projects:
        for ch in pr.changes:
            if _is_person(ch.author):
                activity[(ch.author, pr.key)] += 1
        for _, who_, _issue in pr.comments:
            if _is_person(who_):
                activity[(who_, pr.key)] += 1

    # ---- today
    if includes_today:
        lines += ["", f"## Today ({_day(summary.today)})"]
        by_person: dict[str, list[Change]] = defaultdict(list)
        comments: Counter[str] = Counter()
        for p in summary.projects:
            for c in p.changes:
                if local(c.when).date() == summary.today:
                    by_person[c.author].append(c)
            for when, who, _ in p.comments:
                if local(when).date() == summary.today:
                    comments[who] += 1
        people = sorted(set(by_person) | set(comments), key=lambda n: (-len(by_person.get(n, [])), n))
        if not people:
            lines.append("- No changes or comments in Jira today.")
        for name in people:
            changes = by_person.get(name, [])
            issues = {c.issue_key for c in changes}
            projs = sorted({c.project for c in changes})
            parts = []
            if changes:
                parts.append(f"{_plural(len(changes), 'change')} on {_plural(len(issues), 'issue')} in {', '.join(projs)} ({_top_fields(changes)})")
            if comments[name]:
                parts.append(_plural(comments[name], "comment"))
            lines.append(f"- **{name}**: " + "; ".join(parts))

    # ---- by project
    has_time = {proj for (_, proj), minutes in logged.items() if minutes}
    active = sorted((p for p in summary.projects if p.active or p.key in has_time), key=lambda p: (-len(p.changes), p.key))
    quiet = [p for p in summary.projects if p not in active]
    lines += ["", f"## Projects with activity ({len(active)} of {len(summary.projects)})"]
    if not active:
        lines.append("- None: no changes, comments, new or resolved issues, and nothing in progress.")
    for p in active:
        c = p.counts
        lines.append(f"- **{p.key}, {p.name}**: {_plural(len(p.issues), 'issue')} ({c[TO_DO]} to do, {c[IN_PROGRESS]} in progress, {c[DONE]} done)")
        movement = []
        if p.created:
            movement.append(f"{len(p.created)} created")
        if p.resolved:
            movement.append(f"{len(p.resolved)} resolved")
        if p.touched:
            movement.append(f"{len(p.touched)} touched")
        if movement:
            lines.append(f"  - In the period: {', '.join(movement)}")
        who: Counter[str] = Counter(ch.author for ch in p.changes)
        talked: Counter[str] = Counter(name for _, name, _ in p.comments)
        for name in sorted(set(who) | set(talked), key=lambda n: (-who.get(n, 0), n)):
            bits = [x for x in (_plural(who[name], "change") if who[name] else "", _plural(talked[name], "comment") if talked[name] else "") if x]
            fields = _top_fields([ch for ch in p.changes if ch.author == name])
            lines.append(f"  - {name}: {', '.join(bits)}" + (f" ({fields})" if fields else ""))
        here = {name: m for (name, proj), m in logged.items() if proj == p.key and m}
        busy = sorted({name for (name, proj) in activity if proj == p.key}, key=lambda n: (-activity[(n, p.key)], n))
        silent = [n for n in busy if n not in here]
        if here:
            said = ", ".join(f"{n} {_hours(m)}" for n, m in sorted(here.items(), key=lambda kv: (-kv[1], kv[0])))
            lines.append(f"  - Effort logged here: {said}" + (f"; active here without logging any: {', '.join(silent)}" if silent else ""))
        elif busy:
            lines.append(f"  - Effort logged here: none; active here without logging any: {', '.join(busy)}")
        else:
            lines.append("  - Effort logged here: none")
        workload: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for i in p.issues:
            if i.assignee and i.category != DONE:
                workload[i.assignee][0 if i.category == TO_DO else 1] += 1
        for name, (todo, doing) in sorted(workload.items(), key=lambda kv: (-sum(kv[1]), kv[0])):
            lines.append(f"  - {name} has {_plural(todo + doing, 'open issue')} assigned ({todo} to do, {doing} in progress)")
        moves = sorted((ch for ch in p.changes if ch.field == "status"), key=lambda ch: ch.when, reverse=True)
        for ch in moves[:STATUS_MOVES_SHOWN]:
            lines.append(f"  - {ch.issue_key} {ch.issue_title[:80]}: {ch.before} → {ch.after} ({ch.author}, {_day(local(ch.when).date())})")
        if len(moves) > STATUS_MOVES_SHOWN:
            lines.append(f"  - and {len(moves) - STATUS_MOVES_SHOWN} more status changes")
        for row in sorted(p.resolved, key=lambda r: r.resolved or r.created, reverse=True)[:RESOLVED_SHOWN]:
            lines.append(f"  - resolved {row.key} {row.title[:80]} ({_day(local(row.resolved).date())})")
        if len(p.resolved) > RESOLVED_SHOWN:
            lines.append(f"  - and {len(p.resolved) - RESOLVED_SHOWN} more resolved")
    if quiet:
        lines.append(f"- No activity in the period: {', '.join(f'{p.key} ({len(p.issues)})' for p in quiet)}")

    # ---- effort against the day, per person
    days = _expected_days(summary, working_days, non_working_dates)
    expected = days * expected_minutes
    people = sorted({n for (n, _) in activity} | {n for (n, _), m in logged.items() if m})
    lines += ["", "## Effort logged in Jira, against the day"]
    lines.append(
        f"Expected: {_hours(expected_minutes)} a day for {_plural(days, 'working day')} ({_hours(expected)}). Only time logged in Jira is counted here; hours kept in timesheets are not."
    )
    if not people:
        lines.append("- Nobody was active in Jira, and nobody logged time.")
    rows = []
    for name in people:
        total = sum(m for (n, _), m in logged.items() if n == name)
        busy_in = sorted({proj for (n, proj) in activity if n == name}, key=lambda proj: (-activity[(name, proj)], proj))
        rows.append((total, -sum(activity[(name, proj)] for proj in busy_in), name, busy_in))
    for total, _, name, busy_in in sorted(rows):
        gap = ""
        if expected and total < expected:
            gap = f" ({_hours(expected - total)} short)"
        elif expected and total > expected:
            gap = f" ({_hours(total - expected)} over)"
        where = sorted(((proj, m) for (n, proj), m in logged.items() if n == name and m), key=lambda x: (-x[1], x[0]))
        if where:
            detail = ": " + ", ".join(f"{proj} {_hours(m)}" for proj, m in where)
        elif busy_in:
            n_changes = sum(activity[(name, proj)] for proj in busy_in)
            detail = f". Active in {', '.join(busy_in)} ({_plural(n_changes, 'change')} and comments) but no effort logged"
        else:
            detail = ""
        lines.append(f"- **{name}**: {_hours(total) if total else '0m'} logged of {_hours(expected)} expected{gap}{detail}")

    # ---- time logged
    lines += ["", "## Time logged in Jira"]
    if not summary.time_entries:
        lines.append("- Nobody logged time in this period.")
        last = summary.last_time_logged
        if last:
            lines.append(f"- The most recent time logged on any visible project was on {_day(last.work_date)} {last.work_date.year} ({last.project_key}).")
    else:
        by_key: dict[tuple[str, str], list[WorkEntry]] = defaultdict(list)
        for e in summary.time_entries:
            by_key[(e.identity_display or e.identity, e.project_key or "?")].append(e)
        for (name, proj), entries in sorted(by_key.items(), key=lambda kv: (-sum(e.minutes for e in kv[1]), kv[0])):
            per_day: dict[date, int] = defaultdict(int)
            for e in entries:
                per_day[e.work_date] += e.minutes
            days = " · ".join(f"{_day(d)} {_hours(m)}" for d, m in sorted(per_day.items()))
            lines.append(f"- **{name}** in {proj}: {_hours(sum(e.minutes for e in entries))} on {_plural(len({e.task_key for e in entries}), 'issue')} ({days})")
    return "\n".join(lines) + "\n"
