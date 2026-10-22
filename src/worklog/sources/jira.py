"""Jira as a source: reads worklogs (the time an engineer logs against an issue) and turns each into a WorkEntry. Read-only.

STATUS: written against Jira Cloud's documented REST v3 shapes and tested against a simulated Jira. On 22 Oct 2026 it was run once against
DT3's Jira Cloud (digitalt3.atlassian.net) with a read-only token: it read all 55 worklogs the account can see (52 in one project and 3 in
another, by 3 people) with none unusable, and the count matched Jira's own search. That confirmed assumptions 1, 2 and 3 below. Still
unconfirmed: 4 (hidden worklogs), whether Tempo is in use, and Data Center (5). The assumptions, and scripts/worklog_check_jira.py to check them:

  1. `GET /worklog/updated?since=` takes the time in milliseconds (JiraSettings.since_unit can switch it to seconds) and pages with
     `nextPage` until `lastPage` is true.
  2. `POST /worklog/list` takes up to 1000 ids and returns worklogs with id, issueId, author, started, updated, timeSpentSeconds, comment.
  3. `started` looks like 2026-10-12T09:30:00.000+0000 and carries the offset it was entered in.
  4. A worklog the account is not allowed to see is omitted without an error. This cannot be detected here: check it with the account.
  5. Data Center is the same under /rest/api/2/ with `name` in place of `accountId` (JiraSettings.api_version and auth_mode).

How a read works: ask for the ids of worklogs changed since a lookback before the window (so entries made early or edited later are
found), fetch their details in batches, keep those that START inside the window in the project's timezone, look up each issue's key,
title and project, keep the configured projects, and build entries. Time is whole minutes, rounded half up from seconds.

What is reported rather than hidden: a worklog whose issue cannot be read, and a worklog with no author, are SourceProblems. A failed
request, a refused login or an unexpected reply is a SourceError, so nothing is posted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from worklog.http import HttpClient, HttpError
from worklog.models import SourceProblem, WorkEntry
from worklog.secrets import SecretProvider
from worklog.sources.base import SourceError, SourceResult

COMMENT_LIMIT = 200


@dataclass(frozen=True)
class JiraSettings:
    base_url: str
    project_keys: tuple[str, ...]
    timezone: str
    email_secret: str = "JIRA_EMAIL"
    token_secret: str = "JIRA_API_TOKEN"
    auth_mode: str = "basic"  # basic: Cloud, account email and API token. bearer: Data Center, a personal access token
    api_version: str = "3"  # "2" for Data Center
    lookback_days: int = 7
    since_unit: str = "ms"  # ms is confirmed on DT3's Jira Cloud: a seconds value is read as a date in 1970 and returns every worklog ever
    batch_size: int = 1000
    max_pages: int = 500


def parse_jira_time(text: str) -> datetime:
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt)  # noqa: DTZ007 -- both formats end in %z, so the result has a timezone
        except ValueError:
            continue
    raise ValueError(f"{text!r} is not a Jira timestamp")


def adf_text(node: Any) -> str:
    """The plain text of an Atlassian Document Format comment (or a plain string, which Data Center uses)."""
    if node is None:
        return ""
    if isinstance(node, str):
        return " ".join(node.split())
    parts: list[str] = []

    def walk(item: Any) -> None:
        if isinstance(item, dict):
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            for child in item.get("content") or []:
                walk(child)
            if item.get("type") in ("paragraph", "heading", "listItem", "hardBreak"):
                parts.append(" ")
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(node)
    return " ".join("".join(parts).split())


class JiraSource:
    name = "jira"

    def __init__(self, client: HttpClient, settings: JiraSettings) -> None:
        self._client = client
        self._s = settings
        self._zone = ZoneInfo(settings.timezone)

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        return self.read(project_id, first_day, last_day).entries

    def read(self, project_id: str, first_day: date, last_day: date) -> SourceResult:
        try:
            ids = self._updated_ids(first_day)
            worklogs = self._details(ids)
            return self._build(worklogs, first_day, last_day)
        except HttpError as exc:
            raise SourceError(self._explain(exc)) from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SourceError(f"Jira's reply was not in the expected shape ({type(exc).__name__}: {exc})") from None

    def _explain(self, exc: HttpError) -> str:
        if exc.status == 401:
            return f"Jira rejected the credentials (HTTP 401). Check {self._s.email_secret} and {self._s.token_secret}."
        if exc.status == 403:
            return "Jira refused access (HTTP 403). The account may lack permission to view this project's worklogs."
        if exc.status == 404:
            return "Jira did not find the address or endpoint (HTTP 404). Check the base URL and the API version."
        return str(exc)

    def _api(self, path: str) -> str:
        return f"/rest/api/{self._s.api_version}/{path.lstrip('/')}"

    def _since_value(self, first_day: date) -> int:
        start = datetime.combine(first_day - timedelta(days=self._s.lookback_days), time.min, tzinfo=self._zone)
        seconds = int(start.timestamp())
        return seconds * 1000 if self._s.since_unit == "ms" else seconds

    def _updated_ids(self, first_day: date) -> list[int]:
        data = self._client.get_json(self._api("worklog/updated"), params={"since": self._since_value(first_day)})
        ids: list[int] = []
        seen_pages: set[str] = set()
        for _ in range(self._s.max_pages):
            values = data["values"]
            if not isinstance(values, list):
                raise TypeError("'values' is not a list")
            ids.extend(int(v["worklogId"]) for v in values)
            if data.get("lastPage", True):
                return ids
            next_page = data.get("nextPage")
            if not next_page or next_page in seen_pages:
                raise SourceError("Jira's paging did not move forward, so the list of worklogs may be incomplete")
            seen_pages.add(next_page)
            data = self._client.get_json(next_page)
        raise SourceError(f"Jira returned more than {self._s.max_pages} pages of changed worklogs; narrow the lookback")

    def _details(self, ids: list[int]) -> list[dict[str, Any]]:
        unique = sorted(set(ids))
        out: list[dict[str, Any]] = []
        for start in range(0, len(unique), self._s.batch_size):
            batch = unique[start : start + self._s.batch_size]
            reply = self._client.post_json(self._api("worklog/list"), json={"ids": batch})
            if not isinstance(reply, list):
                raise TypeError("the worklog list reply is not a list")
            out.extend(reply)
        return out

    def _issue(self, issue_id: str, cache: dict[str, dict[str, Any] | None]) -> dict[str, Any] | None:
        if issue_id not in cache:
            try:
                cache[issue_id] = self._client.get_json(self._api(f"issue/{issue_id}"), params={"fields": "summary,project"})
            except HttpError as exc:
                if exc.status in (403, 404):
                    cache[issue_id] = None
                else:
                    raise
        return cache[issue_id]

    def _build(self, worklogs: list[dict[str, Any]], first_day: date, last_day: date) -> SourceResult:
        entries: list[WorkEntry] = []
        problems: list[SourceProblem] = []
        cache: dict[str, dict[str, Any] | None] = {}
        for w in worklogs:
            started = parse_jira_time(w["started"]).astimezone(self._zone)
            work_date = started.date()
            if not (first_day <= work_date <= last_day):
                continue
            worklog_id = str(w["id"])
            issue_id = str(w["issueId"])
            issue = self._issue(issue_id, cache)
            if issue is None:
                problems.append(SourceProblem("jira", f"worklog {worklog_id} on issue {issue_id}", "the issue cannot be read (deleted, or the account cannot see it)"))
                continue
            project_key = issue["fields"]["project"]["key"]
            if project_key not in self._s.project_keys:
                continue
            author = w.get("author") or {}
            identity = author.get("accountId") or author.get("name") or author.get("key")
            if not identity:
                problems.append(SourceProblem("jira", f"worklog {worklog_id} on {issue['key']}", "the worklog has no author"))
                continue
            comment = adf_text(w.get("comment"))
            description = f"{issue['key']} {issue['fields'].get('summary', '').strip()}".strip()
            if comment:
                clipped = comment if len(comment) <= COMMENT_LIMIT else comment[: COMMENT_LIMIT - 1] + "…"
                description = f"{description}: {clipped}"
            updated = parse_jira_time(w["updated"]) if w.get("updated") else None
            entries.append(
                WorkEntry(
                    entry_id=worklog_id,
                    source="jira",
                    identity=str(identity),
                    work_date=work_date,
                    minutes=(int(w["timeSpentSeconds"]) + 30) // 60,
                    description=description,
                    ref=f"{self._s.base_url.rstrip('/')}/browse/{issue['key']}?focusedWorklogId={worklog_id}",
                    task_key=issue["key"],
                    project_key=project_key,
                    identity_display=author.get("displayName"),
                    recorded_at=updated,
                    started_at=started,
                )
            )
        entries.sort(key=lambda e: (e.work_date, e.entry_id))
        return SourceResult(entries, problems)


def build_jira_source(
    settings: JiraSettings,
    secrets: SecretProvider,
    *,
    transport: httpx.BaseTransport | None = None,
    **client_options: Any,
) -> JiraSource:
    """Wire a JiraSource with credentials from the secret provider. The credentials never leave the client's auth object."""
    token = secrets.get(settings.token_secret)
    if settings.auth_mode == "basic":
        client = HttpClient(settings.base_url, auth=(secrets.get(settings.email_secret), token), transport=transport, **client_options)
    elif settings.auth_mode == "bearer":
        client = HttpClient(settings.base_url, headers={"Authorization": f"Bearer {token}"}, transport=transport, **client_options)
    else:
        raise ValueError(f"auth_mode must be basic or bearer, got {settings.auth_mode!r}")
    return JiraSource(client, settings)
