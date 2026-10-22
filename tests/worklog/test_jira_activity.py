from __future__ import annotations

import re
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from worklog import jira_activity
from worklog.http import HttpClient
from worklog.jira_activity import JiraActivityReader, render_activity
from worklog.sources import SourceError
from worklog.sources.jira import JiraSettings

BASE = "https://dt3.example.invalid"
SETTINGS = JiraSettings(base_url=BASE, project_keys=(), timezone="Asia/Colombo")
NOW = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)  # 13:30 Thursday in Colombo
MON, THU = date(2026, 10, 19), date(2026, 10, 22)


def stamp(day, hhmm="10:00", offset="+0530"):
    return f"2026-10-{day:02d}T{hhmm}:00.000{offset}"


def issue(key, title="A thing", project=None, category="new", status=None, assignee=None, created=None, resolved=None, histories=(), comments=()):
    return {
        "key": key,
        "title": title,
        "project": project or key.split("-")[0],
        "category": category,
        "status": status or {"new": "To Do", "indeterminate": "In Progress", "done": "Done"}.get(category, "Weird"),
        "assignee": assignee,
        "created": created or stamp(1),
        "resolved": resolved,
        "histories": list(histories),
        "comments": list(comments),
    }


def change(when, who, *items, kind="atlassian"):
    return {"created": when, "author": {"displayName": who, "accountType": kind}, "items": [{"field": f, "fromString": a, "toString": b} for f, a, b in items]}


def remark(when, who):
    return {"created": when, "author": {"displayName": who, "accountType": "atlassian"}}


class FakeJira:
    def __init__(self, issues, projects=None, worklogs=(), page=100, fail=None):
        self.issues = list(issues)
        keys = sorted({i["project"] for i in self.issues})
        self.projects = projects or {k: f"{k} project" for k in keys}
        self.worklogs = list(worklogs)
        self.page = page
        self.fail = fail or {}
        self.requests: list[httpx.Request] = []

    def _raw(self, i, with_history):
        fields = {
            "summary": i["title"],
            "status": {"name": i["status"], "statusCategory": {"key": i["category"]}},
            "assignee": {"displayName": i["assignee"]} if i["assignee"] else None,
            "created": i["created"],
            "updated": i["created"],
            "resolutiondate": i["resolved"],
            "project": {"key": i["project"]},
            "comment": {"comments": i["comments"]},
        }
        raw = {"id": str(abs(hash(i["key"])) % 10**6), "key": i["key"], "fields": fields}
        if with_history:
            raw["changelog"] = {"histories": i["histories"]}
        return raw

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, params = request.url.path, request.url.params
        for fragment, status in self.fail.items():
            if fragment in path:
                return httpx.Response(status, json={"errorMessages": ["nope"]})
        if path == "/rest/api/3/project/search":
            names = sorted(self.projects.items())
            start = int(params.get("startAt", 0))
            chunk = names[start : start + self.page]
            return httpx.Response(200, json={"values": [{"key": k, "name": n} for k, n in chunk], "isLast": start + self.page >= len(names)})
        if path == "/rest/api/3/search/jql":
            jql = params["jql"]
            wanted = set(re.search(r"project in \(([^)]*)\)", jql).group(1).replace(" ", "").split(","))
            with_history = params.get("expand") == "changelog"
            rows = [i for i in self.issues if i["project"] in wanted]
            if with_history:
                rows = [i for i in rows if i["histories"] or i["comments"]]
            start = int(params.get("nextPageToken", 0))
            chunk = rows[start : start + self.page]
            body = {"issues": [self._raw(i, with_history) for i in chunk], "isLast": start + self.page >= len(rows)}
            if not body["isLast"]:
                body["nextPageToken"] = str(start + self.page)
            return httpx.Response(200, json=body)
        if path == "/rest/api/3/worklog/updated":
            return httpx.Response(200, json={"values": [{"worklogId": int(w["id"]), "updatedTime": 0} for w in self.worklogs], "lastPage": True})
        if path == "/rest/api/3/worklog/list":
            return httpx.Response(200, json=self.worklogs)
        if path.startswith("/rest/api/3/issue/"):
            wanted_id = path.rsplit("/", 1)[1]
            for i in self.issues:
                if self._raw(i, False)["id"] == wanted_id:
                    return httpx.Response(200, json={"key": i["key"], "fields": {"summary": i["title"], "project": {"key": i["project"]}}})
            return httpx.Response(404, json={})
        return httpx.Response(404, json={})


def read(fake, first=MON, last=THU, only=()):
    client = HttpClient(BASE, auth=("e", "t"), transport=httpx.MockTransport(fake), sleep=lambda seconds: None)
    return JiraActivityReader(client, SETTINGS).read(first, last, now=NOW, only=only)


def report(fake, **kw):
    return render_activity(read(fake, **kw))


def worklog_for(fake_issue, wid=1, account="acc-1", name="Worker One", day=20, seconds=14400):
    raw_id = str(abs(hash(fake_issue["key"])) % 10**6)
    return {"id": str(wid), "issueId": raw_id, "author": {"accountId": account, "displayName": name}, "started": stamp(day), "updated": stamp(day, "18:00"), "timeSpentSeconds": seconds}


# ---- today


def test_today_names_each_person_with_their_changes_issues_project_and_fields():
    issues = [
        issue("RSA-1", histories=[change(stamp(22, "09:00"), "Vijai", ("description", "a", "b"), ("Link", "", "x"))], comments=[remark(stamp(22, "11:00"), "Vijai")]),
        issue("RSA-2", histories=[change(stamp(22, "10:00"), "Vijai", ("description", "a", "b"))]),
        issue("BA-1", histories=[change(stamp(22, "10:30"), "Esandu", ("status", "To Do", "Done"))]),
    ]
    text = report(FakeJira(issues))
    assert "## Today (Thu 22 Oct)" in text
    assert "- **Vijai**: 3 changes on 2 issues in RSA (description 2, Link 1); 1 comment" in text
    assert "- **Esandu**: 1 change on 1 issue in BA (status 1)" in text
    assert text.index("**Vijai**: 3 changes") < text.index("**Esandu**: 1 change")  # the busiest person first


def test_when_nothing_happened_today_it_says_so_instead_of_leaving_it_out():
    text = report(FakeJira([issue("RSA-1", histories=[change(stamp(20), "Vijai", ("summary", "a", "b"))])]))
    assert "- No changes or comments in Jira today." in text


def test_a_day_is_the_projects_calendar_day_not_utc():
    # 20:00 UTC on the 21st is 01:30 on the 22nd in Colombo, so it counts as today, and 19:00 UTC on the 21st (00:30 on the 22nd) too
    late_utc = change("2026-10-21T20:00:00.000+0000", "Vijai", ("summary", "a", "b"))
    early_colombo = change("2026-10-22T00:10:00.000+0530", "Esandu", ("summary", "a", "b"))  # 18:40 UTC on the 21st
    just_before = change("2026-10-21T23:50:00.000+0530", "Ann", ("summary", "a", "b"))  # still the 21st in Colombo
    text = report(FakeJira([issue("RSA-1", histories=[late_utc, early_colombo, just_before])]))
    today = text.split("## Today")[1].split("## Projects")[0]
    assert "Vijai" in today and "Esandu" in today and "Ann" not in today


def test_a_period_that_does_not_include_today_has_no_today_section():
    text = report(FakeJira([issue("RSA-1", histories=[change(stamp(20), "Vijai", ("summary", "a", "b"))])]), first=MON, last=date(2026, 10, 21))
    assert "## Today" not in text and "today included" not in text
    assert "**Jira activity: Mon 19 Oct to Wed 21 Oct**" in text


def test_a_single_day_period_is_headed_with_one_day():
    assert "**Jira activity: Thu 22 Oct**" in report(FakeJira([issue("RSA-1")]), first=THU, last=THU)


def test_the_header_says_what_was_read_and_how_much_it_can_see():
    text = report(FakeJira([issue("RSA-1"), issue("BA-1")]))
    assert "Read from dt3.example.invalid at 13:30 (Asia/Colombo), today included." in text
    assert "2 projects" in text and "does not measure how finished anything is" in text


# ---- progress by project


def test_each_active_project_shows_its_status_mix_and_what_happened_in_the_period():
    issues = [
        issue("RSA-1", category="new", created=stamp(20)),
        issue("RSA-2", category="indeterminate", created=stamp(21)),
        issue("RSA-3", category="done", created=stamp(21), resolved=stamp(22)),
        issue("RSA-4", category="weird-unknown", created=stamp(1)),
    ]
    text = report(FakeJira(issues))
    assert "- **RSA, RSA project**: 4 issues (2 to do, 1 in progress, 1 done)" in text  # an unknown category counts as to do
    assert "  - In the period: 3 created, 1 resolved" in text
    assert "  - resolved RSA-3 A thing (Thu 22 Oct)" in text


def test_status_changes_are_listed_with_before_after_who_and_day_and_capped():
    moves = [change(stamp(21, f"{h:02d}:00"), "Vijai", ("status", "To Do", "Done")) for h in range(1, 14)]
    text = report(FakeJira([issue("RSA-1", title="Questions", histories=moves)]))
    assert "  - RSA-1 Questions: To Do → Done (Vijai, Wed 21 Oct)" in text
    assert text.count("To Do → Done") == jira_activity.STATUS_MOVES_SHOWN
    assert "  - and 3 more status changes" in text


def test_who_has_what_assigned_counts_open_issues_by_status_and_ignores_done():
    issues = [
        issue("RSA-1", category="new", assignee="Bishmika"),
        issue("RSA-2", category="new", assignee="Bishmika"),
        issue("RSA-3", category="indeterminate", assignee="Bishmika"),
        issue("RSA-4", category="done", assignee="Bishmika"),
        issue("RSA-5", category="new", assignee=None),
    ]
    text = report(FakeJira(issues))
    assert "  - Bishmika has 3 open issues assigned (2 to do, 1 in progress)" in text


def test_a_person_with_one_open_issue_reads_in_the_singular():
    text = report(FakeJira([issue("RSA-1", category="indeterminate", assignee="Bishmika")]))
    assert "Bishmika has 1 open issue assigned (0 to do, 1 in progress)" in text


def test_apps_and_automations_are_named_as_apps_not_hidden_and_not_people():
    robot = change(stamp(22), "Automation for Jira", ("labels", "", "x"), kind="app")
    text = report(FakeJira([issue("RSA-1", histories=[robot])]))
    assert "Automation for Jira (app)" in text


def test_comments_are_counted_per_person_in_the_project():
    text = report(FakeJira([issue("RSA-1", comments=[remark(stamp(21), "Ann"), remark(stamp(22), "Ann"), remark(stamp(1), "Ann")])]))
    assert "  - Ann: 2 comments" in text  # the one from the 1st is outside the period


def test_changes_outside_the_period_are_not_counted():
    old = change(stamp(10), "Vijai", ("summary", "a", "b"))
    text = report(FakeJira([issue("RSA-1", histories=[old])]))
    assert "Vijai" not in text


def test_quiet_projects_are_listed_with_their_size_so_nothing_is_silently_missing():
    issues = [issue("RSA-1", histories=[change(stamp(22), "Vijai", ("summary", "a", "b"))]), issue("CNP-1"), issue("CNP-2")]
    text = report(FakeJira(issues))
    assert "## Projects with activity (1 of 2)" in text
    assert "- No activity in the period: CNP (2)" in text


def test_a_project_with_something_in_progress_counts_as_active_even_without_changes():
    text = report(FakeJira([issue("VIZ-1", category="indeterminate")]))
    assert "## Projects with activity (1 of 1)" in text


def test_the_busiest_project_comes_first():
    a = issue("AAA-1", histories=[change(stamp(22), "Ann", ("summary", "a", "b"))])
    b = issue("BBB-1", histories=[change(stamp(22), "Bob", ("summary", "a", "b")), change(stamp(21), "Bob", ("summary", "b", "c"))])
    text = report(FakeJira([a, b]))
    assert text.index("**BBB,") < text.index("**AAA,")


def test_a_jira_where_nothing_moved_says_so_and_still_lists_every_project():
    text = report(FakeJira([issue("RSA-1")]))
    assert "## Projects with activity (0 of 1)" in text
    assert "- None: no changes, comments, new or resolved issues, and nothing in progress." in text
    assert "- No activity in the period: RSA (1)" in text


# ---- reading


def test_every_page_is_read(monkeypatch):
    monkeypatch.setattr(jira_activity, "PAGE", 2)
    issues = [issue(f"RSA-{n}", created=stamp(20)) for n in range(1, 8)]
    text = report(FakeJira(issues, page=2))
    assert "7 issues" in text and "7 created" in text


def test_projects_over_several_pages_are_all_found(monkeypatch):
    monkeypatch.setattr(jira_activity, "PAGE", 2)
    issues = [issue(f"{k}-1") for k in ("AAA", "BBB", "CCC", "DDD", "EEE")]
    assert "5 projects" in report(FakeJira(issues, page=2))


def test_only_limits_the_projects_and_an_unknown_one_is_refused():
    both = [issue("RSA-1"), issue("BA-1")]
    text = report(FakeJira(both), only=("RSA",))
    assert "1 project" in text and "RSA (1)" in text and "BA (1)" not in text
    with pytest.raises(SourceError, match="browse no projects among NOPE"):
        read(FakeJira(both), only=("NOPE",))


def test_a_refused_login_is_a_clear_failure_and_not_an_empty_report():
    with pytest.raises(SourceError, match=r"refused access \(HTTP 401\)"):
        read(FakeJira([issue("RSA-1")], fail={"/search/jql": 401}))


def test_an_unexpected_reply_is_a_failure_not_a_guess():
    def broken(request):
        return httpx.Response(200, json={"unexpected": True})

    client = HttpClient(BASE, auth=("e", "t"), transport=httpx.MockTransport(broken), sleep=lambda seconds: None)
    with pytest.raises(SourceError, match="not in the expected shape"):
        JiraActivityReader(client, SETTINGS).read(MON, THU, now=NOW)


def test_the_reader_only_reads_nothing_is_ever_written_to_jira():
    fake = FakeJira([issue("RSA-1", histories=[change(stamp(22), "Vijai", ("summary", "a", "b"))])])
    read(fake)
    for request in fake.requests:
        assert request.method == "GET" or (request.method == "POST" and request.url.path == "/rest/api/3/worklog/list")


# ---- time logged


def test_time_logged_in_the_period_is_listed_per_person_and_project_with_each_day():
    target = issue("CNP-1", histories=[], title="Design")
    fake = FakeJira([target], worklogs=[worklog_for(target, 1, day=20, seconds=7200), worklog_for(target, 2, day=21, seconds=3600)])
    text = report(fake)
    assert "## Time logged in Jira" in text
    assert "- **Worker One** in CNP: 3h on 1 issue (Tue 20 Oct 2h · Wed 21 Oct 1h)" in text
    assert "Nobody logged time" not in text


def test_when_nobody_logged_time_it_says_when_anyone_last_did():
    target = issue("CNP-1", title="Design")
    fake = FakeJira([target], worklogs=[worklog_for(target, 1, day=10, seconds=3600)])
    text = report(fake, first=MON, last=THU)
    assert "- Nobody logged time in this period." in text
    assert "The most recent time logged on any visible project was on Sat 10 Oct 2026 (CNP)." in text


def test_when_no_time_has_ever_been_logged_it_just_says_nobody_did():
    text = report(FakeJira([issue("RSA-1")]))
    assert "- Nobody logged time in this period." in text and "most recent" not in text


# ---- the script


def _script():
    import importlib.util

    spec = importlib.util.spec_from_file_location("jira_activity_report", Path(__file__).resolve().parents[2] / "scripts" / "jira_activity_report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def test_the_script_refuses_bad_dates_and_a_backwards_period(capsys):
    assert _script()(["--from", "19 Oct"]) == 2 and "dates must look like" in capsys.readouterr().out
    assert _script()(["--from", "2026-10-22", "--to", "2026-10-19"]) == 2 and "--from is after --to" in capsys.readouterr().out


def test_the_script_does_not_read_the_real_env_file_when_imported():
    before = dict(__import__("os").environ)
    _script()
    assert dict(__import__("os").environ) == before


def test_the_script_stops_clearly_when_jira_is_not_configured(capsys, monkeypatch):
    monkeypatch.delenv("JIRA_BASE_URL", raising=False)
    assert _script()(["--today"]) == 2
    assert "JIRA_BASE_URL is not set" in capsys.readouterr().out


def test_the_script_names_a_missing_credential_without_printing_one(capsys, monkeypatch):
    monkeypatch.setenv("JIRA_BASE_URL", BASE)
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    assert _script()(["--today"]) == 2
    assert "JIRA_EMAIL" in capsys.readouterr().out


# ---- edges the first tests left open


def test_the_first_day_of_the_period_is_the_projects_day_so_a_change_at_01_30_colombo_counts():
    # 20:00 UTC on the 18th is 01:30 on the 19th in Colombo: inside a period that starts on the 19th, though its UTC date is the 18th
    early = change("2026-10-18T20:00:00.000+0000", "Vijai", ("summary", "a", "b"))
    assert "Vijai" in report(FakeJira([issue("RSA-1", histories=[early])]), first=MON, last=THU)


def test_unassigned_issues_are_not_a_person_with_open_work():
    issues = [issue("RSA-1", category="new", assignee="Bishmika"), issue("RSA-2", category="new", assignee=None), issue("RSA-3", category="indeterminate", assignee=None)]
    text = report(FakeJira(issues))  # the in-progress issue makes the project active, so its workload is shown
    assert "None has" not in text and "Bishmika has 1 open issue" in text


def test_today_lists_only_todays_changes_and_comments_even_if_the_period_runs_past_today():
    future = change(stamp(23), "Later", ("summary", "a", "b"))
    yesterday_comment = remark(stamp(21), "Yesterday")
    text = report(FakeJira([issue("RSA-1", histories=[future], comments=[yesterday_comment])]), first=MON, last=date(2026, 10, 24))
    today = text.split("## Today")[1].split("## Projects")[0]
    assert "Later" not in today and "Yesterday" not in today
    assert "No changes or comments in Jira today." in today


def test_the_search_starts_a_day_early_so_a_change_late_on_the_previous_day_in_another_zone_is_not_missed():
    fake = FakeJira([issue("RSA-1", histories=[change(stamp(22), "Vijai", ("summary", "a", "b"))])])
    read(fake)
    searches = [r.url.params["jql"] for r in fake.requests if r.url.path == "/rest/api/3/search/jql" and r.url.params.get("expand") == "changelog"]
    assert searches and all('updated >= "2026-10-18"' in jql for jql in searches)


def test_an_issue_created_before_the_period_and_resolved_inside_it_counts_as_resolved_not_created():
    old_done = issue("RSA-1", category="done", created=stamp(1), resolved=stamp(21))
    text = report(FakeJira([old_done]))
    assert "In the period: 1 resolved" in text and "created" not in text.split("In the period:")[1].split("\n")[0]


def test_the_most_recent_time_logged_is_the_newest_not_the_oldest():
    target = issue("CNP-1", title="Design")
    fake = FakeJira([target], worklogs=[worklog_for(target, 1, day=3), worklog_for(target, 2, day=12), worklog_for(target, 3, day=8)])
    assert "was on Mon 12 Oct 2026 (CNP)" in report(fake)


def test_half_hours_are_shown_as_hours_and_minutes():
    target = issue("CNP-1", title="Design")
    fake = FakeJira([target], worklogs=[worklog_for(target, 1, day=20, seconds=5400)])
    assert "- **Worker One** in CNP: 1h 30m on 1 issue (Tue 20 Oct 1h 30m)" in report(fake)
