"""Load the Azure DevOps proof-of-concept plan (seed/azure_devops_poc/plan.json) into an Azure DevOps project, with an edit history.

This is dummy data for a client demonstration. It creates sprints, epics, user stories and tasks, then replays a believable week-by-week
history of the work so that the activity report has something real to read: each task is worked on by its assignee in the days of its
sprint, and every working day adds to Completed Work, which is the only time record Azure DevOps keeps.

Two halves:
  * `build_plan` is pure. It turns the plan file into items and dated edits. No network, no clock. Run with no --apply, the script only
    prints what this would do.
  * `Loader` writes. It creates what is missing, applies the edits whose time has already passed, and records every id and every
    applied edit in a ledger file, so a second run carries on and never duplicates.

STATUS: written against Azure DevOps REST 7.1's documented shapes and tested against a simulated Azure DevOps. It has NOT yet run
against a real organisation. The assumption most worth checking is that, with `bypassRules=true`, `System.ChangedBy` and
`System.ChangedDate` can be set to a member and a past time. That needs the "Bypass rules on work item updates" permission. The first
real run should therefore use `--only-story US1` and be read back before anything larger.

Cost of a mistake: this writes into one project of a throwaway organisation. It never deletes anything.
"""

from __future__ import annotations

import html
import json
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

API = "7.1"
WORK_DAYS = 5
# A task is updated between 09:30 and 16:00, local time. A story closes up to 30 minutes after its last task and an epic up to 30 minutes after its last
# story, so nothing is later than 17:00 and a report at 17:30 sees the whole day.
EDIT_WINDOW_START_MIN = 9 * 60 + 30
EDIT_WINDOW_SPAN_MIN = 390
KICKOFF_DAY = 0  # the backlog is created on the first day of the first sprint
EPIC_RELATION = "System.LinkTypes.Hierarchy-Reverse"  # child -> parent


class SeedError(Exception):
    """Something the loader will not continue past."""


@dataclass(frozen=True)
class Item:
    key: str  # E1, US1, US1.T1
    type: str  # Epic | User Story | Task
    title: str
    fields: dict[str, Any]
    parent: str | None
    created_by: str | None  # a person's name from the plan
    created_at: datetime
    sprint: int | None = None


@dataclass(frozen=True)
class Edit:
    item_key: str
    when: datetime
    by: str | None
    fields: dict[str, Any]


@dataclass
class LoadPlan:
    product: str
    iterations: list[tuple[str, date, date]] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    edits: list[Edit] = field(default_factory=list)

    def edits_of(self, key: str) -> list[Edit]:
        return sorted((e for e in self.edits if e.item_key == key), key=lambda e: e.when)


def _tenths(hours: float) -> int:
    return round(hours * 10)


def _half(tenths: int) -> int:
    """Round a count of tenths of an hour to the nearest half hour, still as a count of tenths."""
    return (tenths + 2) // 5 * 5


def _stable(key: str, span: int) -> int:
    return zlib.crc32(key.encode()) % span


def _day(start: date, offset: int) -> date:
    return start + timedelta(days=offset)


def _at(day: date, minutes: int, tz: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(minutes=minutes)


def _html(text: str) -> str:
    return "<p>" + html.escape(text) + "</p>"


def _work_chunks(position: int, estimate: int, per_day: int) -> list[tuple[int, int]]:
    """Split a task that starts `position` tenths into the sprint and takes `estimate` tenths into (day, tenths) pieces, one per working day.

    A person works `per_day` tenths of an hour a day, so the pieces follow the days the task straddles. Every piece but the last is a whole
    half hour, and the last takes whatever is left, so the pieces always add back up to the estimate.
    """
    end = position + estimate
    first_day, last_day = position // per_day, (end - 1) // per_day
    pieces: list[tuple[int, int]] = []
    left = estimate
    for day in range(first_day, last_day + 1):
        overlap = min(end, (day + 1) * per_day) - max(position, day * per_day)
        take = left if day == last_day else min(left, _half(overlap))
        if take > 0:
            pieces.append((day, take))
            left -= take
    return pieces


def build_plan(plan: dict[str, Any], tz: ZoneInfo) -> LoadPlan:
    product = plan["product"]
    per_day = _tenths(plan["capacity_hours_per_person_per_week"]) // WORK_DAYS
    people = {p["name"]: p for p in plan["people"]}
    lead = next((p["name"] for p in plan["people"] if p["key"] == "Lead"), plan["people"][0]["name"])
    analyst = next((p["name"] for p in plan["people"] if p["key"] == "Analyst"), lead)
    sprints = {s["sprint"]: s for s in plan["sprints"]}
    first_day = date.fromisoformat(sprints[min(sprints)]["start"])
    result = LoadPlan(product=product)
    for number in sorted(sprints):
        s = sprints[number]
        result.iterations.append((f"Sprint {number}", date.fromisoformat(s["start"]), date.fromisoformat(s["end"])))

    created = 0

    def made_at() -> datetime:
        nonlocal created
        created += 1
        return _at(_day(first_day, KICKOFF_DAY), 9 * 60 + created // 2, tz)  # a minute apart, so the order is stable

    for epic_key, epic_title in plan["epics"].items():
        result.items.append(
            Item(epic_key, "Epic", epic_title, {"System.Title": epic_title}, None, analyst, made_at())
        )

    position: dict[tuple[int, str], int] = {}  # (sprint, person) -> tenths of an hour already scheduled
    story_tasks: dict[str, list[str]] = {}
    task_done_at: dict[str, datetime] = {}
    task_started_at: dict[str, datetime] = {}
    for story in plan["stories"]:
        n = story["sprint"]
        iteration = f"{product}\\Sprint {n}"
        result.items.append(
            Item(
                story["id"],
                "User Story",
                story["title"],
                {
                    "System.Title": story["title"],
                    "System.Description": _html(story["description"]),
                    "Microsoft.VSTS.Scheduling.StoryPoints": story["story_points"],
                    "System.IterationPath": iteration,
                },
                story["epic"],
                analyst,
                made_at(),
                n,
            )
        )
        story_tasks[story["id"]] = []
        for index, task in enumerate(story["tasks"], start=1):
            key = f"{story['id']}.T{index}"
            story_tasks[story["id"]].append(key)
            estimate = _tenths(task["original_estimate_hours"])
            who = task["assigned_to"]
            if who not in people:
                raise SeedError(f"task {key} is assigned to {who!r}, who is not in the plan's people")
            result.items.append(
                Item(
                    key,
                    "Task",
                    task["title"],
                    {
                        "System.Title": task["title"],
                        "System.IterationPath": iteration,
                        "Microsoft.VSTS.Scheduling.OriginalEstimate": task["original_estimate_hours"],
                        "Microsoft.VSTS.Scheduling.RemainingWork": task["original_estimate_hours"],
                        "_assigned_to": who,  # a person's name here; the loader swaps it for an identity when it writes
                    },
                    story["id"],
                    lead,
                    made_at(),
                    n,
                )
            )
            at = position.get((n, who), 0)
            pieces = _work_chunks(at, estimate, per_day)
            position[(n, who)] = at + estimate
            done = 0
            sprint_start = date.fromisoformat(sprints[n]["start"])
            for number, (day_index, chunk) in enumerate(pieces):
                done += chunk
                when = _at(_day(sprint_start, min(day_index, WORK_DAYS - 1)), EDIT_WINDOW_START_MIN + _stable(key, EDIT_WINDOW_SPAN_MIN), tz)
                last = done == estimate
                fields: dict[str, Any] = {
                    "Microsoft.VSTS.Scheduling.CompletedWork": done / 10,
                    "Microsoft.VSTS.Scheduling.RemainingWork": (estimate - done) / 10,
                    "System.State": "Closed" if last else "Active",
                }
                result.edits.append(Edit(key, when, who, fields))
                if number == 0:
                    task_started_at[key] = when
                if last:
                    task_done_at[key] = when

    story_started: dict[str, datetime] = {}
    story_closed: dict[str, datetime] = {}
    for story in plan["stories"]:
        keys = story_tasks[story["id"]]
        story_started[story["id"]] = min(task_started_at[k] for k in keys) + timedelta(minutes=2)
        result.edits.append(Edit(story["id"], story_started[story["id"]], lead, {"System.State": "Active"}))
        story_closed[story["id"]] = max(task_done_at[k] for k in keys) + timedelta(minutes=30)
        result.edits.append(Edit(story["id"], story_closed[story["id"]], lead, {"System.State": "Closed"}))
    for epic_key in plan["epics"]:
        mine = [s["id"] for s in plan["stories"] if s["epic"] == epic_key]
        if not mine:
            continue
        result.edits.append(Edit(epic_key, min(story_started[k] for k in mine) + timedelta(minutes=2), lead, {"System.State": "Active"}))
        result.edits.append(Edit(epic_key, max(story_closed[k] for k in mine) + timedelta(minutes=30), lead, {"System.State": "Closed"}))
    result.edits.sort(key=lambda e: (e.when, e.item_key))
    return result


def check_plan(load: LoadPlan, plan: dict[str, Any]) -> list[str]:
    """Things that would make the history wrong. Empty means the plan is consistent."""
    problems: list[str] = []
    per_day = _tenths(plan["capacity_hours_per_person_per_week"]) // WORK_DAYS
    estimates = {i.key: i.fields["Microsoft.VSTS.Scheduling.OriginalEstimate"] for i in load.items if i.type == "Task"}
    for key, estimate in estimates.items():
        edits = [e for e in load.edits_of(key)]
        if not edits:
            problems.append(f"{key}: no work recorded")
            continue
        total = edits[-1].fields.get("Microsoft.VSTS.Scheduling.CompletedWork")
        if total != estimate:
            problems.append(f"{key}: completed {total} but the estimate is {estimate}")
        for a, b in zip(edits, edits[1:]):
            if b.fields["Microsoft.VSTS.Scheduling.CompletedWork"] < a.fields["Microsoft.VSTS.Scheduling.CompletedWork"]:
                problems.append(f"{key}: Completed Work goes down")
            if b.when <= a.when:
                problems.append(f"{key}: edits are not in time order")
    assigned = {i.key: i.fields["_assigned_to"] for i in load.items if i.type == "Task"}
    by_person_day: dict[tuple[str, date], float] = {}
    previous: dict[str, float] = {}
    for e in sorted(load.edits, key=lambda e: e.when):
        if e.item_key not in assigned:
            continue
        done = e.fields["Microsoft.VSTS.Scheduling.CompletedWork"]
        delta = done - previous.get(e.item_key, 0.0)
        previous[e.item_key] = done
        who = assigned[e.item_key]
        by_person_day[(who, e.when.date())] = by_person_day.get((who, e.when.date()), 0.0) + delta
    limit = per_day / 10 + 1.0
    for (who, day), hours in by_person_day.items():
        if hours > limit:
            problems.append(f"{who} logs {hours:g}h on {day}, over a {per_day / 10:g}h day")
    return problems


# ---------------------------------------------------------------------------------------------------------------------------------
# Writing


def _patch(fields: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"op": "add", "path": f"/fields/{name}", "value": value} for name, value in fields.items()]


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Ledger:
    """What the loader has already done, kept in a local file so a second run never duplicates anything."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"iterations": {}, "items": {}, "applied": {}}
        if path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)


class Loader:
    def __init__(
        self,
        organization_url: str,
        project: str,
        token: str,
        ledger: Ledger,
        identities: dict[str, str],
        *,
        transport: httpx.BaseTransport | None = None,
        log: Any = print,
    ) -> None:
        self.org = organization_url.rstrip("/")
        self.project = project
        self.ledger = ledger
        self.identities = identities  # a person's name -> the email they sign in with; missing means "the token's owner"
        self.log = log
        self.client = httpx.Client(auth=("", token), timeout=60, transport=transport, headers={"Accept": "application/json"})

    def close(self) -> None:
        self.client.close()

    def _url(self, path: str) -> str:
        return f"{self.org}/{quote(self.project, safe='')}/_apis/{path}"

    def _send(self, method: str, url: str, **kwargs: Any) -> Any:
        response = self.client.request(method, url, **kwargs)
        if response.status_code >= 400:
            raise SeedError(f"{method} {url.split('?')[0]} -> {response.status_code}: {response.text[:300]}")
        return response.json() if response.content else {}

    def refuse_if_project_has_work_items(self) -> None:
        body = self._send("POST", self._url(f"wit/wiql?api-version={API}"), json={"query": "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project"})
        found = len(body.get("workItems") or [])
        if found:
            raise SeedError(f"the project already has {found} work item(s) and there is no ledger saying they are this loader's: refusing to add a second copy")

    def ensure_iterations(self, plan: LoadPlan) -> None:
        existing = self._send("GET", self._url(f"wit/classificationnodes/iterations?$depth=2&api-version={API}"))
        by_name = {c["name"]: c for c in existing.get("children") or []}
        team = f"{self.project} Team"
        team_url = f"{self.org}/{quote(self.project, safe='')}/{quote(team, safe='')}/_apis/work/teamsettings/iterations?api-version={API}"
        in_team = {i.get("id") for i in (self._send("GET", team_url).get("value") or [])}
        for name, start, end in plan.iterations:
            node = by_name.get(name)
            existed = node is not None
            if node is None:
                node = self._send(
                    "POST",
                    self._url(f"wit/classificationnodes/iterations?api-version={API}"),
                    json={"name": name, "attributes": {"startDate": f"{start}T00:00:00Z", "finishDate": f"{end}T00:00:00Z"}},
                )
                self.log(f"  created iteration {name}")
            attributes = node.get("attributes") or {}
            if existed and (not attributes.get("startDate") or not attributes.get("finishDate")):
                # Azure DevOps makes a dateless "Sprint 1" with every new project; without dates it never shows on the sprint board
                self._send(
                    "PATCH",
                    self._url(f"wit/classificationnodes/iterations/{quote(name, safe='')}?api-version={API}"),
                    json={"name": name, "attributes": {"startDate": f"{start}T00:00:00Z", "finishDate": f"{end}T00:00:00Z"}},
                )
                self.log(f"  set the dates of {name}")
            self.ledger.data["iterations"][name] = node["identifier"]
            if node["identifier"] not in in_team:
                self._send("POST", team_url, json={"id": node["identifier"]})
                self.log(f"  added {name} to the team")
        self.ledger.save()

    def _identity(self, person: str | None) -> str | None:
        return self.identities.get(person) if person else None

    def create(self, item: Item) -> int:
        fields = {k: v for k, v in item.fields.items() if not k.startswith("_")}
        who = self._identity(item.created_by)
        fields["System.CreatedDate"] = _utc(item.created_at)
        fields["System.ChangedDate"] = _utc(item.created_at)
        if who:
            fields["System.CreatedBy"] = who
            fields["System.ChangedBy"] = who
        assigned = self._identity(item.fields.get("_assigned_to"))
        if assigned:
            fields["System.AssignedTo"] = assigned
        body = _patch(fields)
        if item.parent:
            parent_id = self.ledger.data["items"][item.parent]
            body.append({"op": "add", "path": "/relations/-", "value": {"rel": EPIC_RELATION, "url": f"{self.org}/_apis/wit/workItems/{parent_id}"}})
        url = f"{self.org}/{quote(self.project, safe='')}/_apis/wit/workitems/${quote(item.type)}?bypassRules=true&api-version={API}"
        created = self._send("POST", url, json=body, headers={"Content-Type": "application/json-patch+json"})
        return int(created["id"])

    def apply_edit(self, work_item_id: int, edit: Edit) -> None:
        fields = dict(edit.fields)
        fields["System.ChangedDate"] = _utc(edit.when)
        if fields.get("System.State") == "Closed":
            # The rules that fill in Closed Date are bypassed, and the report then falls back to the state-change date, which Azure DevOps sets to the
            # moment of loading: every closed item would read "resolved today". Record when the work was closed.
            fields["Microsoft.VSTS.Common.ClosedDate"] = _utc(edit.when)
        who = self._identity(edit.by)
        if who:
            fields["System.ChangedBy"] = who
        url = f"{self.org}/_apis/wit/workitems/{work_item_id}?bypassRules=true&api-version={API}"
        self._send("PATCH", url, json=_patch(fields), headers={"Content-Type": "application/json-patch+json"})

    def run(self, plan: LoadPlan, as_of: datetime, *, only_story: str | None = None) -> dict[str, int]:
        if not self.ledger.data["items"]:
            self.refuse_if_project_has_work_items()
        self.ensure_iterations(plan)
        wanted = self._wanted(plan, only_story)
        counts = {"created": 0, "edits": 0}
        for item in plan.items:
            if item.key not in wanted or item.key in self.ledger.data["items"]:
                continue
            if item.created_at > as_of:
                continue
            self.ledger.data["items"][item.key] = self.create(item)
            self.ledger.save()
            counts["created"] += 1
            self.log(f"  created {item.type} {item.key}: {item.title[:60]}")
        for key in wanted:
            if key not in self.ledger.data["items"]:
                continue
            edits = plan.edits_of(key)
            done = self.ledger.data["applied"].get(key, 0)
            for edit in edits[done:]:
                if edit.when > as_of:
                    break
                self.apply_edit(self.ledger.data["items"][key], edit)
                done += 1
                self.ledger.data["applied"][key] = done
                self.ledger.save()
                counts["edits"] += 1
        return counts

    @staticmethod
    def _wanted(plan: LoadPlan, only_story: str | None) -> list[str]:
        if only_story is None:
            return [i.key for i in plan.items]
        story = next((i for i in plan.items if i.key == only_story and i.type == "User Story"), None)
        if story is None:
            raise SeedError(f"no user story {only_story!r} in the plan")
        return [i.key for i in plan.items if i.key == story.parent or i.key == story.key or i.parent == story.key]
