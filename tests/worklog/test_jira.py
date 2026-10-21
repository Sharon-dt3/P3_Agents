from __future__ import annotations

import json
import logging
from datetime import date

import httpx
import pytest

from worklog.hours import breakdown_for_day
from worklog.http import HttpClient
from worklog.report import render_daily
from worklog.secrets import EnvSecretProvider
from worklog.sources import SourceError, read_source
from worklog.sources.jira import (
    JiraSettings,
    JiraSource,
    adf_text,
    build_jira_source,
    parse_jira_time,
)
from worklog.testing import MON, TUE

BASE = "https://dt3.example.invalid"
SETTINGS = JiraSettings(base_url=BASE, project_keys=("PROJ",), timezone="Asia/Colombo")


def worklog(wid, issue_id="10", account="acc-ann", started="2026-10-12T09:30:00.000+0530", seconds=14400, comment=None, updated="2026-10-12T18:00:00.000+0530", **extra):
    w = {
        "id": str(wid),
        "issueId": str(issue_id),
        "author": {"accountId": account, "displayName": f"Name of {account}"},
        "started": started,
        "updated": updated,
        "timeSpentSeconds": seconds,
    }
    if comment is not None:
        w["comment"] = comment
    w.update(extra)
    return w


class FakeJira:
    """Answers the three calls the connector makes, with the shapes Jira Cloud's documentation describes."""

    def __init__(self, worklogs, issues=None, page_size=1000, fail=None):
        self.worklogs = {int(w["id"]): w for w in worklogs}
        self.issues = issues if issues is not None else {"10": ("PROJ-1", "Fix login", "PROJ"), "11": ("OTHER-5", "Elsewhere", "OTHER")}
        self.page_size = page_size
        self.fail = fail or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for fragment, status in self.fail.items():
            if fragment in path:
                return httpx.Response(status, json={"errorMessages": ["nope"]})
        if path == "/rest/api/3/worklog/updated":
            offset = int(request.url.params.get("page", 0))
            ids = sorted(self.worklogs)
            chunk = ids[offset : offset + self.page_size]
            last = offset + self.page_size >= len(ids)
            body = {"values": [{"worklogId": i, "updatedTime": 0, "properties": []} for i in chunk], "lastPage": last}
            if not last:
                body["nextPage"] = f"{BASE}/rest/api/3/worklog/updated?page={offset + self.page_size}"
            return httpx.Response(200, json=body)
        if path == "/rest/api/3/worklog/list":
            ids = json.loads(request.content)["ids"]
            assert len(ids) <= 1000
            return httpx.Response(200, json=[self.worklogs[i] for i in ids if i in self.worklogs])
        if path.startswith("/rest/api/3/issue/"):
            issue_id = path.rsplit("/", 1)[1]
            if issue_id not in self.issues:
                return httpx.Response(404, json={})
            key, summary, project = self.issues[issue_id]
            return httpx.Response(200, json={"id": issue_id, "key": key, "fields": {"summary": summary, "project": {"key": project}}})
        return httpx.Response(404)


def source(fake, settings=SETTINGS):
    client = HttpClient(BASE, auth=("me@example.invalid", "tok"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return JiraSource(client, settings)


def test_a_worklog_becomes_an_entry_with_the_person_issue_time_and_link():
    fake = FakeJira([worklog(1001, comment={"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Reproduced it"}]}]})])
    result = source(fake).read("p", MON, MON)
    assert result.problems == []
    (e,) = result.entries
    assert (e.source, e.entry_id, e.identity, e.work_date, e.minutes) == ("jira", "1001", "acc-ann", MON, 240)
    assert e.description == "PROJ-1 Fix login: Reproduced it"
    assert e.ref == f"{BASE}/browse/PROJ-1?focusedWorklogId=1001"
    assert (e.task_key, e.project_key, e.identity_display) == ("PROJ-1", "PROJ", "Name of acc-ann")
    assert e.recorded_at is not None


def test_only_worklogs_started_in_the_window_and_in_the_projects_are_kept():
    fake = FakeJira(
        [
            worklog(1, started="2026-10-12T09:00:00.000+0530"),
            worklog(2, started="2026-10-13T09:00:00.000+0530"),
            worklog(3, issue_id="11", started="2026-10-12T09:00:00.000+0530"),
        ]
    )
    assert [e.entry_id for e in source(fake).read("p", MON, MON).entries] == ["1"]
    assert [e.entry_id for e in source(fake).read("p", TUE, TUE).entries] == ["2"]


def test_the_day_is_the_day_in_the_projects_timezone_not_in_utc():
    late_evening_utc = worklog(1, started="2026-10-12T23:30:00.000+0000")  # 05:00 the next day in Colombo
    (e,) = source(FakeJira([late_evening_utc])).read("p", TUE, TUE).entries
    assert e.work_date == TUE
    assert source(FakeJira([late_evening_utc])).read("p", MON, MON).entries == []


def test_an_offset_written_with_a_colon_and_a_z_suffix_both_parse():
    assert parse_jira_time("2026-10-12T09:30:00.000+05:30").utcoffset().total_seconds() == 19800
    assert parse_jira_time("2026-10-12T09:30:00.000Z").utcoffset().total_seconds() == 0
    assert parse_jira_time("2026-10-12T09:30:00+0000").tzinfo is not None
    with pytest.raises(ValueError, match="not a Jira timestamp"):
        parse_jira_time("12 Oct")


@pytest.mark.parametrize(("seconds", "minutes"), [(60, 1), (89, 1), (90, 2), (5430, 91), (28800, 480)])
def test_seconds_become_whole_minutes_rounding_half_up(seconds, minutes):
    (e,) = source(FakeJira([worklog(1, seconds=seconds)])).read("p", MON, MON).entries
    assert e.minutes == minutes


def test_changed_worklogs_are_followed_across_pages():
    fake = FakeJira([worklog(i) for i in range(1, 8)], page_size=3)
    assert len(source(fake).read("p", MON, MON).entries) == 7
    assert sum(1 for r in fake.requests if r.url.path == "/rest/api/3/worklog/updated") == 3


def test_a_paging_loop_is_an_error_not_a_hang():
    def looping(request):
        if request.url.path.endswith("worklog/updated"):
            return httpx.Response(200, json={"values": [], "lastPage": False, "nextPage": f"{BASE}/rest/api/3/worklog/updated?page=1"})
        return httpx.Response(404)

    with pytest.raises(SourceError, match="paging did not move forward"):
        source(looping).read("p", MON, MON)


def test_details_are_fetched_in_batches_no_bigger_than_the_limit():
    fake = FakeJira([worklog(i) for i in range(1, 6)])
    settings = JiraSettings(base_url=BASE, project_keys=("PROJ",), timezone="Asia/Colombo", batch_size=2)
    assert len(source(fake, settings).read("p", MON, MON).entries) == 5
    assert sum(1 for r in fake.requests if r.url.path == "/rest/api/3/worklog/list") == 3


def test_each_issue_is_looked_up_once():
    fake = FakeJira([worklog(i) for i in range(1, 5)])
    source(fake).read("p", MON, MON)
    assert sum(1 for r in fake.requests if r.url.path == "/rest/api/3/issue/10") == 1


def test_a_worklog_on_an_issue_that_cannot_be_read_is_a_problem_not_a_silent_gap():
    fake = FakeJira([worklog(1, issue_id="99")], issues={})
    result = source(fake).read("p", MON, MON)
    assert result.entries == []
    assert "cannot be read" in result.problems[0].reason
    assert "worklog 1 on issue 99" in result.problems[0].where


def test_a_worklog_with_no_author_is_a_problem():
    result = source(FakeJira([worklog(1, author=None)])).read("p", MON, MON)
    bad = {**worklog(2), "author": {}}
    result = source(FakeJira([bad])).read("p", MON, MON)
    assert result.entries == []
    assert "no author" in result.problems[0].reason


def test_data_center_style_authors_use_the_name():
    dc = {**worklog(1), "author": {"name": "ann.perera", "displayName": "Ann"}}
    (e,) = source(FakeJira([dc])).read("p", MON, MON).entries
    assert e.identity == "ann.perera"


def test_the_since_value_goes_back_by_the_lookback_in_milliseconds_or_seconds():
    fake = FakeJira([worklog(1)])
    source(fake).read("p", MON, MON)
    ms = int(next(r for r in fake.requests if r.url.path.endswith("worklog/updated")).url.params["since"])
    assert 1_700_000_000_000 < ms < 2_000_000_000_000
    fake_s = FakeJira([worklog(1)])
    source(fake_s, JiraSettings(base_url=BASE, project_keys=("PROJ",), timezone="Asia/Colombo", since_unit="s")).read("p", MON, MON)
    seconds = int(next(r for r in fake_s.requests if r.url.path.endswith("worklog/updated")).url.params["since"])
    assert seconds * 1000 == ms


@pytest.mark.parametrize(
    ("status", "words"),
    [(401, "rejected the credentials"), (403, "refused access"), (404, "did not find"), (500, "HTTP 500")],
)
def test_a_failed_request_is_a_source_error_that_says_why(status, words):
    with pytest.raises(SourceError, match=words):
        source(FakeJira([worklog(1)], fail={"worklog/updated": status})).read("p", MON, MON)


def test_a_reply_in_the_wrong_shape_is_a_source_error():
    def odd(request):
        return httpx.Response(200, json={"unexpected": True})

    with pytest.raises(SourceError, match="not in the expected shape"):
        source(odd).read("p", MON, MON)


def test_a_failed_issue_lookup_that_is_not_a_missing_issue_fails_the_whole_read():
    fake = FakeJira([worklog(1)], fail={"/issue/": 500})
    with pytest.raises(SourceError, match="HTTP 500"):
        source(fake).read("p", MON, MON)


def test_an_empty_period_is_an_empty_list_not_an_error():
    result = source(FakeJira([])).read("p", MON, MON)
    assert result.entries == [] and result.problems == []


def test_the_credentials_are_sent_and_never_appear_in_an_error_or_a_log(caplog):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(401)

    provider = EnvSecretProvider({"JIRA_EMAIL": "me@example.invalid", "JIRA_API_TOKEN": "tok-very-secret"})
    jira = build_jira_source(SETTINGS, provider, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with caplog.at_level(logging.DEBUG), pytest.raises(SourceError) as caught:
        jira.read("p", MON, MON)
    assert seen["auth"].startswith("Basic ")
    for secret in ("tok-very-secret", "me@example.invalid"):
        assert secret not in str(caught.value) + caplog.text


def test_data_center_uses_a_bearer_token_and_the_v2_api():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["path"] = request.url.path
        return httpx.Response(200, json={"values": [], "lastPage": True})

    settings = JiraSettings(base_url=BASE, project_keys=("PROJ",), timezone="Asia/Colombo", auth_mode="bearer", api_version="2")
    build_jira_source(settings, EnvSecretProvider({"JIRA_API_TOKEN": "pat-123"}), transport=httpx.MockTransport(handler), sleep=lambda s: None).read("p", MON, MON)
    assert seen["auth"] == "Bearer pat-123"
    assert seen["path"] == "/rest/api/2/worklog/updated"


def test_an_unknown_auth_mode_is_refused():
    with pytest.raises(ValueError, match="auth_mode"):
        build_jira_source(JiraSettings(base_url=BASE, project_keys=("P",), timezone="UTC", auth_mode="magic"), EnvSecretProvider({"JIRA_API_TOKEN": "t", "JIRA_EMAIL": "e"}))


def test_a_missing_token_names_the_secret():
    from worklog.secrets import MissingSecretError

    with pytest.raises(MissingSecretError, match="JIRA_API_TOKEN"):
        build_jira_source(SETTINGS, EnvSecretProvider({}))


def test_a_comment_in_atlassian_format_becomes_plain_text():
    doc = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Fixed"}, {"type": "text", "text": " the bug"}]}, {"type": "paragraph", "content": [{"type": "text", "text": "Next line"}]}]}
    assert adf_text(doc) == "Fixed the bug Next line"
    assert adf_text("plain  text") == "plain text"
    assert adf_text(None) == ""


def test_a_long_comment_is_clipped_in_the_description():
    fake = FakeJira([worklog(1, comment="word " * 200)])
    (e,) = source(fake).read("p", MON, MON).entries
    assert e.description.endswith("…")
    assert len(e.description) < 260


def test_the_same_read_twice_gives_the_same_entries():
    fake = FakeJira([worklog(i) for i in range(1, 4)])
    assert source(fake).read("p", MON, MON).entries == source(fake).read("p", MON, MON).entries


def test_read_source_and_a_whole_report_from_jira_records(config):
    fake = FakeJira([worklog(1, account="acc-ann", seconds=14400), worklog(2, account="acc-ann", seconds=14400, comment="Second part"), worklog(3, account="acc-bob", seconds=9000)])
    result = read_source(source(fake), "p", MON, MON)
    text = render_daily(config, breakdown_for_day(config, result.entries, MON), result.problems)
    assert "- **Ann**: 8h of 8h" in text
    assert "- **Bob**: 2h 30m of 8h (5h 30m short)" in text
    assert f"([jira]({BASE}/browse/PROJ-1?focusedWorklogId=2))" in text


def test_the_dates_in_the_fixture_are_what_the_tests_assume():
    assert date(2026, 10, 12) == MON


def test_the_lookback_moves_the_since_time_back_by_exactly_that_many_days():
    def since_for(lookback):
        fake = FakeJira([worklog(1)])
        source(fake, JiraSettings(base_url=BASE, project_keys=("PROJ",), timezone="Asia/Colombo", lookback_days=lookback)).read("p", MON, MON)
        return int(next(r for r in fake.requests if r.url.path.endswith("worklog/updated")).url.params["since"])

    assert since_for(0) - since_for(7) == 7 * 24 * 3600 * 1000
    assert since_for(0) - since_for(1) == 24 * 3600 * 1000


def test_a_worklog_logged_before_its_report_day_is_still_found_with_the_default_lookback():
    # the connector asks for changes since a lookback before the window; the simulated Jira returns everything it holds
    early = worklog(1, started="2026-10-14T09:00:00.000+0530", updated="2026-10-12T08:00:00.000+0530")
    wed = date(2026, 10, 14)
    assert [e.entry_id for e in source(FakeJira([early])).read("p", wed, wed).entries] == ["1"]
