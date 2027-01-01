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
from urllib.parse import quote, urlsplit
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
REMOVED_SHOWN = 10
TIME_FIELDS = ("timespent", "timeestimate")
PATH_SHOWN = 4  # statuses in one issue's path; a longer one shows where it began and its last move
MAX_LINK_KEYS = 100  # a link that lists issues by key stays short enough for a chat message; a longer list is left as plain text rather than cut
MESSAGE_BUDGET = 20000  # characters; a Teams message holds about 28 KB, so a report over this gives up its longest links first (see render_activity)
SMALLER_LINK_LISTS = (MAX_LINK_KEYS, 25, 0)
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

    removed: list[tuple[str, str]] = field(default_factory=list)  # key and title: there at the last report, not now

    @property
    def moved(self) -> bool:
        """Something happened here in the period. Work that is only sitting in progress is not something happening."""
        return bool(self.changes or self.comments or self.created or self.resolved or self.removed)


@dataclass(frozen=True)
class Flavour:
    """How the report talks about its tracker. The default is Jira; the Azure DevOps activity report uses the same report with its own words and links."""

    tracker: str = "Jira"  # the name of the issue-tracking system the report is about (not a model's system prompt)
    item: str = "issue"  # what one thing in the system is called
    links: str = "jira"  # which kind of address the report's links are: jira, or azure_devops
    effort_note: str = ""  # said under the effort headings: how this system's hours were arrived at


JIRA = Flavour()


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
    flavour: Flavour = JIRA
    problems: list[str] = field(default_factory=list)  # what could not be read or counted; a report with any is incomplete
    base_url: str = ""  # where links point, for a system whose address has more than a host (Azure DevOps: https://dev.azure.com/org)
    compared_with: date | None = None  # the day of the report this one looked back to for items no longer there


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def items_by_project(summary: ActivitySummary) -> dict[str, dict[str, str]]:
    """Every item the report read, by project, with its title: what the next report compares itself with."""
    return {p.key: {row.key: row.title for row in p.issues} for p in summary.projects}


def mark_removed(summary: ActivitySummary, since: date | None, gone: dict[str, dict[str, str]]) -> None:
    summary.compared_with = since
    for project in summary.projects:
        project.removed = sorted(gone.get(project.key, {}).items(), key=lambda item: _key_order(item[0]))


def _as_done(items: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """The changes a person made in one edit, from the fields Jira records for it: (field, before, after). Logging time also rewrites the time spent and
    remaining, and closing an issue also sets its resolution: each is one change, not two or three."""
    named = {str(item.get("field")) for item in items}
    implied = set(TIME_FIELDS if "WorklogId" in named else ()) | ({"resolution"} if "status" in named else set())
    return [
        ("time logged" if item.get("field") == "WorklogId" else str(item.get("field")), str(item.get("fromString") or ""), str(item.get("toString") or ""))
        for item in items
        if str(item.get("field")) not in implied
    ]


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
            for name, before, after in _as_done(history.get("items", [])):
                project.changes.append(Change(when, who, row.key, row.title, row.project, name, before, after))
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


def _status_moves(changes: list[Change]) -> list[list[Change]]:
    """The status changes of each item together, oldest first, so one that moved twice reads as one path. The item moved last comes first."""
    by_item: dict[str, list[Change]] = defaultdict(list)
    for change in sorted(changes, key=lambda ch: ch.when):
        if change.field == "status":
            by_item[change.issue_key].append(change)
    return sorted(by_item.values(), key=lambda moves: moves[-1].when, reverse=True)


def _path(moves: list[Change]) -> str:
    statuses = [moves[0].before, *(change.after for change in moves)]
    if len(statuses) > PATH_SHOWN:
        statuses = [statuses[0], "…", *statuses[-2:]]
    return " → ".join(statuses)


def _is_person(name: str) -> bool:
    return not name.endswith("(app)")


PROBLEMS_SHOWN = 10


def _key_order(key: str) -> tuple[str, int]:
    project, _, number = key.rpartition("-")
    return project, int(number) if number.isdigit() else 0


class _Links:
    """Markdown links into Jira, so every project, issue and count in the report opens the thing it names. A count links to a search for exactly the issues
    it counts (by key, or by project and status), never to a looser search that would show a different number. A list of more than MAX_LINK_KEYS issues is
    left as plain text. Links only read: they open Jira pages and change nothing."""

    def __init__(self, host: str, max_keys: int = MAX_LINK_KEYS) -> None:
        self.base = f"https://{host}"
        self.max_keys = max_keys

    def project(self, key: str) -> str:
        if key in ("", "?"):  # time whose project the source did not name: shown as it is, not linked to a page that does not exist
            return key
        return f"[{key}]({self.base}/browse/{key})"

    def issue(self, key: str) -> str:
        return f"[{key}]({self.base}/browse/{key})"

    def search(self, text: str, jql: str) -> str:
        return f"[{text}]({self.base}/issues/?jql={quote(jql, safe='')})"

    def issues(self, text: str, keys: Any) -> str:
        wanted = sorted({k for k in keys if k}, key=_key_order)
        if not wanted or len(wanted) > self.max_keys:
            return text
        return self.search(text, f"key in ({','.join(wanted)}) ORDER BY key ASC")

    def status(self, text: str, project: str, category: str | None, count: int, keys: Any = None) -> str:
        if not count:
            return text
        return self.search(text, f"project = {project}" + (f' AND statusCategory = "{category}"' if category else ""))


class _AzureLinks(_Links):
    """The same links for Azure DevOps: a project opens its page, a work item opens the item, and a count opens a query for exactly the work items it counts.

    The query address carries the query itself (`_queries/query/?wiql=...`), so nothing has to be saved in Azure DevOps first. A count is listed by work item
    number, never by a looser filter that would show a different number, and a list of more than max_keys items stays plain text. The whole project, which is
    not a list, opens a query on the project. Links only open pages; nothing is changed in Azure DevOps."""

    COLUMNS = "[System.Id], [System.WorkItemType], [System.Title], [System.State], [System.AssignedTo]"

    def __init__(self, base_url: str, max_keys: int = MAX_LINK_KEYS, default_project: str | None = None) -> None:
        self.base = base_url.rstrip("/")
        self.max_keys = max_keys
        self.default_project = default_project

    def project(self, key: str) -> str:
        if key in ("", "?"):
            return key
        return f"[{key}]({self.base}/{quote(key, safe='')})"

    def issue(self, key: str) -> str:
        return f"[#{key}]({self.base}/_workitems/edit/{key})"

    def _query(self, text: str, project: str, where: str) -> str:
        wiql = f"SELECT {self.COLUMNS} FROM WorkItems WHERE {where} ORDER BY [System.Id]"
        return f"[{text}]({self.base}/{quote(project, safe='')}/_queries/query/?wiql={quote(wiql, safe='')})"

    def _by_number(self, text: str, project: str | None, keys: Any) -> str:
        numbers = sorted({int(k) for k in keys if str(k).isdigit()})  # only whole numbers ever reach the query
        if not project or not numbers or len(numbers) > self.max_keys:
            return text
        return self._query(text, project, f"[System.Id] IN ({','.join(str(n) for n in numbers)})")

    def issues(self, text: str, keys: Any) -> str:
        return self._by_number(text, self.default_project, keys)

    def status(self, text: str, project: str, category: str | None, count: int, keys: Any = None) -> str:
        if not count:
            return text
        if category is None:
            return self._query(text, project, "[System.TeamProject] = '" + project.replace("'", "''") + "'")
        return text if keys is None else self._by_number(text, project, keys)


def render_activity(
    summary: ActivitySummary,
    zone: ZoneInfo | None = None,
    *,
    working_days: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri"),
    non_working_dates: frozenset[date] = frozenset(),
    expected_minutes: int = 480,
    max_link_keys: int | None = None,
) -> str:
    """The report text. Its links open Jira pages and searches. A report over MESSAGE_BUDGET characters is made again with shorter lists of issues behind
    its counts (then none), so the wording is never cut to fit and the short links (projects, single issues, status counts) always stay."""
    if max_link_keys is None:
        for limit in SMALLER_LINK_LISTS:
            text = render_activity(
                summary, zone, working_days=working_days, non_working_dates=non_working_dates, expected_minutes=expected_minutes, max_link_keys=limit
            )
            if len(text) <= MESSAGE_BUDGET:
                break
        return text
    zone = zone or ZoneInfo(summary.timezone)
    local = lambda m: m.astimezone(zone)
    span = _day(summary.first_day) if summary.first_day == summary.last_day else f"{_day(summary.first_day)} to {_day(summary.last_day)}"
    includes_today = summary.first_day <= summary.today <= summary.last_day
    fl = summary.flavour
    links = _AzureLinks(summary.base_url, max_link_keys, summary.projects[0].key if summary.projects else None) if fl.links == "azure_devops" else _Links(summary.host, max_link_keys)
    lines = [
        f"**{fl.tracker} activity: {span}**",
        "",
        (
            f"Read from {summary.host} at {local(summary.as_of):%H:%M} ({summary.timezone}){', today included' if includes_today else ''}. "
            f"This is what the {fl.tracker} account used can see: {_plural(len(summary.projects), 'project')}. "
            f"It shows who changed what and the status each {fl.item} is in; it does not measure how finished anything is."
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
        commented_on: dict[str, set[str]] = defaultdict(set)
        for p in summary.projects:
            for c in p.changes:
                if local(c.when).date() == summary.today:
                    by_person[c.author].append(c)
            for when, who, issue in p.comments:
                if local(when).date() == summary.today:
                    comments[who] += 1
                    commented_on[who].add(issue)
        people = sorted(set(by_person) | set(comments), key=lambda n: (-len(by_person.get(n, [])), n))
        if not people:
            lines.append(f"- No changes or comments in {fl.tracker} today.")
        for name in people:
            changes = by_person.get(name, [])
            issues = {c.issue_key for c in changes}
            projs = sorted({c.project for c in changes})
            parts = []
            if changes:
                parts.append(
                    f"{_plural(len(changes), 'change')} on {links.issues(_plural(len(issues), fl.item), issues)} in {', '.join(links.project(x) for x in projs)} ({_top_fields(changes)})"
                )
            if comments[name]:
                parts.append(links.issues(_plural(comments[name], "comment"), commented_on[name]))
            lines.append(f"- **{name}**: " + "; ".join(parts))

    # ---- by project
    has_time = {proj for (_, proj), minutes in logged.items() if minutes}
    busiest = sorted(summary.projects, key=lambda p: (-len(p.changes), p.key))
    active = [p for p in busiest if p.moved or p.key in has_time]
    waiting = [p for p in busiest if p not in active and p.counts[IN_PROGRESS]]
    quiet = [p for p in summary.projects if p not in active and p not in waiting]
    lines += ["", f"## Projects with activity ({len(active)} of {len(summary.projects)})"]
    if not active:
        lines.append("- None: no changes, comments, new or resolved issues.")
    for p in active + waiting:
        if waiting and p is waiting[0]:
            lines += ["", f"## Work in progress, nothing changed ({_plural(len(waiting), 'project')})"]
        c = p.counts
        mix = ", ".join(
            links.status(f"{c[cat]} {label}", p.key, cat, c[cat], [r.key for r in p.issues if r.category == cat]) for cat, label in ((TO_DO, "to do"), (IN_PROGRESS, "in progress"), (DONE, "done"))
        )
        title = links.project(p.key) if p.key == p.name else f"{links.project(p.key)}, {p.name}"
        lines.append(f"- **{title}**: {links.status(_plural(len(p.issues), fl.item), p.key, None, len(p.issues))} ({mix})")
        movement = []
        if p.created:
            movement.append(links.issues(f"{len(p.created)} created", [r.key for r in p.created]))
        if p.resolved:
            movement.append(links.issues(f"{len(p.resolved)} resolved", [r.key for r in p.resolved]))
        if p.touched:
            movement.append(links.issues(f"{len(p.touched)} touched", p.touched))
        if movement:
            lines.append(f"  - In the period: {', '.join(movement)}")
        if p.removed:
            named = [f"{'#' if key.isdigit() else ''}{key} {title[:60]}" for key, title in p.removed[:REMOVED_SHOWN]]
            more = f"; and {len(p.removed) - REMOVED_SHOWN} more" if len(p.removed) > REMOVED_SHOWN else ""
            lines.append(f"  - {len(p.removed)} no longer in {fl.tracker} since the report of {_day(summary.compared_with)} (deleted or moved): {'; '.join(named)}{more}")
        who: Counter[str] = Counter(ch.author for ch in p.changes)
        talked: Counter[str] = Counter(name for _, name, _ in p.comments)
        for name in sorted(set(who) | set(talked), key=lambda n: (-who.get(n, 0), n)):
            changed = {ch.issue_key for ch in p.changes if ch.author == name}
            discussed = {issue for _, who_, issue in p.comments if who_ == name}
            bits = [
                x
                for x in (
                    links.issues(_plural(who[name], "change"), changed) if who[name] else "",
                    links.issues(_plural(talked[name], "comment"), discussed) if talked[name] else "",
                )
                if x
            ]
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
        open_keys: dict[str, list[str]] = defaultdict(list)
        for i in p.issues:
            if i.assignee and i.category != DONE:
                workload[i.assignee][0 if i.category == TO_DO else 1] += 1
                open_keys[i.assignee].append(i.key)
        for name, (todo, doing) in sorted(workload.items(), key=lambda kv: (-sum(kv[1]), kv[0])):
            lines.append(f"  - {name} has {links.issues(_plural(todo + doing, 'open ' + fl.item), open_keys[name])} assigned ({todo} to do, {doing} in progress)")
        moved = _status_moves(p.changes)
        for moves in moved[:STATUS_MOVES_SHOWN]:
            latest = moves[-1]
            path = _path(moves)
            movers = ", ".join(dict.fromkeys(ch.author for ch in moves))
            lines.append(f"  - {links.issue(latest.issue_key)} {latest.issue_title[:80]}: {path} ({movers}, {_day(local(latest.when).date())})")
        unlisted = sum(len(moves) for moves in moved[STATUS_MOVES_SHOWN:])
        if unlisted:
            lines.append(f"  - and {unlisted} more status changes")
        listed = {moves[-1].issue_key for moves in moved[:STATUS_MOVES_SHOWN]}
        finished = sorted((r for r in p.resolved if r.key not in listed), key=lambda r: r.resolved or r.created, reverse=True)
        for row in finished[:RESOLVED_SHOWN]:
            lines.append(f"  - resolved {links.issue(row.key)} {row.title[:80]} ({_day(local(row.resolved).date())})")
        if len(finished) > RESOLVED_SHOWN:
            lines.append(f"  - and {len(finished) - RESOLVED_SHOWN} more resolved")
    if quiet:
        lines.append(f"- No activity in the period: {', '.join(f'{links.project(p.key)} ({len(p.issues)})' for p in quiet)}")

    # ---- effort against the day, per person
    days = _expected_days(summary, working_days, non_working_dates)
    expected = days * expected_minutes
    people = sorted({n for (n, _) in activity} | {n for (n, _), m in logged.items() if m})
    lines += ["", f"## Effort logged in {fl.tracker}, against the day"]
    lines.append(
        f"Expected: {_hours(expected_minutes)} a day for {_plural(days, 'working day')} ({_hours(expected)}). Only time logged in {fl.tracker} is counted here."
        + (f" {fl.effort_note}" if fl.effort_note else "")
    )
    if not people:
        lines.append(f"- Nobody was active in {fl.tracker}, and nobody logged time.")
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
            detail = ": " + ", ".join(f"{links.project(proj)} {_hours(m)}" for proj, m in where)
        elif busy_in:
            n_changes = sum(activity[(name, proj)] for proj in busy_in)
            detail = f". Active in {', '.join(links.project(x) for x in busy_in)} ({_plural(n_changes, 'change')} and comments) but no effort logged"
        else:
            detail = ""
        lines.append(f"- **{name}**: {_hours(total) if total else '0m'} logged of {_hours(expected)} expected{gap}{detail}")

    # ---- time logged
    lines += ["", f"## Time logged in {fl.tracker}"]
    if not summary.time_entries:
        lines.append("- Nobody logged time in this period.")
        last = summary.last_time_logged
        if last:
            when = f"{_day(last.work_date)} {last.work_date.year}"
            if last.ref.startswith(("http://", "https://")):
                when = f"[{when}]({last.ref})"
            where = f" ({links.project(last.project_key)})" if last.project_key else ""
            lines.append(f"- The most recent time logged on any visible project was on {when}{where}.")
    else:
        by_key: dict[tuple[str, str], list[WorkEntry]] = defaultdict(list)
        for e in summary.time_entries:
            by_key[(e.identity_display or e.identity, e.project_key or "?")].append(e)
        for (name, proj), entries in sorted(by_key.items(), key=lambda kv: (-sum(e.minutes for e in kv[1]), kv[0])):
            per_day: dict[date, int] = defaultdict(int)
            for e in entries:
                per_day[e.work_date] += e.minutes
            days = " · ".join(f"{_day(d)} {_hours(m)}" for d, m in sorted(per_day.items()))
            issues_logged = links.issues(_plural(len({e.task_key for e in entries}), fl.item), {e.task_key for e in entries})
            lines.append(f"- **{name}** in {links.project(proj)}: {_hours(sum(e.minutes for e in entries))} on {issues_logged} ({days})")

    # ---- what could not be counted
    if summary.problems:
        lines += ["", "## Not counted: this report is incomplete"]
        lines.append(f"- {_plural(len(summary.problems), 'thing')} could not be read or turned into time, so the figures above may be low:")
        lines += [f"  - {text}" for text in summary.problems[:PROBLEMS_SHOWN]]
        if len(summary.problems) > PROBLEMS_SHOWN:
            lines.append(f"  - and {len(summary.problems) - PROBLEMS_SHOWN} more")
    return "\n".join(lines) + "\n"
