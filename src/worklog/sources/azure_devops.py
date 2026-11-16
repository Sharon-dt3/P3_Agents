"""Azure DevOps as a source, for organisations that record time only in a work item's Completed Work field. Read-only.

Azure DevOps has no per-day time log. A work item's Completed Work is one running total, so the only way to learn "who added how
many hours on which day" is to read the item's edit history and take the change in that field at each edit. That is what this does,
and it is an inference, so every entry it makes is DERIVED and the report says so: the person is whoever made the edit and the day is
the day of the edit, which is not necessarily who did the work or when. If DT3 uses a time-tracking extension such as 7pace, its own
worklogs are the better source and should replace this one.

STATUS: written against Azure DevOps REST 7.1's documented shapes and tested against a simulated Azure DevOps. It has NOT yet been run
against a real DT3 organisation. The assumptions that could be wrong, for scripts/worklog_check_azure_devops.py to confirm:

  1. `POST {project}/_apis/wit/wiql` returns {"workItems": [{"id": n}]}, and its date comparison is by day.
  2. `POST {project}/_apis/wit/workitemsbatch` takes up to 200 ids and returns {"value": [{"id", "fields"}]}.
  3. `GET {project}/_apis/wit/workitems/{id}/updates` returns {"value": [{"rev", "revisedBy", "revisedDate", "fields": {name: {oldValue,
     newValue}}}]} with only the changed fields. The update's own time is taken from System.ChangedDate when present, because
     revisedDate of the latest update may be a far-future placeholder (9999-01-01); that placeholder is treated as "time unknown".
  4. A personal access token is sent as basic credentials with an empty user name.

How a read works: find the work items changed since the day before the window (WIQL), fetch their titles in batches, read each one's
updates, keep those that change Completed Work and happened inside the window in the project's timezone, and turn the change into minutes.

What is reported rather than hidden (each a SourceProblem, not counted, so the report is incomplete and a person looks):
  * Completed Work reduced: a correction cannot be turned into time, and earlier hours may now be overstated.
  * One edit adding more than `max_hours_per_edit` hours: it cannot say which days it covers.
  * An edit whose time cannot be told, a work item that cannot be read, or an edit with no editor.
A failed request, a refused login or an unexpected reply is a SourceError, so nothing is posted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from worklog.http import HttpClient, HttpError
from worklog.models import DERIVED, SourceProblem, WorkEntry
from worklog.secrets import SecretProvider
from worklog.sources.base import SourceError, SourceResult

COMPLETED_WORK = "Microsoft.VSTS.Scheduling.CompletedWork"
CHANGED_DATE = "System.ChangedDate"
UPDATES_PAGE = 200
BATCH_SIZE = 200
FAR_FUTURE_YEAR = 9000  # Azure DevOps uses 9999-01-01 for "no later revision"


@dataclass(frozen=True)
class AzureDevOpsSettings:
    organization_url: str  # for example https://dev.azure.com/dt3
    project: str
    timezone: str
    area_path: str | None = None  # limit to work items under this area path
    token_secret: str = "AZURE_DEVOPS_PAT"
    auth_mode: str = "pat"  # pat: a personal access token. bearer: a Microsoft Entra access token
    api_version: str = "7.1"
    max_hours_per_edit: float = 16.0
    max_work_items: int = 5000
    projects: tuple[str, ...] = ()  # for an activity report: these projects only (empty with no project: every project the token can see)


def parse_ado_time(text: str) -> datetime:
    value = text.strip().replace("Z", "+00:00")
    if "." in value:  # Azure DevOps writes 7 fractional digits, which Python 3.10 cannot read
        head, rest = value.split(".", 1)
        match = re.match(r"(\d+)(.*)$", rest)
        if match is None:
            raise ValueError(f"{text!r} is not an Azure DevOps timestamp")
        digits, suffix = match.group(1), match.group(2)
        value = f"{head}.{digits[:6].ljust(6, '0')}{suffix}"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _wiql_literal(text: str) -> str:
    return text.replace("'", "''")


class AzureDevOpsSource:
    name = "azure_devops"

    def __init__(self, client: HttpClient, settings: AzureDevOpsSettings) -> None:
        self._client = client
        self._s = settings
        self._zone = ZoneInfo(settings.timezone)
        self._project_path = f"/{quote(settings.project, safe='')}/_apis"

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        return self.read(project_id, first_day, last_day).entries

    def read(self, project_id: str, first_day: date, last_day: date) -> SourceResult:
        try:
            ids = self._changed_item_ids(first_day)
            titles = self._titles(ids)
            return self._build(ids, titles, first_day, last_day)
        except HttpError as exc:
            raise SourceError(self._explain(exc)) from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SourceError(f"Azure DevOps' reply was not in the expected shape ({type(exc).__name__}: {exc})") from None

    def _explain(self, exc: HttpError) -> str:
        if exc.status == 401:
            return f"Azure DevOps rejected the credentials (HTTP 401). Check {self._s.token_secret} and that the token has not expired."
        if exc.status == 403:
            return "Azure DevOps refused access (HTTP 403). The token needs read access to Work Items for this project."
        if exc.status == 404:
            return "Azure DevOps did not find the organisation, project or endpoint (HTTP 404). Check the organisation URL and project name."
        return str(exc)

    def _url(self, path: str) -> str:
        return f"{self._s.organization_url.rstrip('/')}{self._project_path}/{path.lstrip('/')}"

    def _params(self, **extra: Any) -> dict[str, Any]:
        return {"api-version": self._s.api_version, **extra}

    def _changed_item_ids(self, first_day: date) -> list[int]:
        since = (first_day - timedelta(days=1)).isoformat()
        query = f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project AND [System.ChangedDate] >= '{since}'"
        if self._s.area_path:
            query += f" AND [System.AreaPath] UNDER '{_wiql_literal(self._s.area_path)}'"
        query += " ORDER BY [System.ChangedDate]"
        response = self._client.request("POST", self._url("wit/wiql"), params=self._params(), json={"query": query})
        data = response.json()
        ids = sorted({int(item["id"]) for item in data["workItems"]})
        if len(ids) > self._s.max_work_items:
            raise SourceError(
                f"{len(ids)} work items changed in the period, more than the {self._s.max_work_items} this reader will go through; "
                "narrow it with an area path"
            )
        return ids

    def _titles(self, ids: list[int]) -> dict[int, tuple[str, str]]:
        out: dict[int, tuple[str, str]] = {}
        for start in range(0, len(ids), BATCH_SIZE):
            batch = ids[start : start + BATCH_SIZE]
            body = {"ids": batch, "fields": ["System.Id", "System.Title", "System.WorkItemType"]}
            reply = self._client.request("POST", self._url("wit/workitemsbatch"), params=self._params(), json=body).json()
            for item in reply["value"]:
                fields = item["fields"]
                out[int(item["id"])] = (str(fields.get("System.WorkItemType", "Work item")), str(fields.get("System.Title", "")).strip())
        return out

    def updates_of(self, item_id: int) -> list[dict[str, Any]] | None:
        """Every update of one work item, or None when the item cannot be read (deleted, or no access)."""
        updates: list[dict[str, Any]] = []
        skip = 0
        while True:
            try:
                reply = self._client.get_json(self._url(f"wit/workitems/{item_id}/updates"), params=self._params(**{"$top": UPDATES_PAGE, "$skip": skip}))
            except HttpError as exc:
                if exc.status in (403, 404):
                    return None
                raise
            page = reply["value"]
            updates.extend(page)
            if len(page) < UPDATES_PAGE:
                return updates
            skip += UPDATES_PAGE

    def moment_of(self, update: dict[str, Any]) -> datetime | None:
        changed = (update.get("fields") or {}).get(CHANGED_DATE) or {}
        for candidate in (changed.get("newValue"), update.get("revisedDate")):
            if not candidate:
                continue
            moment = parse_ado_time(str(candidate))
            if moment.year < FAR_FUTURE_YEAR:
                return moment
        return None

    def entries_from_updates(
        self, item_id: int, item_type: str, title: str, updates: list[dict[str, Any]], first_day: date, last_day: date
    ) -> tuple[list[WorkEntry], list[SourceProblem]]:
        """The derived time in one work item's edit history that falls in the period, and what could not be turned into time. Used by the time source and by
        the Azure DevOps activity report, which reads each item's history once and takes both its changes and its time from it."""
        entries: list[WorkEntry] = []
        problems: list[SourceProblem] = []
        org = self._s.organization_url.rstrip("/")
        for update in updates:
            change = (update.get("fields") or {}).get(COMPLETED_WORK)
            if not change:
                continue
            moment = self.moment_of(update)
            rev = update.get("rev", update.get("id"))
            where = f"work item {item_id}, edit {rev}"
            if moment is None:
                problems.append(SourceProblem("azure_devops", where, "the time of this edit to Completed Work cannot be told"))
                continue
            work_date = moment.astimezone(self._zone).date()
            if not (first_day <= work_date <= last_day):
                continue
            old = float(change.get("oldValue") or 0)
            new = float(change.get("newValue") or 0)
            delta = new - old
            if delta == 0:
                continue
            if delta < 0:
                problems.append(
                    SourceProblem(
                        "azure_devops",
                        where,
                        f"Completed Work was reduced by {abs(delta):g}h on {work_date.isoformat()}: a correction cannot be turned into time, "
                        "so it is not counted and earlier hours on this item may be overstated",
                    )
                )
                continue
            if delta > self._s.max_hours_per_edit:
                problems.append(
                    SourceProblem(
                        "azure_devops",
                        where,
                        f"one edit added {delta:g}h to Completed Work on {work_date.isoformat()}: it cannot say which days that covers, so it is not counted",
                    )
                )
                continue
            editor = update.get("revisedBy") or {}
            identity = editor.get("uniqueName") or editor.get("displayName")
            if not identity:
                problems.append(SourceProblem("azure_devops", where, "the edit has no editor"))
                continue
            entries.append(
                WorkEntry(
                    entry_id=f"{item_id}:{rev}",
                    source="azure_devops",
                    identity=str(identity),
                    work_date=work_date,
                    minutes=round(delta * 60),
                    description=f"{item_type} {item_id} {title}".strip(),
                    ref=f"{org}/{quote(self._s.project, safe='')}/_workitems/edit/{item_id}",
                    kind=DERIVED,
                    task_key=str(item_id),
                    project_key=self._s.project,
                    identity_display=editor.get("displayName"),
                    recorded_at=moment,
                    started_at=moment,
                )
            )
        return entries, problems

    def _build(self, ids: list[int], titles: dict[int, tuple[str, str]], first_day: date, last_day: date) -> SourceResult:
        entries: list[WorkEntry] = []
        problems: list[SourceProblem] = []
        for item_id in ids:
            updates = self.updates_of(item_id)
            if updates is None:
                problems.append(SourceProblem("azure_devops", f"work item {item_id}", "its history cannot be read (deleted, or the token cannot see it)"))
                continue
            item_type, title = titles.get(item_id, ("Work item", ""))
            found, trouble = self.entries_from_updates(item_id, item_type, title, updates, first_day, last_day)
            entries += found
            problems += trouble
        entries.sort(key=lambda e: (e.work_date, e.entry_id))
        return SourceResult(entries, problems)


def build_azure_devops_source(
    settings: AzureDevOpsSettings,
    secrets: SecretProvider,
    *,
    transport: httpx.BaseTransport | None = None,
    **client_options: Any,
) -> AzureDevOpsSource:
    """Wire a source with the token from the secret provider. The token stays inside the client's auth."""
    token = secrets.get(settings.token_secret)
    if settings.auth_mode == "pat":
        client = HttpClient(settings.organization_url, auth=("", token), transport=transport, **client_options)
    elif settings.auth_mode == "bearer":
        client = HttpClient(settings.organization_url, headers={"Authorization": f"Bearer {token}"}, transport=transport, **client_options)
    else:
        raise ValueError(f"auth_mode must be pat or bearer, got {settings.auth_mode!r}")
    return AzureDevOpsSource(client, settings)
