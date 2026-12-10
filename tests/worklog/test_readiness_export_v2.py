"""The Azure DevOps readiness export, standard version 2 (PL-16): what DEB's data-health checks need. Planned start and end, hours spent, the sprint an item is in,
what Azure DevOps recognises (states, sprints, people of its teams) and each team member's capacity for the current sprint. A simulated Azure DevOps only."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote

import httpx

from tests.worklog.test_azure_devops_activity import (
    ANN,
    BOB,
    ORG,
    TYPES,
    FakeOrg,
    work_item,
)
from worklog.http import HttpClient
from worklog.readiness_export import (
    COMPLETED_WORK,
    FINISH_DATE,
    ITERATION_PATH,
    START_DATE,
    AzureDevOpsReadinessReader,
    write_readiness_database,
)
from worklog.sources import AzureDevOpsSettings

SETTINGS = AzureDevOpsSettings(organization_url=ORG, project="", timezone="Asia/Colombo")
NOW = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)

TREE = {
    "name": "Alpha",
    "children": [
        {"name": "2026", "children": [{"name": "Sprint 1"}, {"name": "Sprint 2"}]},
        {"name": "Backlog"},
    ],
}
TEAMS = [{"id": "t1", "name": "Alpha Team"}]
MEMBERS = [{"identity": ANN}, {"identity": BOB}, {"identity": {"displayName": "  "}}]
SPRINT = {"id": "s1", "attributes": {"startDate": "2026-12-07T00:00:00Z", "finishDate": "2026-12-18T00:00:00Z"}}  # ten working days
CAPACITIES = {
    "teamMembers": [
        {"teamMember": ANN, "activities": [{"capacityPerDay": 4, "name": "Development"}, {"capacityPerDay": 2, "name": "Testing"}], "daysOff": []},
        {"teamMember": BOB, "activities": [{"capacityPerDay": 6, "name": "Development"}], "daysOff": [{"start": "2026-12-14T00:00:00Z", "end": "2026-12-16T00:00:00Z"}]},
    ]
}


class RichOrg(FakeOrg):
    """The same simulated organisation, which also answers for iterations, teams, members and capacity."""

    def __init__(self, projects, *, tree=TREE, teams=TEAMS, members=MEMBERS, sprints=(SPRINT,), capacities=CAPACITIES, **kw):
        super().__init__(projects, **kw)
        self.tree, self.teams, self.members, self.sprints, self.capacities = tree, teams, members, list(sprints), capacities

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.raw_path.decode().split("?")[0])
        for fragment, status in self.fail.items():
            if fragment in path:
                self.requests.append(request)
                return httpx.Response(status, json={"message": "nope"})
        if re.fullmatch(r"/dt3/[^/]+/_apis/wit/classificationnodes/iterations", path):
            self.requests.append(request)
            assert request.url.params["$depth"] == "10"
            return httpx.Response(200, json=self.tree)
        if re.fullmatch(r"/dt3/_apis/projects/[^/]+/teams", path):
            self.requests.append(request)
            return httpx.Response(200, json={"value": self.teams})
        if re.fullmatch(r"/dt3/_apis/projects/[^/]+/teams/t1/members", path):
            self.requests.append(request)
            return httpx.Response(200, json={"value": self.members})
        if re.fullmatch(r"/dt3/[^/]+/t1/_apis/work/teamsettings/iterations", path):
            self.requests.append(request)
            assert request.url.params["$timeframe"] == "current"
            return httpx.Response(200, json={"value": self.sprints})
        if re.fullmatch(r"/dt3/[^/]+/t1/_apis/work/teamsettings/iterations/s1/capacities", path):
            self.requests.append(request)
            return httpx.Response(200, json=self.capacities)
        return super().__call__(request)


def task(**fields):
    extra = {key: fields.pop(key) for key in (START_DATE, FINISH_DATE, COMPLETED_WORK, ITERATION_PATH) if key in fields}
    made = work_item(**fields)
    made["fields"].update(extra)
    return made


def read(fake: FakeOrg, **kw):
    client = HttpClient(ORG, auth=("", "pat"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return AzureDevOpsReadinessReader(client, SETTINGS).read_readiness(now=NOW, window_days=14, **kw)


ITEMS = {
    "Alpha": {
        1: task(
            title="Planned", state="Doing", assigned=ANN, **{START_DATE: "2026-12-01T00:00:00Z", FINISH_DATE: "2026-12-11T00:00:00Z", COMPLETED_WORK: 3.5, ITERATION_PATH: "Alpha\\2026\\Sprint 1"}
        ),
        2: task(title="Unplanned", state="To Do", assigned=BOB, **{ITERATION_PATH: "Alpha"}),
        3: task(title="Done, nothing logged", state="Done", assigned=ANN, closed="2026-12-02T10:00:00Z", **{COMPLETED_WORK: 0, ITERATION_PATH: "Alpha\\Backlog"}),
    }
}


def test_each_item_carries_its_planned_dates_its_hours_and_its_sprint() -> None:
    by_id = {i.item_id: i for i in read(RichOrg(ITEMS)).items}
    one, two, three = by_id["1"], by_id["2"], by_id["3"]

    assert (one.start_on, one.end_on, one.actual_hours, one.sprint) == (date(2026, 12, 1), date(2026, 12, 11), 3.5, "Alpha\\2026\\Sprint 1")
    assert (two.start_on, two.end_on, two.actual_hours) == (None, None, None)  # nothing recorded stays nothing
    assert three.actual_hours == 0.0  # a zero is written as the zero Azure DevOps holds; DEB says what no hours means


def test_an_item_in_the_projects_own_root_is_in_no_sprint() -> None:
    by_id = {i.item_id: i for i in read(RichOrg(ITEMS)).items}

    assert by_id["2"].sprint is None
    assert by_id["3"].sprint == "Alpha\\Backlog"


def test_the_states_sprints_and_people_azure_devops_recognises_are_listed() -> None:
    data = read(RichOrg(ITEMS))
    lists = {kind: sorted(k.name for k in data.known if k.kind == kind) for kind in ("state", "sprint", "person")}

    assert lists["state"] == sorted({s["name"] for t in TYPES for s in t["states"]})
    assert lists["sprint"] == ["Alpha\\2026", "Alpha\\2026\\Sprint 1", "Alpha\\2026\\Sprint 2", "Alpha\\Backlog"]  # every node of the tree, not the root
    assert lists["person"] == ["Ann Lee", "Bob Roy"]  # a member with no name is not a person
    assert {k.project for k in data.known} == {"Alpha"}


def test_the_sprint_an_item_names_is_one_of_the_listed_paths_when_it_is_a_real_sprint() -> None:
    data = read(RichOrg(ITEMS))
    sprints = {k.name for k in data.known if k.kind == "sprint"}

    assert {i.sprint for i in data.items if i.sprint} <= sprints


def test_capacity_is_each_members_hours_over_the_current_sprint_less_their_days_off() -> None:
    capacity = {c.person: c.hours for c in read(RichOrg(ITEMS)).capacity}

    assert capacity == {"Ann Lee": 60.0, "Bob Roy": 42.0}  # Ann 6 a day for 10 working days; Bob 6 a day for 7 (Monday to Wednesday off)


def test_capacity_is_not_invented_when_nobody_has_set_it() -> None:
    nobody = RichOrg(ITEMS, sprints=(), capacities={"teamMembers": []})

    assert read(nobody).capacity == []
    assert read(RichOrg(ITEMS, capacities={"teamMembers": []})).capacity == []


def test_a_list_azure_devops_will_not_give_is_left_out_and_named_and_the_rest_is_exported() -> None:
    fake = RichOrg(ITEMS, fail={"/teams": 403, "classificationnodes": 404})

    data = read(fake)

    assert [i.item_id for i in data.items] == ["1", "2", "3"]
    assert {k.kind for k in data.known} == {"state"}  # no sprint list and no people list, so DEB does not check those
    assert data.capacity == []
    said = " | ".join(data.problems)
    assert "its sprints could not be read (HTTP 404)" in said
    assert "its teams could not be read (HTTP 403)" in said


def test_version_2_is_written_whole_with_every_table(tmp_path: Path) -> None:
    out = tmp_path / "readiness.db"
    write_readiness_database(out, read(RichOrg(ITEMS)))

    with sqlite3.connect(out) as db:
        meta = dict(db.execute("SELECT key, value FROM readiness_meta"))
        columns = [c[1] for c in db.execute("PRAGMA table_info(readiness_items)")]
        row = db.execute("SELECT start_on, end_on, actual_hours, sprint FROM readiness_items WHERE item_id = '1'").fetchone()
        kinds = sorted(r[0] for r in db.execute("SELECT DISTINCT kind FROM readiness_known"))
        capacity = db.execute("SELECT person, hours FROM readiness_capacity ORDER BY person").fetchall()
    assert meta["version"] == "2"
    assert columns[-4:] == ["start_on", "end_on", "actual_hours", "sprint"]
    assert row == ("2026-12-01", "2026-12-11", 3.5, "Alpha\\2026\\Sprint 1")
    assert kinds == ["person", "sprint", "state"]
    assert capacity == [("Ann Lee", 60.0), ("Bob Roy", 42.0)]


def test_only_reads_are_made(tmp_path: Path) -> None:
    fake = RichOrg(ITEMS)
    read(fake)

    posts = [r for r in fake.requests if r.method != "GET"]
    assert {r.url.path.rsplit("/", 1)[-1] for r in posts} <= {"wiql", "workitemsbatch"}  # the two reads Azure DevOps only answers to POST
    assert all(json.loads(r.content).keys() <= {"query", "ids", "fields"} for r in posts)
