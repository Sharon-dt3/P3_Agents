from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote

import httpx
import pytest

from p1.storage.db import init_db
from worklog import activity_job, job
from worklog.azure_devops_activity import AzureDevOpsActivityReader
from worklog.config import ConfigError, parse_project_config
from worklog.http import HttpClient
from worklog.jira_activity import render_activity
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import AzureDevOpsSettings, SourceError
from worklog.testing import RecordingPublisher, project_data
from worklog.wiring import build_sources

ORG = "https://dev.azure.com/dt3"
SETTINGS = AzureDevOpsSettings(organization_url=ORG, project="", timezone="Asia/Colombo")
NOW = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)  # 13:30 Thursday in Colombo
MON, THU = date(2026, 10, 19), date(2026, 10, 22)
COMPLETED = "Microsoft.VSTS.Scheduling.CompletedWork"

TYPES = [
    {
        "name": "Task",
        "states": [
            {"name": "To Do", "category": "Proposed"},
            {"name": "Doing", "category": "InProgress"},
            {"name": "Done", "category": "Completed"},
            {"name": "Removed", "category": "Removed"},
        ],
    },
    {
        "name": "Bug",
        "states": [
            {"name": "New", "category": "Proposed"},
            {"name": "Active", "category": "InProgress"},
            {"name": "Resolved", "category": "Resolved"},
            {"name": "Closed", "category": "Completed"},
        ],
    },
]


def who(email, name):
    return {"uniqueName": email, "displayName": name}


ANN, BOB = who("ann@example.invalid", "Ann Lee"), who("bob@example.invalid", "Bob Roy")


def update(rev, editor, when, **fields):
    changes = {name: (value if isinstance(value, dict) else {"newValue": value}) for name, value in fields.items()}
    changes["System.ChangedDate"] = {"newValue": when}
    return {"id": rev, "rev": rev, "revisedBy": editor, "revisedDate": when, "fields": changes}


def work_item(
    title="Build the thing",
    kind="Task",
    state="To Do",
    assigned=None,
    created="2026-10-01T05:00:00Z",
    changed="2026-10-01T05:00:00Z",
    closed=None,
    updates=(),
):
    return {
        "type": kind,
        "fields": {
            "System.Title": title,
            "System.WorkItemType": kind,
            "System.State": state,
            "System.AssignedTo": assigned,
            "System.CreatedDate": created,
            "System.ChangedDate": changed,
            "Microsoft.VSTS.Common.ClosedDate": closed,
        },
        "updates": list(updates),
    }


class FakeOrg:
    """Answers the calls the Azure DevOps activity reader makes, with the shapes Azure DevOps' documentation describes."""

    def __init__(self, projects, fail=None, types=TYPES):
        self.projects = projects  # {name: {id: work_item}}
        self.fail = fail or {}
        self.types = types
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0]
        for fragment, status in self.fail.items():
            if fragment in path:
                return httpx.Response(status, json={"message": "nope"})
        if path == "/dt3/_apis/projects":
            names = list(self.projects)  # in the order they were given, not sorted: Azure DevOps makes no promise about the order
            skip, top = int(request.url.params.get("$skip", 0)), int(request.url.params.get("$top", 100))
            return httpx.Response(200, json={"count": len(names), "value": [{"name": n} for n in names[skip : skip + top]]})
        match = re.match(r"^/dt3/([^/]+)/_apis/(.*)$", path)
        if not match or unquote(match.group(1)) not in self.projects:
            return httpx.Response(404, json={})
        items, rest = self.projects[unquote(match.group(1))], match.group(2)
        if rest == "wit/workitemtypes":
            return httpx.Response(200, json={"count": len(self.types), "value": self.types})
        if rest == "wit/wiql":
            return httpx.Response(200, json={"workItems": [{"id": i} for i in sorted(items)]})
        if rest == "wit/workitemsbatch":
            ids = json.loads(request.content)["ids"]
            assert len(ids) <= 200
            return httpx.Response(200, json={"count": len(ids), "value": [{"id": i, "fields": items[i]["fields"]} for i in ids if i in items]})
        found = re.match(r"^wit/workitems/(\d+)/updates$", rest)
        if found:
            item_id = int(found.group(1))
            if item_id not in items or items[item_id].get("gone"):  # "gone": listed, but its history answers 404
                return httpx.Response(404, json={})
            top, skip = int(request.url.params.get("$top", 200)), int(request.url.params.get("$skip", 0))
            page = items[item_id]["updates"][skip : skip + top]
            return httpx.Response(200, json={"count": len(page), "value": page})
        return httpx.Response(404)


def reader(fake, settings=SETTINGS):
    client = HttpClient(ORG, auth=("", "pat"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return AzureDevOpsActivityReader(client, settings)


def read(fake, first=MON, last=THU, only=(), settings=SETTINGS):
    return reader(fake, settings).read(first, last, now=NOW, only=only)


def plain(text):
    return re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)


def report(fake, **kw):
    return plain(render_activity(read(fake, **kw)))


def linked(fake, **kw):
    return render_activity(read(fake, **kw))


THU_MORNING = "2026-10-22T04:00:00.1234567Z"  # 09:30 Thursday in Colombo
WED = "2026-10-21T08:00:00Z"


def busy_org():
    """One project: Ann moves an item and logs 2h on it, Bob comments and edits another; one item is done, one is idle, one removed."""
    return FakeOrg(
        {
            "Proj A": {
                101: work_item(
                    "Wire the API",
                    state="Doing",
                    assigned=ANN,
                    changed=THU_MORNING,
                    updates=[
                        update(1, ANN, "2026-10-01T05:00:00Z", **{"System.State": "To Do", "System.Title": "Wire the API", "System.CreatedDate": "2026-10-01T05:00:00Z"}),
                        update(2, ANN, THU_MORNING, **{"System.State": {"oldValue": "To Do", "newValue": "Doing"}, "System.Rev": 2, COMPLETED: {"oldValue": 0, "newValue": 2}}),
                    ],
                ),
                102: work_item(
                    "Write the docs",
                    state="To Do",
                    assigned=BOB,
                    changed=THU_MORNING,
                    updates=[
                        update(1, BOB, "2026-10-01T05:00:00Z", **{"System.State": "To Do"}),
                        update(2, BOB, THU_MORNING, **{"System.History": "Looks good, starting soon", "System.Description": {"oldValue": "a", "newValue": "b"}}),
                    ],
                ),
                103: work_item("Old finished thing", state="Done", assigned=ANN, closed="2026-09-01T05:00:00Z"),
                104: work_item("Dropped idea", state="Removed"),
            }
        }
    )


# ---- finding the projects


def test_with_no_project_named_it_lists_every_project_the_token_can_see_and_reads_each():
    fake = FakeOrg({"Zeta": {1: work_item()}, "Alpha": {2: work_item()}})
    summary = read(fake)
    assert [p.key for p in summary.projects] == ["Alpha", "Zeta"]
    assert any(r.url.path == "/dt3/_apis/projects" for r in fake.requests)


def test_a_named_project_is_read_without_asking_which_projects_exist():
    fake = FakeOrg({"Alpha": {1: work_item()}, "Zeta": {2: work_item()}})
    summary = read(fake, settings=AzureDevOpsSettings(organization_url=ORG, project="", projects=("Zeta",), timezone="Asia/Colombo"))
    assert [p.key for p in summary.projects] == ["Zeta"]
    assert not any(r.url.path == "/dt3/_apis/projects" for r in fake.requests)


def test_the_single_project_setting_works_the_same_way():
    fake = FakeOrg({"Alpha": {1: work_item()}, "Zeta": {2: work_item()}})
    summary = read(fake, settings=AzureDevOpsSettings(organization_url=ORG, project="Alpha", timezone="Asia/Colombo"))
    assert [p.key for p in summary.projects] == ["Alpha"]


def test_only_limits_the_projects_and_an_unknown_one_is_refused():
    fake = FakeOrg({"Alpha": {1: work_item()}, "Zeta": {2: work_item()}})
    assert [p.key for p in read(fake, only=("Alpha",)).projects] == ["Alpha"]
    with pytest.raises(SourceError, match="no projects among Nope"):
        read(fake, only=("Nope",))


def test_projects_over_several_pages_are_all_found():
    fake = FakeOrg({f"P{n:03d}": {1: work_item()} for n in range(130)})
    assert len(read(fake).projects) == 130


# ---- progress


def test_work_items_are_counted_by_the_category_of_their_state_and_removed_ones_are_left_out():
    text = report(busy_org())
    assert "- **Proj A**: 3 work items (1 to do, 1 in progress, 1 done)" in text  # the removed item is not part of the project's work


@pytest.mark.parametrize("spelling", ["Completed", "Complete"])
def test_a_finished_state_is_done_whichever_way_the_api_spells_its_category(spelling):
    """A real organisation answers "Completed" for Agile's Closed. Read as unknown, every closed item silently left the report."""
    reader_ = AzureDevOpsActivityReader.__new__(AzureDevOpsActivityReader)
    reader_._url = lambda project, path: "u"
    reader_._params = lambda **extra: {}
    reader_._client = type("C", (), {"get_json": lambda self, url, params=None: {"value": [{"name": "Task", "states": [{"name": "Closed", "category": spelling}]}]}})()
    assert reader_._categories("P", []) == {("Task", "Closed"): "Done"}


def test_when_the_states_cannot_be_read_they_are_grouped_by_their_names_and_the_report_says_so():
    org = busy_org()
    org.fail = {"/wit/workitemtypes": 403}
    summary = read(org)
    assert summary.projects[0].counts == {"To Do": 1, "In Progress": 1, "Done": 1}
    assert any("states could not be read" in p for p in summary.problems)


def test_what_happened_in_the_period_counts_created_resolved_and_touched():
    org = FakeOrg(
        {
            "Proj A": {
                1: work_item(created="2026-10-20T05:00:00Z", changed=THU_MORNING, updates=[update(1, ANN, "2026-10-20T05:00:00Z", **{"System.State": "To Do"})]),
                2: work_item(state="Done", closed="2026-10-21T08:00:00Z", changed="2026-10-21T08:00:00Z", updates=[update(2, BOB, "2026-10-21T08:00:00Z", **{"System.State": {"oldValue": "Doing", "newValue": "Done"}})]),
            }
        }
    )
    text = report(org)
    assert "In the period: 1 created, 1 resolved, 1 touched" in text


def test_people_changes_are_listed_with_friendly_field_names_and_creation_edits_are_not_changes():
    text = report(busy_org())
    assert "- **Ann Lee**: 2 changes on 1 work item in Proj A (status 1, completed work 1)" in text  # System.Rev is noise; revision 1 is the creation
    assert "- **Bob Roy**: 1 change on 1 work item in Proj A (description 1); 1 comment" in text


def test_board_columns_that_follow_a_state_change_are_not_extra_changes_but_a_card_moved_on_its_own_is():
    marker = "WEF_D1F58D87B78542B8A1D066041650BDA7_Kanban.Column"
    org = FakeOrg(
        {
            "Proj A": {
                1: work_item(
                    state="Doing",
                    changed=THU_MORNING,
                    updates=[
                        update(1, ANN, "2026-10-20T05:00:00Z", **{"System.State": "To Do"}),
                        # a state change: the column and the marker follow it by themselves
                        update(2, ANN, WED, **{"System.State": {"oldValue": "To Do", "newValue": "Doing"}, "System.BoardColumn": "Doing", "System.BoardColumnDone": False, marker: "Doing"}),
                        # a person dragging the card to another column, with no state change
                        update(3, ANN, THU_MORNING, **{"System.BoardColumn": {"oldValue": "Doing", "newValue": "In review"}, marker: "In review"}),
                    ],
                )
            }
        }
    )
    text = report(org)
    assert "  - Ann Lee: 2 changes (status 1, BoardColumn 1)" in text  # the state change once, and the card she moved on her own once
    assert "WEF_" not in text and "Kanban" not in text


def test_a_state_move_is_listed_with_before_after_who_and_day():
    text = report(busy_org())
    assert "#101 Wire the API: To Do → Doing (Ann Lee, Thu 22 Oct)" in text


def test_changes_outside_the_period_are_not_counted():
    org = FakeOrg(
        {
            "Proj A": {
                1: work_item(
                    changed=WED,
                    updates=[update(2, ANN, "2026-10-12T08:00:00Z", **{"System.Title": {"oldValue": "x", "newValue": "y"}}), update(3, ANN, WED, **{"System.Title": {"oldValue": "y", "newValue": "z"}})],
                )
            }
        }
    )
    text = report(org, first=THU, last=THU)
    assert "No changes or comments in Azure DevOps today." in text


def test_who_has_what_assigned_counts_open_items_by_category_and_ignores_done_and_unassigned():
    text = report(busy_org())
    assert "Ann Lee has 1 open work item assigned (0 to do, 1 in progress)" in text  # #103 is done
    assert "Bob Roy has 1 open work item assigned (1 to do, 0 in progress)" in text


def test_a_build_service_without_an_email_is_named_as_an_app_not_a_person():
    org = FakeOrg(
        {
            "Proj A": {
                1: work_item(
                    changed=THU_MORNING,
                    updates=[update(2, {"uniqueName": "Project Collection Build Service (dt3)", "displayName": "Project Collection Build Service (dt3)"}, THU_MORNING, **{"System.Tags": "x"})],
                )
            }
        }
    )
    assert "Project Collection Build Service (dt3) (app)" in report(org)


def test_an_assignee_is_the_display_name_and_none_is_unassigned():
    org = FakeOrg({"P": {1: work_item(state="Doing", assigned=None), 2: work_item(state="Doing", assigned=ANN)}})
    text = report(org)
    assert "Ann Lee has 1 open work item" in text and "None" not in text


# ---- effort


def test_completed_work_edits_become_effort_for_the_editor_against_the_day():
    text = report(busy_org())
    assert "## Effort logged in Azure DevOps, against the day" in text
    assert "- **Ann Lee**: 2h logged of 32h expected (30h short): Proj A 2h" in text
    assert "Azure DevOps keeps one running total of Completed Work per work item" in text  # the hours are derived, and it says how


def test_people_active_without_recording_time_are_named_with_what_they_are_short():
    text = report(busy_org())
    assert "- **Bob Roy**: 0m logged of 32h expected (32h short). Active in Proj A (2 changes and comments) but no effort logged" in text


def test_time_recorded_is_listed_per_person_and_project_with_each_day():
    text = report(busy_org())
    assert "## Time logged in Azure DevOps" in text
    assert "- **Ann Lee** in Proj A: 2h on 1 work item (Thu 22 Oct 2h)" in text


def test_nobody_recording_time_says_so_and_does_not_claim_when_anyone_last_did():
    org = FakeOrg({"P": {1: work_item(state="Doing")}})
    text = report(org)
    assert "- Nobody logged time in this period." in text
    assert "most recent time logged" not in text


def test_the_effort_section_applies_the_projects_working_days_and_hours():
    summary = read(busy_org())
    text = plain(render_activity(summary, working_days=("Thu",), expected_minutes=420))
    assert "Expected: 7h a day for 1 working day (7h)." in text


# ---- what could not be counted makes the report incomplete


def lowered_hours_org():
    return FakeOrg(
        {
            "P": {
                1: work_item(
                    changed=THU_MORNING,
                    updates=[update(2, ANN, THU_MORNING, **{COMPLETED: {"oldValue": 5, "newValue": 3}})],
                )
            }
        }
    )


def test_a_correction_that_lowers_completed_work_is_listed_as_not_counted_and_the_report_is_incomplete():
    summary = read(lowered_hours_org())
    assert len(summary.problems) == 1 and "was reduced by 2h" in summary.problems[0]
    text = plain(render_activity(summary))
    assert "## Not counted: this report is incomplete" in text
    assert "1 thing could not be read or turned into time" in text


def test_a_report_with_nothing_uncounted_has_no_incomplete_section():
    assert "Not counted" not in report(busy_org())


def test_an_item_whose_history_cannot_be_read_is_a_problem_and_the_others_are_still_read():
    org = busy_org()
    org.projects["Proj A"][102]["gone"] = True
    summary = read(org)
    assert any("work item 102: its history cannot be read" in p for p in summary.problems)
    assert any(c.author == "Ann Lee" for c in summary.projects[0].changes)


def test_a_project_the_token_cannot_open_is_listed_and_the_others_are_still_in_the_report():
    org = FakeOrg({"Open": {1: work_item(state="Doing")}, "Closed": {2: work_item()}}, fail={"/Closed/": 403})
    summary = read(org)
    assert [p.key for p in summary.projects] == ["Open"]
    assert any("project Closed: it cannot be read (HTTP 403)" in p for p in summary.problems)


def test_when_no_project_can_be_read_nothing_is_reported():
    org = FakeOrg({"Closed": {1: work_item()}}, fail={"/Closed/": 403})
    with pytest.raises(SourceError, match="none of the Azure DevOps projects could be read"):
        read(org)


def test_many_problems_are_capped_with_a_count_of_the_rest():
    updates = [update(n, ANN, THU_MORNING, **{COMPLETED: {"oldValue": 10, "newValue": 9}}) for n in range(2, 16)]
    text = report(FakeOrg({"P": {1: work_item(changed=THU_MORNING, updates=updates)}}))
    assert "14 things could not be read" in text and "and 4 more" in text


# ---- failures are failures, not empty reports


def test_a_refused_login_is_a_clear_failure_and_not_an_empty_report():
    with pytest.raises(SourceError, match="rejected the credentials"):
        read(FakeOrg({"P": {1: work_item()}}, fail={"/_apis/projects": 401}))


def test_a_token_that_cannot_list_projects_is_told_what_scope_it_needs():
    with pytest.raises(SourceError, match="Project and Team: Read"):
        read(FakeOrg({"P": {1: work_item()}}, fail={"/_apis/projects": 403}))


def test_an_unexpected_reply_is_a_failure_not_a_guess():
    def odd(request):
        return httpx.Response(200, json={"surprise": True})

    with pytest.raises(SourceError, match="not in the expected shape"):
        reader(odd).read(MON, THU, now=NOW)


def test_a_project_with_more_work_items_than_one_query_can_list_asks_for_an_area_path():
    org = FakeOrg({"P": {1: work_item()}}, fail={"/wit/wiql": 400})
    with pytest.raises(SourceError, match="area_path"):
        read(org)


def test_the_reader_only_reads_nothing_is_ever_written():
    fake = busy_org()
    read(fake)
    writes = [r for r in fake.requests if r.method not in ("GET", "POST")]
    posts = [r for r in fake.requests if r.method == "POST"]
    assert not writes
    assert posts and all(r.url.path.endswith(("/wit/wiql", "/wit/workitemsbatch")) for r in posts)  # reading queries, not changing anything


# ---- how it reads, and its links


def test_the_report_is_headed_and_worded_for_azure_devops_not_jira():
    text = report(busy_org())
    assert text.startswith("**Azure DevOps activity: ")
    assert "Read from dev.azure.com/dt3 at 13:30 (Asia/Colombo), today included. This is what the Azure DevOps account used can see: 1 project." in text
    assert "Jira" not in text and "issue" not in text


def test_a_project_whose_key_is_its_name_is_shown_once():
    assert "- **Proj A**:" in report(busy_org()) and "Proj A, Proj A" not in report(busy_org())


def test_projects_and_work_items_link_to_azure_devops_and_a_name_with_a_space_is_encoded():
    text = linked(busy_org())
    assert f"[Proj A]({ORG}/Proj%20A)" in text
    assert f"[#101]({ORG}/_workitems/edit/101)" in text


def queries(text):
    """{the words of each count link: the query it opens}, read back from the addresses in the report."""
    from urllib.parse import parse_qs, urlsplit

    found = {}
    for words, address in re.findall(r"\[([^\]]+)\]\((https?://[^)]*_queries/query/[^)]*)\)", text):
        found[words] = (address, parse_qs(urlsplit(address).query)["wiql"][0])
    return found


def test_a_count_opens_a_query_for_exactly_the_work_items_it_counts():
    found = queries(linked(busy_org()))
    assert found["3 work items"][1].endswith("WHERE [System.TeamProject] = 'Proj A' ORDER BY [System.Id]")
    assert "WHERE [System.Id] IN (102) ORDER BY" in found["1 to do"][1]
    assert "WHERE [System.Id] IN (101) ORDER BY" in found["1 in progress"][1]
    assert "WHERE [System.Id] IN (103) ORDER BY" in found["1 done"][1]
    assert all(address.startswith(f"{ORG}/Proj%20A/_queries/query/?wiql=") for address, _ in found.values())
    assert "[System.Title]" in found["1 done"][1] and "[System.AssignedTo]" in found["1 done"][1]  # the table shows the items, not only their numbers


def test_the_query_is_encoded_so_that_no_bracket_space_or_comma_reaches_the_address_raw():
    address = next(iter(queries(linked(busy_org())).values()))[0]
    assert re.fullmatch(r"[A-Za-z0-9%_.~/:=?-]+", address)


def test_a_list_of_more_work_items_than_the_limit_stays_plain_text_and_only_whole_numbers_are_linked():
    from worklog.jira_activity import _AzureLinks

    links = _AzureLinks(ORG, max_keys=2, default_project="Proj A")
    assert links.issues("3 resolved", [1, 2, 3]) == "3 resolved"
    assert links.issues("2 resolved", [1, 2]).startswith("[2 resolved](")
    assert links.issues("2 resolved", ["12", "12"]).startswith("[2 resolved](") and "IN%20%2812%29" in links.issues("2 resolved", ["12", "12"])
    assert links.issues("1 touched", ["1) OR (1=1"]) == "1 touched"  # nothing but a whole number is ever put into the query
    assert links.issues("0 resolved", []) == "0 resolved"
    assert _AzureLinks(ORG, max_keys=2).issues("2 resolved", [1, 2]) == "2 resolved"  # no project to open it in


def test_a_project_name_with_an_apostrophe_cannot_break_out_of_the_query():
    from urllib.parse import parse_qs, urlsplit

    from worklog.jira_activity import _AzureLinks

    address = _AzureLinks(ORG).status("9 work items", "O'Brien", None, 9).split("](")[1].rstrip(")")
    assert "[System.TeamProject] = 'O''Brien'" in parse_qs(urlsplit(address).query)["wiql"][0]


def test_every_link_stays_on_the_organisation():
    addresses = re.findall(r"\]\((https?://[^)]*)\)", linked(busy_org()))
    assert addresses and all(a.startswith(ORG + "/") for a in addresses)


def test_the_message_budget_applies_to_this_report_too(monkeypatch):
    from worklog import jira_activity

    monkeypatch.setattr(jira_activity, "MESSAGE_BUDGET", 10)  # nothing fits; the wording is still never cut
    assert plain(linked(busy_org())) == report(busy_org())


# ---- the project file, wiring and the scheduled job


def ado_data(**overrides):
    data = {
        "project_id": "ado-activity",
        "display_name": "Azure DevOps activity",
        "report": "azure_devops_activity",
        "timezone": "Asia/Colombo",
        "azure_devops": {"organization_url": ORG},
        "publish": {"target_channel_id": "activity-channel", "approvers": ["boss@example.invalid"]},
    }
    data.update(overrides)
    return data


def test_the_project_file_needs_no_people_and_no_project_for_this_report():
    config = parse_project_config(ado_data())
    assert config.report == "azure_devops_activity" and config.sources == ("azure_devops",)
    assert config.azure_devops.project == "" and config.azure_devops.projects == ()
    assert config.people == ()


def test_the_projects_to_cover_can_be_named():
    config = parse_project_config(ado_data(azure_devops={"organization_url": ORG, "projects": ["A", "B C"]}))
    assert config.azure_devops.projects == ("A", "B C")


@pytest.mark.parametrize("bad", [[], "A", [""], [1]])
def test_a_bad_list_of_projects_is_refused(bad):
    with pytest.raises(ConfigError, match="projects"):
        parse_project_config(ado_data(azure_devops={"organization_url": ORG, "projects": bad}))


def test_projects_are_only_for_the_activity_report():
    data = project_data(sources=["azure_devops"], azure_devops={"organization_url": ORG, "project": "P", "projects": ["A"]})
    with pytest.raises(ConfigError, match="activity report only"):
        parse_project_config(data)


def test_a_work_record_report_still_needs_its_project():
    data = project_data(sources=["azure_devops"], azure_devops={"organization_url": ORG})
    with pytest.raises(ConfigError, match="project"):
        parse_project_config(data)


def test_this_report_reads_azure_devops_only():
    with pytest.raises(ConfigError, match="reads Azure DevOps only"):
        parse_project_config(ado_data(sources=["jira"]))


def test_the_report_needs_its_azure_devops_section(tmp_path):
    config = parse_project_config(ado_data())
    object.__setattr__(config, "azure_devops", None)
    with pytest.raises(ConfigError, match="needs an 'azure_devops' section"):
        build_sources(config, EnvSecretProvider({}), base_dir=tmp_path)


def test_wiring_builds_the_reader_with_the_token_and_names_a_missing_one(tmp_path):
    config = parse_project_config(ado_data())
    built = build_sources(config, EnvSecretProvider({"AZURE_DEVOPS_PAT": "secret"}), base_dir=tmp_path)
    assert isinstance(built, AzureDevOpsActivityReader)
    with pytest.raises(MissingSecretError, match="AZURE_DEVOPS_PAT"):
        build_sources(config, EnvSecretProvider({}), base_dir=tmp_path)


def test_the_content_builder_returns_the_text_the_work_items_it_cites_and_whether_it_is_incomplete():
    config = parse_project_config(ado_data())
    text, refs, incomplete = activity_job.build_activity_content(config, reader(busy_org()), THU, THU, NOW)
    assert text.startswith("**Azure DevOps activity: Thu 22 Oct**")
    assert refs == ["azure_devops:101", "azure_devops:102"]
    assert incomplete is False
    _, _, incomplete = activity_job.build_activity_content(config, reader(lowered_hours_org()), THU, THU, NOW)
    assert incomplete is True


def test_a_report_with_uncounted_time_is_never_posted_without_a_person_even_when_approval_is_off(tmp_path):
    from spine.approval.proposals import PENDING, ProposalStore

    from p1.storage.db import init_db
    from worklog.testing import RecordingPublisher

    db = tmp_path / "w.db"
    init_db(db)
    config = parse_project_config(ado_data(publish={"target_channel_id": "c", "approvers": ["boss@example.invalid"], "require_approval": False}))
    publisher = RecordingPublisher()
    result = activity_job.run_activity_daily(config, reader(lowered_hours_org()), THU, publisher=publisher, db_path=db, now=NOW)
    assert ProposalStore(db).get(result.proposal_id).status == PENDING
    assert not publisher.posts
    clean = activity_job.run_activity_daily(config, reader(busy_org()), date(2026, 10, 21), publisher=publisher, db_path=db, now=NOW)  # another day: the first is still waiting
    assert clean.status == "published" and len(publisher.posts) == 1


def test_the_runner_describes_the_report_and_what_it_covers(tmp_path):
    from worklog.runner import ProjectRuntime, Worker

    config = parse_project_config(ado_data(azure_devops={"organization_url": ORG, "projects": ["A", "B"]}))
    everything = parse_project_config(ado_data())
    lines = Worker.describe_runtimes([ProjectRuntime(config, object(), None), ProjectRuntime(everything, object(), None)])
    joined = "\n".join(lines)
    assert "Azure DevOps activity report for projects A, B: daily at 17:30" in joined
    assert "Azure DevOps activity report for every project the Azure DevOps token can see" in joined


def test_the_scheduled_runner_runs_the_azure_devops_report_daily_and_weekly(tmp_path):
    from spine.approval.proposals import ProposalStore

    from p1.storage.db import init_db
    from worklog.runner import DAILY, WEEKLY, ProjectRuntime, RunLedger, Worker
    from worklog.testing import RecordingPublisher

    db = tmp_path / "w.db"
    init_db(db)
    config = parse_project_config(ado_data())
    worker = Worker([ProjectRuntime(config, reader(busy_org()), None)], publisher=RecordingPublisher(), db_path=db, ledger=RunLedger(db, now=NOW - timedelta(days=30)), now_fn=lambda: NOW)
    daily = worker.execute("ado-activity", DAILY, THU)
    weekly = worker.execute("ado-activity", WEEKLY, date(2026, 10, 23))
    store = ProposalStore(db)
    assert store.get(daily.proposal_id).type == "jira_activity_daily_publish"
    assert "**Azure DevOps activity: Mon 19 Oct to Fri 23 Oct**" in store.get(weekly.proposal_id).payload["content"]


# ---- approving re-reads Azure DevOps, like the Jira report


def test_approving_an_azure_devops_report_re_reads_it_and_reports_what_changed_and_whether_it_is_incomplete(tmp_path):
    import yaml
    from spine.approval.proposals import ProposalStore

    from p1.storage.db import init_db
    from worklog.refresh import make_activity_refresher
    from worklog.testing import RecordingPublisher

    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "ado.yaml").write_text(yaml.safe_dump(ado_data()))
    db = tmp_path / "w.db"
    init_db(db)
    config = parse_project_config(ado_data())
    result = activity_job.run_activity_daily(config, reader(busy_org()), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    proposal = ProposalStore(db).get(result.proposal_id)

    same = make_activity_refresher(projects, EnvSecretProvider({}), now_fn=lambda: NOW, reader_factory=lambda c, s: reader(busy_org()), base_dir=tmp_path)(proposal)
    assert same.changed is False and same.incomplete is False

    different = make_activity_refresher(projects, EnvSecretProvider({}), now_fn=lambda: NOW, reader_factory=lambda c, s: reader(lowered_hours_org()), base_dir=tmp_path)(proposal)
    assert different.changed is True and different.incomplete is True
    assert different.refs == ["azure_devops:1"]


# ---- the script


def _script():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("azure_devops_activity_report", Path(__file__).resolve().parents[2] / "scripts" / "azure_devops_activity_report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_script_refuses_bad_dates_and_a_backwards_period(capsys):
    main = _script().main
    assert main(["--from", "19 Oct"]) == 2 and "dates must look like" in capsys.readouterr().out
    assert main(["--from", "2026-10-22", "--to", "2026-10-19"]) == 2 and "--from is after --to" in capsys.readouterr().out


def test_the_script_does_not_read_the_real_env_file_when_imported():
    import os

    before = dict(os.environ)
    _script()
    assert dict(os.environ) == before


def test_the_script_stops_clearly_when_azure_devops_is_not_configured(capsys, monkeypatch):
    monkeypatch.delenv("AZURE_DEVOPS_ORG_URL", raising=False)
    assert _script().main(["--today"]) == 2
    assert "AZURE_DEVOPS_ORG_URL is not set" in capsys.readouterr().out


def test_the_script_names_a_missing_token_without_printing_one(capsys, monkeypatch):
    monkeypatch.setenv("AZURE_DEVOPS_ORG_URL", ORG)
    monkeypatch.delenv("AZURE_DEVOPS_PAT", raising=False)
    assert _script().main(["--today"]) == 2
    assert "AZURE_DEVOPS_PAT" in capsys.readouterr().out


def _script_with(monkeypatch, fake):
    script = _script()
    monkeypatch.setenv("AZURE_DEVOPS_ORG_URL", ORG)
    monkeypatch.setenv("AZURE_DEVOPS_PAT", "super-secret-token")
    monkeypatch.setattr(script, "HttpClient", lambda url, **kw: HttpClient(url, auth=kw["auth"], transport=httpx.MockTransport(fake), sleep=lambda s: None))
    return script


def test_the_script_prints_and_saves_the_report_without_printing_the_token(tmp_path, capsys, monkeypatch):
    out = tmp_path / "report.md"
    script = _script_with(monkeypatch, busy_org())
    assert script.main(["--from", "2026-10-19", "--to", "2026-10-22", "--project", "Proj A", "--out", str(out)]) == 0
    shown = capsys.readouterr().out
    assert "**Azure DevOps activity: Mon 19 Oct to Thu 22 Oct**" in out.read_text(encoding="utf-8")
    assert "#101" in shown and "super-secret-token" not in shown


def test_the_script_says_nothing_was_summarised_when_azure_devops_cannot_be_read(tmp_path, capsys, monkeypatch):
    script = _script_with(monkeypatch, FakeOrg({"P": {1: work_item()}}, fail={"/_apis/projects": 401}))
    assert script.main(["--today", "--out", str(tmp_path / "r.md")]) == 1
    assert "FAILED, nothing summarised" in capsys.readouterr().out and not (tmp_path / "r.md").exists()


# ---- limits and edges


def test_exactly_the_most_work_items_it_will_go_through_is_allowed_and_one_more_is_refused():
    def org(count):
        return FakeOrg({"P": {n: work_item(changed=THU_MORNING, updates=[update(2, ANN, THU_MORNING, **{"System.Tags": "x"})]) for n in range(1, count + 1)}})

    limited = AzureDevOpsSettings(organization_url=ORG, project="", timezone="Asia/Colombo", max_work_items=2)
    assert len(read(org(2), settings=limited).projects[0].issues) == 2
    with pytest.raises(SourceError, match="more than the 2 this reader will go through"):
        read(org(3), settings=limited)


def test_a_project_at_the_most_work_items_one_query_can_list_asks_for_an_area_path(monkeypatch):
    from worklog import azure_devops_activity

    monkeypatch.setattr(azure_devops_activity, "MAX_ITEMS_PER_PROJECT", 3)
    assert len(read(FakeOrg({"P": {n: work_item() for n in (1, 2)}})).projects[0].issues) == 2
    with pytest.raises(SourceError, match="area_path"):
        read(FakeOrg({"P": {n: work_item() for n in (1, 2, 3)}}))


def test_an_item_done_with_only_a_state_change_date_is_resolved_on_that_day():
    item = work_item(state="Done", created="2026-10-01T05:00:00Z")
    item["fields"]["Microsoft.VSTS.Common.StateChangeDate"] = "2026-10-21T08:00:00Z"
    summary = read(FakeOrg({"P": {1: item}}))
    assert [r.key for r in summary.projects[0].resolved] == ["1"]


def test_an_item_resolved_before_the_period_is_not_resolved_in_it():
    item = work_item(state="Done", closed="2026-09-01T05:00:00Z")
    assert read(FakeOrg({"P": {1: item}})).projects[0].resolved == []


def test_a_long_value_is_shortened_and_a_person_value_is_their_name():
    long_text = "x" * 500
    org = FakeOrg(
        {
            "P": {
                1: work_item(
                    changed=THU_MORNING,
                    updates=[update(2, ANN, THU_MORNING, **{"System.Description": {"oldValue": long_text, "newValue": "short"}, "System.AssignedTo": {"oldValue": ANN, "newValue": BOB}})],
                )
            }
        }
    )
    by_field = {c.field: c for c in read(org).projects[0].changes}
    assert len(by_field["description"].before) == 201 and by_field["description"].before.endswith("…") and by_field["description"].after == "short"
    assert (by_field["assignee"].before, by_field["assignee"].after) == ("Ann Lee", "Bob Roy")


def test_a_work_item_changed_before_the_period_is_not_read_for_its_history():
    fake = FakeOrg({"P": {1: work_item(changed="2026-08-01T05:00:00Z")}})
    read(fake)
    assert not any("/updates" in r.url.raw_path.decode() for r in fake.requests)


def test_a_state_the_reader_has_no_category_for_is_grouped_by_its_name_for_every_kind():
    fake = FakeOrg({"P": {1: work_item(kind="Epic", state="Closed"), 2: work_item(kind="Epic", state="Active"), 3: work_item(kind="Epic", state="Whatever"), 4: work_item(kind="Epic", state="Removed")}})
    assert read(fake).projects[0].counts == {"To Do": 1, "In Progress": 1, "Done": 1}


def test_a_resolved_bug_counts_as_done_and_a_new_one_as_to_do():
    fake = FakeOrg({"P": {1: work_item(kind="Bug", state="Resolved"), 2: work_item(kind="Bug", state="New"), 3: work_item(kind="Bug", state="Active")}})
    assert read(fake).projects[0].counts == {"To Do": 1, "In Progress": 1, "Done": 1}


def test_a_failure_to_read_names_azure_devops_not_jira(tmp_path):
    class Unreachable:
        def read(self, *args, **kwargs):
            raise SourceError("could not reach the server (ConnectError)")

    db = str(tmp_path / "w.db")
    init_db(db)
    result = activity_job.run_activity_daily(parse_project_config(ado_data()), Unreachable(), date(2026, 10, 15), publisher=RecordingPublisher(), db_path=db)

    assert result.status == job.FAILED
    assert result.detail == "could not read Azure DevOps, nothing was posted: could not reach the server (ConnectError)"
