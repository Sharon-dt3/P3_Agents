"""The Jira readiness export, standard version 2 (PL-16): what DEB's data-health checks need. Due and start dates, time spent, the sprint an issue is in, and what Jira
recognises: the statuses of each project, its sprints and the people who can be assigned to it. Jira holds no capacity, so none is written. A simulated Jira only."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import httpx

from tests.worklog.test_jira_activity import (
    BASE,
    NOW,
    SETTINGS,
    FakeJira,
    change,
    issue,
    stamp,
)
from worklog.http import HttpClient
from worklog.readiness_export import JiraReadinessReader, write_readiness_database

START, SPRINT = "customfield_10015", "customfield_10020"
FIELDS = [
    {"id": "summary", "name": "Summary", "custom": False},
    {"id": START, "name": "Start date", "custom": True, "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:datepicker"}},
    {"id": SPRINT, "name": "Sprint", "custom": True, "schema": {"custom": "com.pyxis.greenhopper.jira:gh-sprint"}},
    {"id": "customfield_99", "name": "Start date", "custom": False},  # not a custom field: not the one
]
STATUSES = [{"name": "Task", "statuses": [{"name": "To Do"}, {"name": "In Progress"}, {"name": "Done"}]}, {"name": "Bug", "statuses": [{"name": "To Do"}, {"name": "Blocked"}]}]
USERS = [
    {"displayName": "Ann Lee", "accountType": "atlassian"},
    {"displayName": "Bob Roy", "accountType": "atlassian"},
    {"displayName": "Automation", "accountType": "app"},  # an app is not a person who can be given work
]


class RichJira(FakeJira):
    """The simulated Jira, which also answers for the fields, statuses, boards, sprints and assignable users, and gives the issues the extra fields."""

    def __init__(self, issues, *, extras=None, fields=FIELDS, boards=None, sprints=None, users=USERS, statuses=STATUSES, **kw):
        super().__init__(issues, **kw)
        self.extras = extras or {}
        self.fields = fields
        self.boards = {"RSA": [{"id": 1}, {"id": 2}]} if boards is None else boards
        self.sprints = {1: [{"name": "Sprint 1", "state": "closed"}, {"name": "Sprint 2", "state": "active"}], 2: "kanban"} if sprints is None else sprints
        self.users, self.statuses = users, statuses

    def _raw(self, i, with_history):
        raw = super()._raw(i, with_history)
        raw["fields"].update({"issuetype": {"name": "Task"}, "timeoriginalestimate": None, "timeestimate": None, **self.extras.get(i["key"], {})})
        return raw

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        for fragment, status in self.fail.items():
            if fragment in path:
                self.requests.append(request)
                return httpx.Response(status, json={"errorMessages": ["nope"]})
        if path == "/rest/api/3/field":
            self.requests.append(request)
            return httpx.Response(200, json=self.fields)
        if path.startswith("/rest/api/3/project/") and path.endswith("/statuses"):
            self.requests.append(request)
            return httpx.Response(200, json=self.statuses)
        if path == "/rest/api/3/user/assignable/search":
            self.requests.append(request)
            start, size = int(params["startAt"]), int(params["maxResults"])
            return httpx.Response(200, json=self.users[start : start + size])
        if path == "/rest/agile/1.0/board":
            self.requests.append(request)
            return httpx.Response(200, json={"values": self.boards.get(params["projectKeyOrId"], []), "isLast": True})
        found = path.removeprefix("/rest/agile/1.0/board/").removesuffix("/sprint")
        if path.startswith("/rest/agile/1.0/board/") and found.isdigit():
            self.requests.append(request)
            sprints = self.sprints[int(found)]
            if sprints == "kanban":
                return httpx.Response(400, json={"errorMessages": ["The board does not support sprints"]})
            return httpx.Response(200, json={"values": sprints, "isLast": True})
        return super().__call__(request)


def jira(**kw) -> RichJira:
    issues = [
        issue("RSA-1", title="Planned", category="indeterminate", assignee="Ann Lee", created=stamp(5)),
        issue("RSA-2", title="Bare", category="new", created=stamp(5)),
    ]
    extras = {
        "RSA-1": {"timespent": 3 * 3600 + 1800, "duedate": "2026-10-30", START: "2026-10-19", SPRINT: [{"name": "Sprint 1", "state": "closed"}, {"name": "Sprint 2", "state": "active"}]},
        "RSA-2": {"timespent": None, "duedate": None, START: None, SPRINT: None},
    }
    return RichJira(issues, extras=extras, projects={"RSA": "Rural Support"}, **kw)


def read(fake: FakeJira):
    client = HttpClient(BASE, auth=("e", "t"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return JiraReadinessReader(client, SETTINGS).read_readiness(now=NOW, window_days=14)


def test_each_issue_carries_its_dates_its_time_spent_and_its_sprint() -> None:
    by_key = {i.item_id: i for i in read(jira()).items}
    one, two = by_key["RSA-1"], by_key["RSA-2"]

    assert (one.start_on, one.end_on, one.actual_hours, one.sprint) == (date(2026, 10, 19), date(2026, 10, 30), 3.5, "Sprint 2")
    assert (two.start_on, two.end_on, two.actual_hours, two.sprint) == (None, None, None, None)  # nothing recorded stays nothing


def test_an_issue_in_several_sprints_is_in_the_active_one_else_the_latest() -> None:
    from worklog.readiness_export import _sprint

    assert _sprint([{"name": "A", "state": "closed"}, {"name": "B", "state": "active"}, {"name": "C", "state": "future"}]) == "B"
    assert _sprint([{"name": "A", "state": "closed"}, {"name": "B", "state": "closed"}]) == "B"
    assert _sprint([]) is None and _sprint(None) is None


def test_the_start_date_is_the_custom_field_by_that_name_and_without_one_it_is_missing() -> None:
    plain = jira(fields=[f for f in FIELDS if f["id"] != START])

    [one] = [i for i in read(plain).items if i.item_id == "RSA-1"]

    assert one.start_on is None
    assert one.end_on == date(2026, 10, 30)  # the due date is a standard field and is still read


def test_the_statuses_sprints_and_people_jira_recognises_are_listed_under_the_projects_name() -> None:
    data = read(jira())
    lists = {kind: sorted(k.name for k in data.known if k.kind == kind) for kind in ("state", "sprint", "person")}

    assert lists["state"] == ["Blocked", "Done", "In Progress", "To Do"]  # every status of every issue type, once
    assert lists["sprint"] == ["Sprint 1", "Sprint 2"]  # the kanban board has none and is left out without a word
    assert lists["person"] == ["Ann Lee", "Bob Roy"]  # an app is not a person
    assert {k.project for k in data.known} == {"Rural Support"}
    assert data.problems == []


def test_jira_holds_no_capacity_so_none_is_written() -> None:
    assert read(jira()).capacity == []


def test_a_list_jira_will_not_give_is_left_out_and_named_and_the_rest_is_exported() -> None:
    data = read(jira(fail={"/agile/": 403, "assignable": 403}))

    assert sorted(i.item_id for i in data.items) == ["RSA-1", "RSA-2"]
    assert {k.kind for k in data.known} == {"state"}
    said = " | ".join(data.problems)
    assert "its boards could not be read (HTTP 403)" in said
    assert "who can be assigned could not be read (HTTP 403)" in said


def test_people_are_read_page_by_page() -> None:
    many = [{"displayName": f"Person {n:03d}", "accountType": "atlassian"} for n in range(250)]

    people = [k for k in read(jira(users=many)).known if k.kind == "person"]

    assert len(people) == 250


def test_version_2_is_written_whole_with_every_table(tmp_path: Path) -> None:
    out = tmp_path / "readiness.db"
    write_readiness_database(out, read(jira()))

    with sqlite3.connect(out) as db:
        meta = dict(db.execute("SELECT key, value FROM readiness_meta"))
        row = db.execute("SELECT start_on, end_on, actual_hours, sprint FROM readiness_items WHERE item_id = 'RSA-1'").fetchone()
        kinds = sorted(r[0] for r in db.execute("SELECT DISTINCT kind FROM readiness_known"))
        capacity = db.execute("SELECT COUNT(*) FROM readiness_capacity").fetchone()[0]
    assert meta["version"] == "2"
    assert row == ("2026-10-19", "2026-10-30", 3.5, "Sprint 2")
    assert kinds == ["person", "sprint", "state"]
    assert capacity == 0


def test_every_request_is_a_read() -> None:
    fake = jira()
    read(fake)

    assert {r.method for r in fake.requests if "worklog/list" not in r.url.path} == {"GET"}


def moved(day: int, field: str = "status") -> dict:
    return change(stamp(day), "Ann Lee", (field, "To Do", "In Progress"))


def test_an_issue_has_been_in_its_status_since_the_latest_status_change_else_since_it_was_created() -> None:
    issues = [
        issue("RSA-1", created=stamp(5), histories=[moved(8), moved(12), moved(15, "assignee")]),
        issue("RSA-2", created=stamp(6)),
    ]

    by_key = {i.item_id: i.state_since for i in read(RichJira(issues, projects={"RSA": "Rural Support"})).items}

    assert by_key == {"RSA-1": date(2026, 10, 12), "RSA-2": date(2026, 10, 6)}


def test_a_history_longer_than_a_search_carries_is_read_in_full() -> None:
    class Truncating(RichJira):
        def _raw(self, i, with_history):
            raw = super()._raw(i, with_history)
            raw["changelog"] = {"histories": [], "total": 1}
            return raw

        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/changelog"):
                self.requests.append(request)
                return httpx.Response(200, json={"values": [moved(14)], "isLast": True})
            return super().__call__(request)

    [one] = read(Truncating([issue("RSA-1", created=stamp(5))], projects={"RSA": "Rural Support"})).items

    assert one.state_since == date(2026, 10, 14)


def test_each_sprint_with_both_dates_is_written_with_them_and_its_state(tmp_path: Path) -> None:
    sprints = {1: [{"name": "Sprint 2", "state": "active", "startDate": stamp(19), "endDate": stamp(30)}, {"name": "Unplanned", "state": "future"}], 2: "kanban"}
    out = tmp_path / "readiness.db"

    write_readiness_database(out, read(jira(sprints=sprints)))

    with sqlite3.connect(out) as db:
        assert db.execute("SELECT project, name, state, start_on, end_on FROM readiness_sprints").fetchall() == [("Rural Support", "Sprint 2", "active", "2026-10-19", "2026-10-30")]
