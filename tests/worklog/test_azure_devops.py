from __future__ import annotations

import json
import logging

import httpx
import pytest

from worklog.hours import breakdown_for_day
from worklog.http import HttpClient
from worklog.models import DERIVED
from worklog.report import render_daily
from worklog.secrets import EnvSecretProvider
from worklog.sources import (
    AzureDevOpsSettings,
    AzureDevOpsSource,
    SourceError,
    build_azure_devops_source,
    read_source,
)
from worklog.sources.azure_devops import parse_ado_time
from worklog.testing import MON, TUE

ORG = "https://dev.azure.com/dt3"
SETTINGS = AzureDevOpsSettings(organization_url=ORG, project="Proj", timezone="Asia/Colombo")


def update(rev, old, new, *, who="ann@example.invalid", when="2026-10-12T08:30:00.1234567Z", name="Name of ann", changed_date=True, revised=None):
    fields = {}
    if new is not None:
        fields["Microsoft.VSTS.Scheduling.CompletedWork"] = {"newValue": new} if old is None else {"oldValue": old, "newValue": new}
    if changed_date and when:
        fields["System.ChangedDate"] = {"oldValue": "2026-01-01T00:00:00Z", "newValue": when}
    u = {"id": rev, "rev": rev, "fields": fields, "revisedDate": revised or when}
    if who is not None:
        u["revisedBy"] = {"uniqueName": who, "displayName": name}
    else:
        u["revisedBy"] = {}
    return u


class FakeAzure:
    """Answers the three calls the connector makes, with the shapes Azure DevOps' documentation describes."""

    def __init__(self, items, fail=None):
        # items: {id: {"title": str, "type": str, "updates": [..]}}
        self.items = items
        self.fail = fail or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raw = request.url.raw_path.decode()
        for fragment, status in self.fail.items():
            if fragment in raw:
                return httpx.Response(status, json={"message": "nope"})
        if raw.startswith(("/dt3/Proj/_apis/wit/wiql", "/dt3/My%20Project/_apis/wit/wiql")):
            return httpx.Response(200, json={"workItems": [{"id": i, "url": "x"} for i in sorted(self.items)]})
        if "/_apis/wit/workitemsbatch" in raw:
            ids = json.loads(request.content)["ids"]
            assert len(ids) <= 200
            return httpx.Response(200, json={"count": len(ids), "value": [{"id": i, "fields": {"System.Title": self.items[i]["title"], "System.WorkItemType": self.items[i].get("type", "Task")}} for i in ids if i in self.items]})
        if "/_apis/wit/workitems/" in raw and "/updates" in raw:
            item_id = int(raw.split("/workitems/")[1].split("/")[0])
            if item_id not in self.items:
                return httpx.Response(404, json={})
            top = int(request.url.params.get("$top", 200))
            skip = int(request.url.params.get("$skip", 0))
            ups = self.items[item_id]["updates"][skip : skip + top]
            return httpx.Response(200, json={"count": len(ups), "value": ups})
        return httpx.Response(404)


def source(fake, settings=SETTINGS):
    client = HttpClient(ORG, auth=("", "pat"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return AzureDevOpsSource(client, settings)


def item(updates, title="Update the build pipeline", type_="Task"):
    return {"title": title, "type": type_, "updates": updates}


def test_a_change_in_completed_work_becomes_derived_time_for_the_editor_on_that_day():
    fake = FakeAzure({2210: item([update(1, None, None), update(2, 0, 2.5)])})
    result = source(fake).read("p", MON, MON)
    assert result.problems == []
    (e,) = result.entries
    assert (e.source, e.identity, e.work_date, e.minutes, e.kind) == ("azure_devops", "ann@example.invalid", MON, 150, DERIVED)
    assert e.entry_id == "2210:2"
    assert e.description == "Task 2210 Update the build pipeline"
    assert e.ref == f"{ORG}/Proj/_workitems/edit/2210"
    assert (e.task_key, e.project_key, e.identity_display) == ("2210", "Proj", "Name of ann")
    assert e.recorded_at is not None


def test_the_first_time_hours_are_set_counts_from_zero():
    fake = FakeAzure({1: item([update(1, None, 3)])})
    assert source(fake).read("p", MON, MON).entries[0].minutes == 180


def test_several_edits_in_a_day_are_separate_entries_that_add_up():
    fake = FakeAzure({1: item([update(1, 0, 2, when="2026-10-12T04:00:00Z"), update(2, 2, 5, when="2026-10-12T09:00:00Z")])})
    entries = source(fake).read("p", MON, MON).entries
    assert [e.minutes for e in entries] == [120, 180]
    assert len({e.entry_id for e in entries}) == 2


def test_edits_by_different_people_are_attributed_to_each_editor():
    fake = FakeAzure({1: item([update(1, 0, 2, who="ann@example.invalid"), update(2, 2, 4, who="bob@example.invalid", when="2026-10-12T05:00:00Z")])})
    assert {e.identity for e in source(fake).read("p", MON, MON).entries} == {"ann@example.invalid", "bob@example.invalid"}


def test_edits_outside_the_window_are_not_counted():
    fake = FakeAzure({1: item([update(1, 0, 2, when="2026-10-12T04:00:00Z"), update(2, 2, 4, when="2026-10-14T04:00:00Z")])})
    assert [e.minutes for e in source(fake).read("p", MON, MON).entries] == [120]


def test_the_day_is_the_day_in_the_projects_timezone_not_in_utc():
    fake = FakeAzure({1: item([update(1, 0, 2, when="2026-10-12T22:00:00Z")])})  # 03:30 the next day in Colombo
    assert source(fake).read("p", MON, MON).entries == []
    assert source(fake).read("p", TUE, TUE).entries[0].work_date == TUE


def test_updates_that_do_not_touch_completed_work_are_ignored():
    fake = FakeAzure({1: item([update(1, None, None), {"id": 2, "rev": 2, "revisedBy": {"uniqueName": "a"}, "fields": {"System.State": {"newValue": "Active"}}}])})
    assert source(fake).read("p", MON, MON).entries == []


def test_an_edit_that_does_not_change_the_value_is_ignored():
    fake = FakeAzure({1: item([update(1, 3, 3)])})
    result = source(fake).read("p", MON, MON)
    assert result.entries == [] and result.problems == []


def test_a_reduction_is_a_problem_and_not_negative_time():
    fake = FakeAzure({1: item([update(1, 0, 6, when="2026-10-12T04:00:00Z"), update(2, 6, 4, when="2026-10-12T09:00:00Z")])})
    result = source(fake).read("p", MON, MON)
    assert [e.minutes for e in result.entries] == [360]
    assert len(result.problems) == 1
    assert "reduced by 2h" in result.problems[0].reason
    assert "work item 1, edit 2" in result.problems[0].where


def test_one_huge_edit_is_a_problem_not_a_days_work():
    fake = FakeAzure({1: item([update(1, 0, 40)])})
    result = source(fake).read("p", MON, MON)
    assert result.entries == []
    assert "cannot say which days" in result.problems[0].reason


def test_the_edit_size_limit_can_be_raised():
    fake = FakeAzure({1: item([update(1, 0, 20)])})
    settings = AzureDevOpsSettings(organization_url=ORG, project="Proj", timezone="Asia/Colombo", max_hours_per_edit=24)
    assert source(fake, settings).read("p", MON, MON).entries[0].minutes == 1200


def test_the_time_comes_from_changed_date_and_a_far_future_placeholder_is_never_used():
    placeholder = update(1, 0, 2, when="2026-10-12T04:00:00Z", changed_date=False, revised="9999-01-01T00:00:00Z")
    result = source(FakeAzure({1: item([placeholder])})).read("p", MON, MON)
    assert result.entries == []
    assert "time of this edit" in result.problems[0].reason
    ok = update(1, 0, 2, when="2026-10-12T04:00:00Z")
    ok["revisedDate"] = "9999-01-01T00:00:00Z"  # the placeholder is present, but System.ChangedDate says when
    assert len(source(FakeAzure({1: item([ok])})).read("p", MON, MON).entries) == 1


def test_revised_date_is_used_when_changed_date_is_missing():
    fallback = update(1, 0, 2, when="2026-10-12T04:00:00Z", changed_date=False)
    assert len(source(FakeAzure({1: item([fallback])})).read("p", MON, MON).entries) == 1


def test_an_edit_with_no_editor_is_a_problem():
    result = source(FakeAzure({1: item([update(1, 0, 2, who=None)])})).read("p", MON, MON)
    assert result.entries == []
    assert "no editor" in result.problems[0].reason


def test_the_editors_display_name_is_used_when_there_is_no_unique_name():
    u = update(1, 0, 2)
    u["revisedBy"] = {"displayName": "Ann Perera"}
    assert source(FakeAzure({1: item([u])})).read("p", MON, MON).entries[0].identity == "Ann Perera"


def test_a_work_item_whose_history_cannot_be_read_is_a_problem_not_a_gap():
    fake = FakeAzure({1: item([update(1, 0, 2)])})
    real_handler = fake.__call__

    def missing(request):
        if "/workitems/1/updates" in request.url.raw_path.decode():
            return httpx.Response(404, json={})
        return real_handler(request)

    result = source(missing).read("p", MON, MON)
    assert result.entries == []
    assert "history cannot be read" in result.problems[0].reason


def test_long_histories_are_read_across_pages():
    ups = [update(1, 0, 1)] + [update(n, n - 1, n, when="2026-10-12T04:00:00Z") for n in range(2, 450)]
    fake = FakeAzure({1: item(ups)})
    assert len(source(fake).read("p", MON, MON).entries) == 449
    assert sum(1 for r in fake.requests if "/updates" in r.url.raw_path.decode()) == 3


def test_titles_are_fetched_in_batches_of_at_most_200():
    items = {i: item([update(1, 0, 1)], title=f"T{i}") for i in range(1, 451)}
    fake = FakeAzure(items)
    assert len(source(fake).read("p", MON, MON).entries) == 450
    assert sum(1 for r in fake.requests if "workitemsbatch" in r.url.raw_path.decode()) == 3


def test_too_many_changed_work_items_is_an_error_that_suggests_an_area_path():
    fake = FakeAzure({i: item([]) for i in range(1, 6)})
    settings = AzureDevOpsSettings(organization_url=ORG, project="Proj", timezone="Asia/Colombo", max_work_items=3)
    with pytest.raises(SourceError, match="narrow it with an area path"):
        source(fake, settings).read("p", MON, MON)


def test_the_query_looks_back_a_day_and_can_be_limited_to_an_area_path_with_quotes_escaped():
    fake = FakeAzure({1: item([])})
    settings = AzureDevOpsSettings(organization_url=ORG, project="Proj", timezone="Asia/Colombo", area_path="Proj\\Team's Area")
    source(fake, settings).read("p", MON, MON)
    wiql = json.loads(next(r for r in fake.requests if "wiql" in r.url.raw_path.decode()).content)["query"]
    assert "[System.ChangedDate] >= '2026-10-11'" in wiql
    assert "UNDER 'Proj\\Team''s Area'" in wiql
    assert "@project" in wiql


def test_a_project_name_with_a_space_is_quoted_in_the_path_and_the_link():
    fake = FakeAzure({1: item([update(1, 0, 1)])})
    settings = AzureDevOpsSettings(organization_url=ORG, project="My Project", timezone="Asia/Colombo")
    (e,) = source(fake, settings).read("p", MON, MON).entries
    assert e.ref == f"{ORG}/My%20Project/_workitems/edit/1"


@pytest.mark.parametrize(
    ("status", "words"),
    [(401, "rejected the credentials"), (403, "refused access"), (404, "did not find"), (500, "HTTP 500")],
)
def test_a_failed_request_is_a_source_error_that_says_why(status, words):
    with pytest.raises(SourceError, match=words):
        source(FakeAzure({1: item([])}, fail={"wiql": status})).read("p", MON, MON)


def test_a_reply_in_the_wrong_shape_is_a_source_error():
    with pytest.raises(SourceError, match="not in the expected shape"):
        source(lambda request: httpx.Response(200, json={"unexpected": True})).read("p", MON, MON)


def test_a_reply_that_is_not_json_is_a_source_error():
    with pytest.raises(SourceError, match="not in the expected shape"):
        source(lambda request: httpx.Response(200, text="<html>sign in</html>")).read("p", MON, MON)


def test_a_server_error_while_reading_a_history_fails_the_whole_read():
    fake = FakeAzure({1: item([update(1, 0, 1)])}, fail={"/updates": 500})
    with pytest.raises(SourceError, match="HTTP 500"):
        source(fake).read("p", MON, MON)


def test_a_period_with_no_changes_is_an_empty_list_not_an_error():
    result = source(FakeAzure({})).read("p", MON, MON)
    assert result.entries == [] and result.problems == []


def test_a_pat_is_sent_as_basic_credentials_with_an_empty_user_name_and_never_appears_in_an_error_or_log(caplog):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(401)

    azure = build_azure_devops_source(SETTINGS, EnvSecretProvider({"AZURE_DEVOPS_PAT": "pat-very-secret"}), transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with caplog.at_level(logging.DEBUG), pytest.raises(SourceError) as caught:
        azure.read("p", MON, MON)
    import base64

    assert seen["auth"] == "Basic " + base64.b64encode(b":pat-very-secret").decode()
    assert "pat-very-secret" not in str(caught.value) + caplog.text


def test_an_entra_token_is_sent_as_a_bearer_token():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"workItems": []})

    settings = AzureDevOpsSettings(organization_url=ORG, project="Proj", timezone="UTC", auth_mode="bearer")
    build_azure_devops_source(settings, EnvSecretProvider({"AZURE_DEVOPS_PAT": "tok"}), transport=httpx.MockTransport(handler), sleep=lambda s: None).read("p", MON, MON)
    assert seen["auth"] == "Bearer tok"


def test_an_unknown_auth_mode_is_refused_and_a_missing_token_is_named():
    from worklog.secrets import MissingSecretError

    with pytest.raises(ValueError, match="auth_mode"):
        build_azure_devops_source(AzureDevOpsSettings(organization_url=ORG, project="P", timezone="UTC", auth_mode="magic"), EnvSecretProvider({"AZURE_DEVOPS_PAT": "t"}))
    with pytest.raises(MissingSecretError, match="AZURE_DEVOPS_PAT"):
        build_azure_devops_source(SETTINGS, EnvSecretProvider({}))


def test_seven_digit_fractions_and_plain_offsets_parse():
    assert parse_ado_time("2026-10-12T08:30:00.1234567Z").utcoffset().total_seconds() == 0
    assert parse_ado_time("2026-10-12T08:30:00Z").microsecond == 0
    assert parse_ado_time("2026-10-12T14:00:00.5+05:30").utcoffset().total_seconds() == 19800
    assert parse_ado_time("2026-10-12T08:30:00").tzinfo is not None


def test_the_same_read_twice_gives_the_same_entries():
    fake = FakeAzure({1: item([update(1, 0, 2), update(2, 2, 3, when="2026-10-12T07:00:00Z")])})
    assert source(fake).read("p", MON, MON).entries == source(fake).read("p", MON, MON).entries


def test_a_whole_report_marks_the_time_as_derived_and_says_how_to_read_it():
    from worklog.config import parse_project_config
    from worklog.testing import project_data

    data = project_data(sources=["azure_devops"])
    data["people"][0]["identities"] = {"azure_devops": ["ann@example.invalid"]}
    config = parse_project_config(data)
    fake = FakeAzure({1: item([update(1, 0, 8)])})
    result = read_source(source(fake), "p", MON, MON)
    text = render_daily(config, breakdown_for_day(config, result.entries, MON), result.problems)
    assert "- **Ann**: 8h of 8h (8h derived)" in text
    assert "· derived" in text
    assert "Derived: this time is worked out from changes" in text
    assert "Incomplete" not in text


def test_a_correction_makes_the_report_incomplete():
    from worklog.config import parse_project_config
    from worklog.testing import project_data

    data = project_data(sources=["azure_devops"])
    data["people"][0]["identities"] = {"azure_devops": ["ann@example.invalid"]}
    config = parse_project_config(data)
    fake = FakeAzure({1: item([update(1, 0, 6, when="2026-10-12T04:00:00Z"), update(2, 6, 4, when="2026-10-12T09:00:00Z")])})
    result = read_source(source(fake), "p", MON, MON)
    text = render_daily(config, breakdown_for_day(config, result.entries, MON), result.problems)
    assert "**Incomplete:** 1 record(s) could not be read" in text
    assert "reduced by 2h" in text


def test_a_project_name_with_characters_that_would_break_an_address_is_escaped():
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"workItems": []})

    settings = AzureDevOpsSettings(organization_url=ORG, project="R&D #1/Ops?", timezone="UTC")
    source(handler, settings).read("p", MON, MON)
    assert seen[0].startswith("/dt3/R%26D%20%231%2FOps%3F/_apis/wit/wiql")
