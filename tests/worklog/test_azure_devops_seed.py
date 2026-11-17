from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpx
import pytest

from worklog.azure_devops_seed import Edit, Ledger, Loader, SeedError, _half, _work_chunks, build_plan, check_plan

TZ = ZoneInfo("Asia/Colombo")
ORG = "https://dev.azure.com/demo"
PLAN_FILE = Path(__file__).resolve().parents[2] / "seed" / "azure_devops_poc" / "plan.json"
COMPLETED = "Microsoft.VSTS.Scheduling.CompletedWork"


def mini_plan() -> dict:
    return {
        "product": "Demo Project",
        "process": "Agile",
        "capacity_hours_per_person_per_week": 20,
        "people": [
            {"key": "Lead", "name": "Ana Lead", "job_title": "Lead", "focus": "", "account_email": None},
            {"key": "DevA", "name": "Ben Dev", "job_title": "Developer", "focus": "", "account_email": None},
        ],
        "epics": {"E1": "Foundation"},
        "sprints": [
            {"sprint": 1, "start": "2026-11-09", "end": "2026-11-13", "goal": "g", "stories": 1, "points": 3, "hours": 40, "by_role": {}},
            {"sprint": 2, "start": "2026-11-16", "end": "2026-11-20", "goal": "g", "stories": 1, "points": 3, "hours": 40, "by_role": {}},
        ],
        "stories": [
            {
                "id": "US1",
                "epic": "E1",
                "sprint": 1,
                "title": "Build from a clean clone",
                "story_points": 3,
                "description": "Run one command & have the app <running>.",
                "tasks": [
                    {"title": "Set up the repository", "assigned_to": "Ana Lead", "role": "Lead", "original_estimate_hours": 6},
                    {"title": "Write the build script", "assigned_to": "Ben Dev", "role": "DevA", "original_estimate_hours": 10},
                ],
            },
            {
                "id": "US2",
                "epic": "E1",
                "sprint": 2,
                "title": "Sign in",
                "story_points": 3,
                "description": "A user signs in.",
                "tasks": [{"title": "Sign-in form", "assigned_to": "Ben Dev", "role": "DevA", "original_estimate_hours": 8}],
            },
        ],
    }


class FakeAzureDevOps:
    """Just enough of Azure DevOps to record what the loader sends."""

    def __init__(self, existing_items: int = 0, fail_on: str | None = None) -> None:
        self.requests: list[tuple[str, str, object]] = []
        self.next_id = 100
        self.existing_items = existing_items
        self.fail_on = fail_on
        self.iterations: dict[str, str] = {}
        self.dateless: set[str] = set()  # iterations that already exist with no dates, as Azure DevOps makes "Sprint 1"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, url, body))
        if self.fail_on and self.fail_on in url:
            return httpx.Response(400, json={"message": "TF401349: not allowed"})
        if request.method == "POST" and url.endswith("wit/wiql?api-version=7.1"):
            return httpx.Response(200, json={"workItems": [{"id": i} for i in range(self.existing_items)]})
        if "classificationnodes/iterations" in url:
            if request.method == "GET":
                dates = {"startDate": "2026-01-01T00:00:00Z", "finishDate": "2026-01-02T00:00:00Z"}
                return httpx.Response(
                    200, json={"children": [{"name": n, "identifier": g, "attributes": {} if n in self.dateless else dates} for n, g in self.iterations.items()]}
                )
            self.iterations[body["name"]] = f"guid-{body['name']}"
            return httpx.Response(200, json={"name": body["name"], "identifier": self.iterations[body["name"]]})
        if "teamsettings/iterations" in url:
            return httpx.Response(200, json={"value": []})
        if request.method == "POST" and "/workitems/$" in url:
            self.next_id += 1
            return httpx.Response(200, json={"id": self.next_id})
        if request.method == "PATCH" and "classificationnodes" in url:
            return httpx.Response(200, json={})
        if request.method == "PATCH":
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": f"unexpected {request.method} {url}"})

    def writes(self, method: str) -> list[tuple[str, object]]:
        return [(u, b) for m, u, b in self.requests if m == method and ("workitems" in u.lower())]



def loader(tmp_path: Path, fake: FakeAzureDevOps, identities: dict[str, str] | None = None) -> Loader:
    return Loader(ORG, "Demo Project", "token", Ledger(tmp_path / "ledger.json"), identities or {}, transport=httpx.MockTransport(fake), log=lambda *_: None)


def field_value(patch: list[dict], name: str):
    for op in patch:
        if op["path"] == f"/fields/{name}":
            return op["value"]
    return None


# -- the real plan ----------------------------------------------------------------------------------------------------------------


def test_the_real_plan_builds_and_is_consistent() -> None:
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
    load = build_plan(plan, TZ)
    assert len(load.iterations) == 6
    assert sorted({i.type for i in load.items}) == ["Epic", "Task", "User Story"]
    assert sum(1 for i in load.items if i.type == "Task") == 84
    assert check_plan(load, plan) == []


def test_every_task_ends_with_exactly_its_estimate_completed() -> None:
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
    load = build_plan(plan, TZ)
    for item in load.items:
        if item.type == "Task":
            last = load.edits_of(item.key)[-1]
            assert last.fields[COMPLETED] == item.fields["Microsoft.VSTS.Scheduling.OriginalEstimate"]
            assert last.fields["System.State"] == "Closed"
            assert last.fields["Microsoft.VSTS.Scheduling.RemainingWork"] == 0


def test_no_edit_adds_more_than_the_report_will_count() -> None:
    """The report ignores a single edit of more than 16 h, so one that large would silently vanish from the demo."""
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
    load = build_plan(plan, TZ)
    previous: dict[str, float] = {}
    for e in sorted(load.edits, key=lambda e: e.when):
        if COMPLETED in e.fields:
            assert e.fields[COMPLETED] - previous.get(e.item_key, 0) <= 16
            previous[e.item_key] = e.fields[COMPLETED]


def test_edits_fall_on_working_days_of_their_sprint() -> None:
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
    load = build_plan(plan, TZ)
    sprint_of = {i.key: i.sprint for i in load.items}
    windows = {s["sprint"]: (s["start"], s["end"]) for s in plan["sprints"]}
    for e in load.edits:
        if e.item_key.count(".") and sprint_of[e.item_key]:
            start, end = windows[sprint_of[e.item_key]]
            assert start <= e.when.date().isoformat() <= end
            assert e.when.weekday() < 5


def test_checking_catches_a_person_over_their_day() -> None:
    plan = mini_plan()
    plan["stories"][0]["tasks"][1]["original_estimate_hours"] = 10
    load = build_plan(plan, TZ)
    load.edits.append(Edit("US1.T2", load.edits_of("US1.T2")[0].when.replace(hour=17, minute=59), "Ben Dev", {COMPLETED: 10.0}))
    assert any("over" in p or "down" in p or "order" in p for p in check_plan(load, plan))


def test_a_task_assigned_to_someone_outside_the_plan_is_refused() -> None:
    plan = mini_plan()
    plan["stories"][0]["tasks"][0]["assigned_to"] = "Nobody"
    with pytest.raises(SeedError, match="not in the plan's people"):
        build_plan(plan, TZ)


@pytest.mark.parametrize("position,estimate", [(0, 30), (0, 100), (30, 60), (44, 44), (100, 120), (3, 7)])
def test_chunks_add_up_and_follow_the_days(position: int, estimate: int) -> None:
    pieces = _work_chunks(position, estimate, 44)
    assert sum(t for _, t in pieces) == estimate
    assert [d for d, _ in pieces] == sorted({d for d, _ in pieces})
    assert all(t > 0 for _, t in pieces)
    assert all(t % 5 == 0 for _, t in pieces[:-1])


def test_half_rounds_to_half_hours() -> None:
    assert [_half(t) for t in (0, 2, 3, 7, 8, 44)] == [0, 0, 5, 5, 10, 45]


# -- writing ----------------------------------------------------------------------------------------------------------------------


def test_run_creates_sprints_then_items_with_parents_and_back_dated_fields(tmp_path: Path) -> None:
    fake = FakeAzureDevOps()
    load = build_plan(mini_plan(), TZ)
    counts = loader(tmp_path, fake, {"Ana Lead": "ana@example.com", "Ben Dev": "ben@example.com"}).run(load, datetime(2026, 11, 20, 12, 0, tzinfo=TZ))
    assert counts["created"] == 6  # 1 epic, 2 stories, 3 tasks
    assert fake.iterations == {"Sprint 1": "guid-Sprint 1", "Sprint 2": "guid-Sprint 2"}
    creates = [(u, b) for u, b in fake.writes("POST") if "/workitems/$" in u]
    kinds = [unquote(re.search(r"/workitems/\$([^?]+)", u).group(1)) for u, _ in creates]
    assert kinds == ["Epic", "User Story", "Task", "Task", "User Story", "Task"]


def test_a_created_task_carries_estimate_iteration_assignee_and_a_past_creation_time(tmp_path: Path) -> None:
    fake = FakeAzureDevOps()
    load = build_plan(mini_plan(), TZ)
    loader(tmp_path, fake, {"Ana Lead": "ana@example.com", "Ben Dev": "ben@example.com"}).run(load, datetime(2026, 11, 20, 12, 0, tzinfo=TZ))
    url, body = next((u, b) for u, b in fake.writes("POST") if field_value(b, "System.Title") == "Write the build script")
    assert "bypassRules=true" in url
    assert field_value(body, "Microsoft.VSTS.Scheduling.OriginalEstimate") == 10
    assert field_value(body, "System.IterationPath") == "Demo Project\\Sprint 1"
    assert field_value(body, "System.AssignedTo") == "ben@example.com"
    assert field_value(body, "System.CreatedBy") == "ana@example.com"
    assert field_value(body, "System.CreatedDate").startswith("2026-11-09T")
    parent = [op for op in body if op["path"] == "/relations/-"][0]["value"]
    assert parent["rel"] == "System.LinkTypes.Hierarchy-Reverse" and parent["url"].startswith(f"{ORG}/_apis/wit/workItems/")
    assert not any(op["path"].startswith("/fields/_") for op in body)


def test_edits_are_made_as_the_assignee_at_their_past_time_and_never_in_the_future(tmp_path: Path) -> None:
    fake = FakeAzureDevOps()
    load = build_plan(mini_plan(), TZ)
    as_of = datetime(2026, 11, 11, 23, 59, tzinfo=TZ)  # Wednesday of sprint 1
    loader(tmp_path, fake, {"Ana Lead": "ana@example.com", "Ben Dev": "ben@example.com"}).run(load, as_of)
    patches = fake.writes("PATCH")
    assert patches
    for url, body in patches:
        assert "bypassRules=true" in url
        assert datetime.fromisoformat(field_value(body, "System.ChangedDate").replace("Z", "+00:00")) <= as_of
        assert field_value(body, "System.ChangedBy") in ("ana@example.com", "ben@example.com")
    sprint_two_task = [i for i in load.items if i.key == "US2.T1"][0]
    assert all(e.when > as_of for e in load.edits_of(sprint_two_task.key))


def test_every_edit_of_a_day_is_made_in_working_hours_so_a_report_at_half_past_five_sees_the_whole_day() -> None:
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
    load = build_plan(plan, TZ)
    work = [e for e in load.edits if "Microsoft.VSTS.Scheduling.CompletedWork" in e.fields]
    assert work
    for edit in load.edits:
        minutes = edit.when.hour * 60 + edit.when.minute
        assert 9 * 60 + 30 <= minutes <= 17 * 60, f"{edit.item_key} is edited at {edit.when:%H:%M}"
    assert all(e.when.hour * 60 + e.when.minute <= 16 * 60 for e in work)  # time is logged by 16:00; a story or epic may close up to an hour later


def test_closing_an_item_records_the_time_it_was_closed_not_the_time_of_loading(tmp_path: Path) -> None:
    fake = FakeAzureDevOps()
    load = build_plan(mini_plan(), TZ)
    loader(tmp_path, fake).run(load, datetime(2026, 11, 20, 12, 0, tzinfo=TZ))
    closing = [b for _, b in fake.writes("PATCH") if field_value(b, "System.State") == "Closed"]
    others = [b for _, b in fake.writes("PATCH") if field_value(b, "System.State") != "Closed"]
    assert closing and others
    for body in closing:
        assert field_value(body, "Microsoft.VSTS.Common.ClosedDate") == field_value(body, "System.ChangedDate")
    assert all(field_value(body, "Microsoft.VSTS.Common.ClosedDate") is None for body in others)


def test_a_sprint_that_exists_without_dates_gets_its_dates(tmp_path: Path) -> None:
    fake = FakeAzureDevOps()
    fake.iterations["Sprint 1"] = "guid-Sprint 1"
    fake.dateless.add("Sprint 1")
    loader(tmp_path, fake).run(build_plan(mini_plan(), TZ), datetime(2026, 11, 9, 8, 0, tzinfo=TZ))
    patched = [(u, b) for m, u, b in fake.requests if m == "PATCH" and "classificationnodes" in u]
    assert len(patched) == 1
    assert patched[0][0].split("?")[0].endswith("/iterations/Sprint%201")
    assert patched[0][1]["attributes"] == {"startDate": "2026-11-09T00:00:00Z", "finishDate": "2026-11-13T00:00:00Z"}
    assert not [r for r in fake.requests if r[0] == "POST" and r[2] and r[2].get("name") == "Sprint 1"]  # it is not created a second time


def test_a_second_run_adds_nothing_twice(tmp_path: Path) -> None:
    load = build_plan(mini_plan(), TZ)
    as_of = datetime(2026, 11, 20, 12, 0, tzinfo=TZ)
    first = FakeAzureDevOps()
    a = loader(tmp_path, first).run(load, as_of)
    second = FakeAzureDevOps()
    b = loader(tmp_path, second).run(load, as_of)
    assert a["created"] > 0 and a["edits"] > 0
    assert b == {"created": 0, "edits": 0}
    assert second.writes("POST") == [] or all("classification" in u or "teamsettings" in u for u, _ in second.writes("POST"))
    assert second.writes("PATCH") == []


def test_a_later_run_applies_only_the_edits_that_have_since_come_due(tmp_path: Path) -> None:
    load = build_plan(mini_plan(), TZ)
    early = FakeAzureDevOps()
    a = loader(tmp_path, early).run(load, datetime(2026, 11, 10, 23, 59, tzinfo=TZ))
    later = FakeAzureDevOps()
    b = loader(tmp_path, later).run(load, datetime(2026, 11, 20, 23, 59, tzinfo=TZ))
    assert b["created"] == 0
    assert a["edits"] + b["edits"] == len(load.edits)


def test_it_refuses_to_add_a_second_copy_when_the_project_already_has_work_items(tmp_path: Path) -> None:
    fake = FakeAzureDevOps(existing_items=3)
    with pytest.raises(SeedError, match="already has 3 work item"):
        loader(tmp_path, fake).run(build_plan(mini_plan(), TZ), datetime(2026, 11, 20, tzinfo=TZ))
    assert fake.writes("POST") == [] and fake.writes("PATCH") == []


def test_only_one_story_loads_that_story_with_its_epic_and_tasks(tmp_path: Path) -> None:
    fake = FakeAzureDevOps()
    counts = loader(tmp_path, fake).run(build_plan(mini_plan(), TZ), datetime(2026, 11, 20, tzinfo=TZ), only_story="US1")
    assert counts["created"] == 4  # the epic, the story and its two tasks
    titles = [field_value(b, "System.Title") for _, b in fake.writes("POST")]
    assert "Sign in" not in titles and "Build from a clean clone" in titles


def test_unknown_story_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SeedError, match="no user story 'US9'"):
        loader(tmp_path, FakeAzureDevOps()).run(build_plan(mini_plan(), TZ), datetime(2026, 11, 20, tzinfo=TZ), only_story="US9")


def test_a_refused_write_stops_the_run_and_keeps_what_was_done(tmp_path: Path) -> None:
    fake = FakeAzureDevOps(fail_on="$Task")
    ledger_path = tmp_path / "ledger.json"
    with pytest.raises(SeedError, match="400"):
        loader(tmp_path, fake).run(build_plan(mini_plan(), TZ), datetime(2026, 11, 20, tzinfo=TZ))
    saved = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert set(saved["items"]) == {"E1", "US1"}  # the epic and the first story were made; the run stopped at that story's first task


def test_the_token_is_never_in_a_url_or_body(tmp_path: Path) -> None:
    fake = FakeAzureDevOps()
    loader(tmp_path, fake).run(build_plan(mini_plan(), TZ), datetime(2026, 11, 20, tzinfo=TZ))
    assert "token" not in json.dumps([(u, b) for _, u, b in fake.requests])


def test_the_plan_is_not_changed_by_building_it() -> None:
    plan = mini_plan()
    before = copy.deepcopy(plan)
    build_plan(plan, TZ)
    assert plan == before
