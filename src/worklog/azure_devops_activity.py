"""A read-only summary of what happened in Azure DevOps over a period, today included: which projects moved, who changed what, how work items progressed, who has
what assigned, and the time recorded. It is the Jira activity report for an organisation that tracks its work in Azure DevOps, and it is rendered by the same
code (jira_activity.render_activity), so the two read alike. Nothing is written to Azure DevOps.

STATUS: written against Azure DevOps REST 7.1's documented shapes and tested against a simulated Azure DevOps. It has NOT yet been run against a real DT3
organisation, because no organisation, project or token has been given. The assumptions that could be wrong, for scripts/azure_devops_activity_report.py (and
scripts/worklog_check_azure_devops.py) to confirm:

  1. `GET {org}/_apis/projects` lists the projects the token can see, paged with $top and $skip, as {"value": [{"name": ...}]}. A token without the
     "Project and Team: Read" scope cannot list them; name the projects in the project file instead and the call is not made.
  2. `GET {org}/{project}/_apis/wit/workitemtypes` lists each work item type with its states and each state's category (Proposed, InProgress, Resolved,
     Completed, Removed). Without it the state names are grouped by common words (New and To Do, Active and Doing, Closed and Done).
  3. `POST {org}/{project}/_apis/wit/wiql` for all of a project's work items answers {"workItems": [{"id": n}]}, up to 20,000 of them.
  4. `POST {org}/{project}/_apis/wit/workitemsbatch` takes 200 ids and these fields, and returns an identity as {"displayName", "uniqueName"}.
  5. `GET {org}/{project}/_apis/wit/workitems/{id}/updates` lists each edit with `revisedBy` and only the fields that changed. Revision 1 is the creation, whose
     fields are all "changed" from nothing, so it is not counted as a change. A new comment in the discussion arrives as a change to System.History.

What it can and cannot say, and the report says so too:
  * It sees what the token can see. A project the token cannot see does not appear.
  * "Progress" is the state each work item is in and the state changes in the period. It is not an estimate of how finished anything is.
  * Time is DERIVED, the same way as the time source: from the change in Completed Work at each edit. The person is whoever made the edit and the day is the day
    of the edit. A correction that lowers Completed Work, or one edit adding a very large amount, is not turned into time and is listed as "not counted", which
    makes the report incomplete.
  * Only time recorded in the period is read, so the report cannot say when anyone last recorded time before it.
  * A day is the project's timezone calendar day, taken from each change's own timestamp.
  * Changes by an account that is not a person (a build service has no email address) are shown under its name with "(app)".
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from worklog.http import HttpClient, HttpError
from worklog.jira_activity import (
    DONE,
    IN_PROGRESS,
    TO_DO,
    ActivitySummary,
    Change,
    Flavour,
    IssueRow,
    ProjectActivity,
)
from worklog.models import WorkEntry
from worklog.sources.azure_devops import (
    BATCH_SIZE,
    AzureDevOpsSettings,
    AzureDevOpsSource,
    _wiql_literal,
    parse_ado_time,
)
from worklog.sources.base import SourceError

AZURE_DEVOPS = Flavour(
    tracker="Azure DevOps",
    item="work item",
    links="azure_devops",
    effort_note=(
        "Azure DevOps keeps one running total of Completed Work per work item, so these hours are worked out from each edit to it: the person is whoever made the "
        "edit and the day is the day of the edit, which is not necessarily who did the work or when."
    ),
)

PAGE = 100
MAX_ITEMS_PER_PROJECT = 20000  # Azure DevOps refuses a WIQL query that returns more
VALUE_SHOWN = 200
ITEM_FIELDS = [
    "System.Id",
    "System.Title",
    "System.WorkItemType",
    "System.State",
    "System.AssignedTo",
    "System.CreatedDate",
    "System.ChangedDate",
    "Microsoft.VSTS.Common.ClosedDate",
    "Microsoft.VSTS.Common.ResolvedDate",
    "Microsoft.VSTS.Common.StateChangeDate",
]
# Azure DevOps calls the finished category "Completed" (confirmed against a real organisation on 2026-11-16, where Agile's Closed state is Completed).
# "Complete" is kept in case another version of the API spells it that way.
CATEGORY_OF_STATE_CATEGORY = {"Proposed": TO_DO, "InProgress": IN_PROGRESS, "Resolved": DONE, "Completed": DONE, "Complete": DONE}
REMOVED = "Removed"
TO_DO_WORDS = {"new", "to do", "todo", "proposed", "approved", "open", "backlog", "ready", "design"}
IN_PROGRESS_WORDS = {"active", "doing", "in progress", "committed", "in review", "in test", "development"}
DONE_WORDS = {"done", "closed", "resolved", "completed", "complete"}
REMOVED_WORDS = {"removed"}

# fields Azure DevOps rewrites on every edit, which say nothing about what a person did
NOISE_FIELDS = frozenset(
    {
        "System.Rev",
        "System.AuthorizedDate",
        "System.RevisedDate",
        "System.ChangedDate",
        "System.ChangedBy",
        "System.AuthorizedAs",
        "System.Watermark",
        "System.PersonId",
        "System.CommentCount",
        "Microsoft.VSTS.Common.StateChangeDate",
        "Microsoft.VSTS.Common.ActivatedDate",
        "Microsoft.VSTS.Common.ActivatedBy",
        "Microsoft.VSTS.Common.ResolvedDate",
        "Microsoft.VSTS.Common.ResolvedBy",
        "Microsoft.VSTS.Common.ClosedDate",
        "Microsoft.VSTS.Common.ClosedBy",
    }
)
# Azure DevOps moves a card to the board column that matches its new state by itself, and keeps an extension marker (a long GUID in its name) beside it.
# Both say nothing about what a person did. A column on its own, with no state change in the same edit, is a person moving a card and still counts.
BOARD_COLUMN_FIELDS = frozenset({"System.BoardColumn", "System.BoardColumnDone"})
EXTENSION_MARKER_PREFIX = "WEF_"
COMMENT_FIELD = "System.History"
FIELD_NAMES = {
    "System.State": "status",
    "System.AssignedTo": "assignee",
    "System.Title": "title",
    "System.Description": "description",
    "System.IterationPath": "iteration",
    "System.AreaPath": "area",
    "System.Tags": "tags",
    "System.Reason": "reason",
    "Microsoft.VSTS.Scheduling.CompletedWork": "completed work",
    "Microsoft.VSTS.Scheduling.RemainingWork": "remaining work",
    "Microsoft.VSTS.Scheduling.OriginalEstimate": "original estimate",
    "Microsoft.VSTS.Common.AcceptanceCriteria": "acceptance criteria",
    "Microsoft.VSTS.Common.Priority": "priority",
}


def _field_name(field: str) -> str:
    return FIELD_NAMES.get(field) or field.rsplit(".", 1)[-1]


def _identity(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class AzureDevOpsActivityReader:
    """Reads the activity. Raises SourceError when Azure DevOps cannot be read, so a half-read organisation is never summarised as if it were all of it. A project
    the token cannot open, and time that cannot be counted, do not stop the read: they are listed in the report, which is then incomplete."""

    def __init__(self, client: HttpClient, settings: AzureDevOpsSettings) -> None:
        self._client = client
        self._s = settings
        self._zone = ZoneInfo(settings.timezone)
        self._org = settings.organization_url.rstrip("/")

    def read(self, first_day: date, last_day: date, *, now: datetime, only: tuple[str, ...] = ()) -> ActivitySummary:
        try:
            return self._read(first_day, last_day, now, only)
        except HttpError as exc:
            raise SourceError(self._explain(exc)) from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SourceError(f"Azure DevOps' reply was not in the expected shape ({type(exc).__name__}: {exc})") from None

    def _explain(self, exc: HttpError) -> str:
        if exc.status == 401:
            return f"Azure DevOps rejected the credentials (HTTP 401). Check {self._s.token_secret} and that the token has not expired."
        if exc.status == 403:
            return "Azure DevOps refused access (HTTP 403). The token needs Work Items: Read, and Project and Team: Read to list the projects."
        if exc.status == 404:
            return "Azure DevOps did not find the organisation or endpoint (HTTP 404). Check the organisation URL."
        return str(exc)

    # ---- reading

    def _read(self, first_day: date, last_day: date, now: datetime, only: tuple[str, ...]) -> ActivitySummary:
        names = [n for n in self._project_names() if not only or n in only]
        if not names:
            raise SourceError("this Azure DevOps token can see no projects" + (f" among {', '.join(only)}" if only else ""))
        projects: list[ProjectActivity] = []
        entries: list[WorkEntry] = []
        problems: list[str] = []
        for name in names:
            try:
                project, found, trouble = self._read_project(name, first_day, last_day)
            except HttpError as exc:
                if exc.status in (403, 404):
                    problems.append(f"project {name}: it cannot be read (HTTP {exc.status}), so it is missing from this report")
                    continue
                raise
            projects.append(project)
            entries += found
            problems += trouble
        in_period = sorted((e for e in entries if first_day <= e.work_date <= last_day), key=lambda e: (e.work_date, e.entry_id))
        if not projects:
            raise SourceError("none of the Azure DevOps projects could be read: " + "; ".join(problems))
        host = self._org.split("://", 1)[-1]
        return ActivitySummary(
            first_day,
            last_day,
            now.astimezone(self._zone).date(),
            now,
            host,
            self._s.timezone,
            projects,
            in_period,
            None,
            flavour=AZURE_DEVOPS,
            problems=problems,
            base_url=self._org,
        )

    def _project_names(self) -> list[str]:
        named = list(self._s.projects) or ([self._s.project] if self._s.project else [])
        if named:
            return named
        names: list[str] = []
        skip = 0
        while True:
            data = self._client.get_json(f"{self._org}/_apis/projects", params={"api-version": self._s.api_version, "$top": PAGE, "$skip": skip})
            page = [str(p["name"]) for p in data["value"]]
            names += page
            if len(page) < PAGE:
                return sorted(names)
            skip += PAGE

    def _url(self, project: str, path: str) -> str:
        return f"{self._org}/{quote(project, safe='')}/_apis/{path.lstrip('/')}"

    def _params(self, **extra: Any) -> dict[str, Any]:
        return {"api-version": self._s.api_version, **extra}

    def _categories(self, project: str, problems: list[str]) -> dict[tuple[str, str], str | None]:
        """(work item type, state) -> To Do, In Progress, Done, or None for a removed state."""
        out: dict[tuple[str, str], str | None] = {}
        try:
            data = self._client.get_json(self._url(project, "wit/workitemtypes"), params=self._params())
        except HttpError as exc:
            if exc.status in (401, 403, 404):
                problems.append(f"project {project}: the work item states could not be read (HTTP {exc.status}), so they are grouped by their names")
                return out
            raise
        for kind in data["value"]:
            for state in kind.get("states") or []:
                category = str(state.get("category") or "")
                out[(str(kind["name"]), str(state["name"]))] = None if category == REMOVED else CATEGORY_OF_STATE_CATEGORY.get(category)
        return out

    @staticmethod
    def _category(kind: str, state: str, known: dict[tuple[str, str], str | None]) -> str | None:
        if (kind, state) in known:
            return known[(kind, state)] or None
        word = state.strip().lower()
        if word in REMOVED_WORDS:
            return None
        if word in DONE_WORDS:
            return DONE
        if word in IN_PROGRESS_WORDS:
            return IN_PROGRESS
        return TO_DO

    def _all_ids(self, project: str) -> list[int]:
        query = "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project"
        if self._s.area_path:
            query += f" AND [System.AreaPath] UNDER '{_wiql_literal(self._s.area_path)}'"
        try:
            reply = self._client.request("POST", self._url(project, "wit/wiql"), params=self._params(), json={"query": query}).json()
        except HttpError as exc:
            if exc.status == 400:
                raise SourceError(
                    f"project {project} has more work items than Azure DevOps will list in one query ({MAX_ITEMS_PER_PROJECT:,}); name an area_path to narrow it"
                ) from None
            raise
        ids = sorted({int(item["id"]) for item in reply["workItems"]})
        if len(ids) >= MAX_ITEMS_PER_PROJECT:
            raise SourceError(f"project {project} has {len(ids):,} work items, the most Azure DevOps will list in one query; name an area_path to narrow it")
        return ids

    def _fields(self, project: str, ids: list[int]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for start in range(0, len(ids), BATCH_SIZE):
            body = {"ids": ids[start : start + BATCH_SIZE], "fields": ITEM_FIELDS}
            rows += self._client.request("POST", self._url(project, "wit/workitemsbatch"), params=self._params(), json=body).json()["value"]
        return rows

    def _local(self, moment: datetime) -> date:
        return moment.astimezone(self._zone).date()

    def _row(self, project: str, raw: dict[str, Any], known: dict[tuple[str, str], str | None]) -> tuple[IssueRow, datetime] | None:
        f = raw["fields"]
        kind, state = str(f.get("System.WorkItemType") or ""), str(f.get("System.State") or "")
        category = self._category(kind, state, known)
        if category is None:  # removed work items are not part of the project's work
            return None
        assigned = _identity(f.get("System.AssignedTo"))
        resolved = None
        if category == DONE:
            stamp = f.get("Microsoft.VSTS.Common.ClosedDate") or f.get("Microsoft.VSTS.Common.ResolvedDate") or f.get("Microsoft.VSTS.Common.StateChangeDate")
            resolved = parse_ado_time(str(stamp)) if stamp else None
        row = IssueRow(
            key=str(raw["id"]),
            title=str(f.get("System.Title") or "").strip(),
            project=project,
            category=category,
            status=state,
            assignee=str(assigned.get("displayName") or "") or None,
            created=parse_ado_time(str(f["System.CreatedDate"])),
            resolved=resolved,
        )
        return row, parse_ado_time(str(f["System.ChangedDate"]))

    def _read_project(self, name: str, first_day: date, last_day: date) -> tuple[ProjectActivity, list[WorkEntry], list[str]]:
        problems: list[str] = []
        known = self._categories(name, problems)
        project = ProjectActivity(name, name)
        source = AzureDevOpsSource(self._client, replace(self._s, project=name))
        since = datetime.combine(first_day, time.min, tzinfo=self._zone) - timedelta(days=1)
        changed: list[IssueRow] = []
        kinds: dict[str, str] = {}
        for raw in self._fields(name, self._all_ids(name)):
            built = self._row(name, raw, known)
            if built is None:
                continue
            row, changed_at = built
            kinds[row.key] = str(raw["fields"].get("System.WorkItemType") or "Work item")
            project.issues.append(row)
            if first_day <= self._local(row.created) <= last_day:
                project.created.append(row)
            if row.resolved and first_day <= self._local(row.resolved) <= last_day:
                project.resolved.append(row)
            if changed_at >= since:
                changed.append(row)
        if len(changed) > self._s.max_work_items:
            raise SourceError(f"{len(changed)} work items in {name} changed in the period, more than the {self._s.max_work_items} this reader will go through; narrow it with an area path")

        entries: list[WorkEntry] = []
        for row in changed:
            updates = source.updates_of(int(row.key))
            if updates is None:
                problems.append(f"work item {row.key}: its history cannot be read (deleted, or the token cannot see it)")
                continue
            self._record(project, row, updates, first_day, last_day, source)
            found, trouble = source.entries_from_updates(int(row.key), kinds.get(row.key, "Work item"), row.title, updates, first_day, last_day)
            entries += found
            problems += [f"{p.where}: {p.reason}" for p in trouble]
        return project, entries, problems

    def _record(self, project: ProjectActivity, row: IssueRow, updates: list[dict[str, Any]], first_day: date, last_day: date, source: AzureDevOpsSource) -> None:
        for update in updates:
            if update.get("rev") == 1:  # the creation: every field is "changed" from nothing, which is not something a person did to an existing item
                continue
            when = source.moment_of(update)
            if when is None or not (first_day <= self._local(when) <= last_day):
                continue
            who = self._person(update.get("revisedBy"))
            fields = update.get("fields") or {}
            state_moved = "System.State" in fields
            for field_name, delta in fields.items():
                if field_name in NOISE_FIELDS or field_name.startswith(EXTENSION_MARKER_PREFIX):
                    continue
                if state_moved and field_name in BOARD_COLUMN_FIELDS:
                    continue
                if field_name == COMMENT_FIELD:
                    project.comments.append((when, who, row.key))
                else:
                    project.changes.append(
                        Change(when, who, row.key, row.title, project.key, _field_name(field_name), self._value((delta or {}).get("oldValue")), self._value((delta or {}).get("newValue")))
                    )
                project.touched.add(row.key)

    @staticmethod
    def _person(editor: Any) -> str:
        editor = _identity(editor)
        name = str(editor.get("displayName") or editor.get("uniqueName") or "unknown")
        return name if "@" in str(editor.get("uniqueName") or "") else f"{name} (app)"

    @staticmethod
    def _value(value: Any) -> str:
        if isinstance(value, dict):
            value = value.get("displayName") or value.get("uniqueName") or ""
        text = "" if value is None else str(value)
        return text if len(text) <= VALUE_SHOWN else text[:VALUE_SHOWN] + "…"
