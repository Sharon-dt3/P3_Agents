from __future__ import annotations

import re
from datetime import date, datetime, timezone
from itertools import pairwise
from pathlib import Path

import httpx
import pytest

from worklog import jira_activity
from worklog.activity_seen import DAYS_KEPT, SeenItems
from worklog.http import HttpClient
from worklog.jira_activity import JiraActivityReader, items_by_project, mark_removed
from worklog.jira_activity import render_activity as render_linked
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
            if with_history and "updated >=" in jql:  # the activity search asks only for issues that changed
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


def plain(text: str) -> str:
    """The report as it reads with its links taken away, so the wording is tested apart from the addresses."""
    return re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)


def render_activity(*args, **kwargs):
    return plain(render_linked(*args, **kwargs))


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
    issues = [issue(f"RSA-{n}", title="Questions", histories=[change(stamp(21, f"{n:02d}:00"), "Vijai", ("status", "To Do", "Done"))]) for n in range(1, 14)]
    text = report(FakeJira(issues))
    assert "  - RSA-13 Questions: To Do → Done (Vijai, Wed 21 Oct)" in text
    assert text.count("To Do → Done") == jira_activity.STATUS_MOVES_SHOWN
    assert "  - and 3 more status changes" in text


def test_a_long_path_shows_where_it_began_and_its_last_move():
    steps = ["To Do", "In Progress", "Review", "In Progress", "Review", "Done"]
    moves = [change(stamp(21, f"{n:02d}:00"), "Vijai", ("status", a, b)) for n, (a, b) in enumerate(pairwise(steps), 1)]
    text = report(FakeJira([issue("RSA-1", title="Questions", histories=moves)]))
    assert "  - RSA-1 Questions: To Do → … → Review → Done (Vijai, Wed 21 Oct)" in text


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


def test_a_project_with_something_in_progress_and_no_changes_is_still_shown_but_not_as_activity():
    text = report(FakeJira([issue("VIZ-1", category="indeterminate")]))
    assert "## Projects with activity (0 of 1)" in text
    assert "## Work in progress, nothing changed (1 project)" in text and "**VIZ, VIZ project**" in text


def test_the_busiest_project_comes_first():
    a = issue("AAA-1", histories=[change(stamp(22), "Ann", ("summary", "a", "b"))])
    b = issue("BBB-1", histories=[change(stamp(22), "Bob", ("summary", "a", "b")), change(stamp(21), "Bob", ("summary", "b", "c"))])
    text = report(FakeJira([a, b]))
    assert text.index("**BBB,") < text.index("**AAA,")


def test_a_jira_where_nothing_moved_says_so_and_still_lists_every_project():
    text = report(FakeJira([issue("RSA-1")]))
    assert "## Projects with activity (0 of 1)" in text
    assert "- None: no changes, comments, new or resolved issues." in text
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


# ---- effort logged, by person and by project


def _day(fake):
    return report(fake, first=THU, last=THU)


def test_someone_active_in_a_project_who_logged_nothing_is_named_with_the_hours_they_are_short():
    issues = [issue("RSA-1", histories=[change(stamp(22, "09:00"), "Vijai", ("description", "a", "b"), ("Link", "", "x"))], comments=[remark(stamp(22, "10:00"), "Vijai")])]
    text = _day(FakeJira(issues))
    assert "## Effort logged in Jira, against the day" in text
    assert "Expected: 8h a day for 1 working day (8h). Only time logged in Jira is counted here." in text
    assert "- **Vijai**: 0m logged of 8h expected (8h short). Active in RSA (3 changes and comments) but no effort logged" in text


def test_hours_logged_are_shown_per_project_against_the_day_with_the_shortfall():
    rsa = issue("RSA-1", histories=[change(stamp(22), "Vijai", ("summary", "a", "b"))])
    cnp = issue("CNP-1", title="Design")
    fake = FakeJira([rsa, cnp], worklogs=[worklog_for(cnp, 1, name="Vijai", day=22, seconds=10800), worklog_for(rsa, 2, name="Vijai", day=22, seconds=7200)])
    assert "- **Vijai**: 5h logged of 8h expected (3h short): CNP 3h, RSA 2h" in _day(fake)


def test_exactly_a_full_day_has_no_shortfall_and_more_than_a_day_is_shown_as_over():
    cnp = issue("CNP-1", title="Design")
    full = FakeJira([cnp], worklogs=[worklog_for(cnp, 1, name="Ann", day=22, seconds=28800)])
    assert "- **Ann**: 8h logged of 8h expected: CNP 8h" in _day(full)
    over = FakeJira([cnp], worklogs=[worklog_for(cnp, 1, name="Ann", day=22, seconds=36000)])
    assert "- **Ann**: 10h logged of 8h expected (2h over): CNP 10h" in _day(over)


def test_each_project_says_who_logged_effort_there_and_who_was_active_without_logging():
    cnp = issue("CNP-1", title="Design", histories=[change(stamp(22), "Ann", ("summary", "a", "b")), change(stamp(22), "Bob", ("summary", "a", "b"), ("Link", "", "x"))])
    fake = FakeJira([cnp], worklogs=[worklog_for(cnp, 1, name="Ann", day=22, seconds=14400)])
    text = _day(fake)
    assert "  - Effort logged here: Ann 4h; active here without logging any: Bob" in text


def test_a_project_where_nobody_logged_effort_says_so_and_who_was_active():
    a = issue("RSA-1", histories=[change(stamp(22), "Vijai", ("a", "", "b"), ("c", "", "d")), change(stamp(22), "Bishmika", ("a", "", "b"))])
    assert "  - Effort logged here: none; active here without logging any: Vijai, Bishmika" in _day(FakeJira([a]))
    quiet = issue("JDP-1", category="indeterminate")
    assert "  - Effort logged here: none\n" in _day(FakeJira([quiet]))


def test_a_project_with_time_logged_counts_as_active_even_with_no_other_changes():
    cnp = issue("CNP-1", title="Design")
    text = _day(FakeJira([cnp], worklogs=[worklog_for(cnp, 1, name="Ann", day=22)]))
    assert "## Projects with activity (1 of 1)" in text and "  - Effort logged here: Ann 4h" in text


def test_people_who_logged_time_but_changed_nothing_are_listed_too():
    cnp = issue("CNP-1", title="Design")
    assert "- **Quiet Person**: 4h logged of 8h expected (4h short): CNP 4h" in _day(FakeJira([cnp], worklogs=[worklog_for(cnp, 1, name="Quiet Person", day=22)]))


def test_apps_are_not_people_who_owe_effort():
    robot = change(stamp(22), "Automation for Jira", ("labels", "", "x"), kind="app")
    text = _day(FakeJira([issue("RSA-1", histories=[robot])]))
    effort = text.split("## Effort logged")[1].split("## Time logged")[0]
    assert "- Nobody was active in Jira, and nobody logged time." in effort
    assert "Automation for Jira" not in effort


def test_the_people_with_the_least_effort_logged_come_first():
    cnp = issue("CNP-1", title="Design", histories=[change(stamp(22), "Zed", ("a", "", "b")), change(stamp(22), "Amy", ("a", "", "b"))])
    fake = FakeJira([cnp], worklogs=[worklog_for(cnp, 1, name="Amy", day=22, seconds=3600)])
    text = _day(fake).split("## Effort logged")[1].split("## Time logged")[0]
    assert text.index("**Zed**") < text.index("**Amy**")


def test_the_expected_hours_are_counted_for_working_days_that_have_started():
    issues = [issue("RSA-1", histories=[change(stamp(21), "Vijai", ("a", "", "b"))])]
    four_days = report(FakeJira(issues), first=MON, last=date(2026, 10, 25))  # a week that runs to Sunday, read on Thursday
    assert "Expected: 8h a day for 4 working days (32h)." in four_days
    assert "0m logged of 32h expected (32h short)" in four_days


def test_the_weekend_and_listed_holidays_are_not_expected_days():
    saturday = date(2026, 10, 24)
    fake = FakeJira([issue("RSA-1")])
    summary = read(fake, first=date(2026, 10, 23), last=saturday)
    summary.today = saturday
    text = render_activity(summary)
    assert "Expected: 8h a day for 1 working day (8h)." in text  # Friday counts, Saturday does not
    holiday = render_activity(summary, non_working_dates=frozenset({date(2026, 10, 23)}))
    assert "for 0 working days (0m)." in holiday and "0m logged of 0m expected" not in holiday  # nobody is listed, and nothing is expected


def test_the_projects_own_working_days_and_daily_hours_are_used():
    issues = [issue("RSA-1", histories=[change(stamp(22), "Vijai", ("a", "", "b"))])]
    summary = read(FakeJira(issues), first=THU, last=THU)
    text = render_activity(summary, working_days=("Thu",), expected_minutes=420)
    assert "Expected: 7h a day for 1 working day (7h)." in text and "0m logged of 7h expected (7h short)" in text
    off = render_activity(summary, working_days=("Mon",), expected_minutes=420)
    assert "for 0 working days (0m)." in off and "0m logged of 0m expected." in off


def test_nobody_active_and_nobody_logging_is_stated_not_left_blank():
    assert "- Nobody was active in Jira, and nobody logged time." in _day(FakeJira([issue("RSA-1")]))


# ---- permalinks: every project, issue and count opens what it names in Jira


def linked(fake, **kw):
    return render_linked(read(fake, **kw))


def links_in(text):
    """(visible text, address) of every link in the report."""
    return re.findall(r"\[([^\]]+)\]\((https?://[^)]*)\)", text)


def jql_of(address):
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(address).query)["jql"][0]


def link_for(text, shown):
    found = [address for label, address in links_in(text) if label == shown]
    assert found, f"no link is shown as {shown!r} in:\n{text}"
    return found[0]


def two_people_fake():
    return FakeJira(
        [
            issue(
                "RSA-2",
                title="Second",
                histories=[
                    change(stamp(22, "09:00"), "Vijai", ("description", "a", "b"))
                ],
            ),
            issue(
                "RSA-10",
                title="Tenth",
                histories=[change(stamp(22, "10:00"), "Vijai", ("Link", "", "x"))],
            ),
            issue(
                "RSA-3",
                title="Third",
                category="done",
                resolved=stamp(22, "12:00"),
                histories=[
                    change(stamp(22, "11:00"), "Bishmika", ("status", "To Do", "Done"))
                ],
            ),
            issue("RSA-4", title="Open for Bishmika", assignee="Bishmika"),
            issue(
                "RSA-5",
                title="Done for Bishmika",
                assignee="Bishmika",
                category="done",
                resolved=stamp(2),
            ),
            issue("CNP-1", title="Quiet"),
        ]
    )


def test_a_project_and_an_issue_key_open_their_page_in_jira():
    text = linked(two_people_fake())
    assert link_for(text, "RSA") == f"{BASE}/browse/RSA"
    assert link_for(text, "RSA-3") == f"{BASE}/browse/RSA-3"
    assert link_for(text, "CNP") == f"{BASE}/browse/CNP"  # a quiet project too


def test_a_persons_issue_count_opens_exactly_the_issues_they_changed_in_natural_key_order():
    text = linked(two_people_fake())
    today_vijai = next(
        line for line in text.splitlines() if line.startswith("- **Vijai**")
    )
    address = links_in(today_vijai)[0][1]
    assert links_in(today_vijai)[0][0] == "2 issues"
    assert (
        jql_of(address) == "key in (RSA-2,RSA-10) ORDER BY key ASC"
    )  # RSA-2 before RSA-10, and not Bishmika's issue


def test_a_persons_count_inside_a_project_opens_only_the_issues_that_person_changed():
    text = linked(two_people_fake())
    bishmika = next(
        line for line in text.splitlines() if line.startswith("  - Bishmika: ")
    )
    assert jql_of(links_in(bishmika)[0][1]) == "key in (RSA-3) ORDER BY key ASC"


def test_the_status_counts_open_a_search_for_that_project_and_status_and_a_zero_has_no_link():
    text = linked(two_people_fake())
    assert jql_of(link_for(text, "5 issues")) == "project = RSA"
    assert (
        jql_of(link_for(text, "3 to do"))
        == 'project = RSA AND statusCategory = "To Do"'
    )
    assert (
        jql_of(link_for(text, "2 done")) == 'project = RSA AND statusCategory = "Done"'
    )
    assert "0 in progress" in text and "[0 in progress]" not in text


def test_created_resolved_and_touched_open_exactly_those_issues():
    text = linked(two_people_fake())
    assert jql_of(link_for(text, "1 resolved")) == "key in (RSA-3) ORDER BY key ASC"
    assert (
        jql_of(link_for(text, "3 touched"))
        == "key in (RSA-2,RSA-3,RSA-10) ORDER BY key ASC"
    )


def test_the_open_issues_assigned_to_someone_open_only_their_open_ones():
    text = linked(two_people_fake())
    assert (
        jql_of(link_for(text, "1 open issue")) == "key in (RSA-4) ORDER BY key ASC"
    )  # RSA-5 is done


def test_status_changes_and_resolved_issues_link_their_keys():
    text = linked(two_people_fake())
    moves = [
        line
        for line in text.splitlines()
        if "To Do → Done" in line or line.startswith("  - resolved")
    ]
    assert moves and all(f"[RSA-3]({BASE}/browse/RSA-3)" in line for line in moves)


def test_a_list_too_long_for_a_link_is_left_as_plain_text_and_never_cut_short():
    many = [
        issue(
            f"RSA-{n}",
            histories=[change(stamp(22, "09:00"), "Vijai", ("description", "a", "b"))],
        )
        for n in range(1, jira_activity.MAX_LINK_KEYS + 2)
    ]
    text = linked(FakeJira(many))
    line = next(line for line in text.splitlines() if line.startswith("- **Vijai**"))
    assert f"{jira_activity.MAX_LINK_KEYS + 1} issues" in line
    assert all(
        label != f"{jira_activity.MAX_LINK_KEYS + 1} issues"
        for label, _ in links_in(line)
    )
    assert link_for(text, "RSA")  # the project still links


def test_exactly_the_most_keys_a_link_allows_is_still_linked():
    many = [
        issue(
            f"RSA-{n}",
            histories=[change(stamp(22, "09:00"), "Vijai", ("description", "a", "b"))],
        )
        for n in range(1, jira_activity.MAX_LINK_KEYS + 1)
    ]
    text = linked(FakeJira(many))
    line = next(line for line in text.splitlines() if line.startswith("- **Vijai**"))
    assert f"{jira_activity.MAX_LINK_KEYS} issues" in [
        label for label, _ in links_in(line)
    ]


def test_time_logged_links_its_project_and_its_issues_and_effort_lines_link_the_project():
    target = issue("CNP-1", title="Design")
    other = issue("CNP-2", title="Build")
    fake = FakeJira(
        [target, other],
        worklogs=[
            worklog_for(target, 1, day=20, seconds=7200),
            worklog_for(other, 2, day=21, seconds=3600),
        ],
    )
    text = linked(fake)
    time_line = next(
        line for line in text.splitlines() if line.startswith("- **Worker One** in ")
    )
    assert f"[CNP]({BASE}/browse/CNP)" in time_line
    assert (
        jql_of(link_for(time_line, "2 issues"))
        == "key in (CNP-1,CNP-2) ORDER BY key ASC"
    )
    effort = next(line for line in text.splitlines() if "logged of" in line)
    assert f"[CNP]({BASE}/browse/CNP) " in effort


def test_the_most_recent_time_logged_links_to_that_worklog():
    target = issue("CNP-1", title="Design")
    fake = FakeJira([target], worklogs=[worklog_for(target, 1, day=10, seconds=3600)])
    text = linked(fake, first=MON, last=THU)
    address = link_for(text, "Sat 10 Oct 2026")
    assert address.startswith(f"{BASE}/browse/CNP-1") and "focusedWorklogId=" in address
    assert f"[CNP]({BASE}/browse/CNP)" in text


def test_every_link_in_the_report_stays_on_the_jira_site():
    target = issue("CNP-1", title="Design")
    fake = FakeJira(
        two_people_fake().issues + [target], worklogs=[worklog_for(target, 1, day=20)]
    )
    text = linked(fake)
    addresses = [address for _, address in links_in(text)]
    assert addresses and all(address.startswith(BASE + "/") for address in addresses)
    assert "(http" not in plain(
        text
    )  # taking the links away leaves no address behind in the wording


def test_a_report_with_nothing_to_link_has_no_links_in_its_wording():
    text = linked(FakeJira([issue("RSA-1")]))
    assert plain(text).count("](") == 0


def test_a_report_over_the_message_budget_gives_up_its_longest_links_first_and_keeps_the_short_ones(monkeypatch):
    fake = two_people_fake()
    full = linked(fake)
    assert "key%20in" in full  # with room, the lists of issues are linked
    monkeypatch.setattr(jira_activity, "MESSAGE_BUDGET", len(full) - 1)
    smaller = linked(fake)
    assert len(smaller) < len(full)
    assert plain(smaller) == plain(full)  # only addresses went; no wording was cut
    assert f"[RSA]({BASE}/browse/RSA)" in smaller and "statusCategory" in smaller  # the short links stay


def test_a_report_within_the_budget_keeps_every_link(monkeypatch):
    monkeypatch.setattr(jira_activity, "MESSAGE_BUDGET", 10**6)
    assert "key%20in" in linked(two_people_fake())


# ---- pinned after a mutation check found these rules unpinned


def test_a_list_with_no_issues_is_never_a_link():
    assert jira_activity._Links("h.example").issues("0 comments", []) == "0 comments"
    assert jira_activity._Links("h.example").issues("0 comments", [None]) == "0 comments"


def test_a_report_exactly_the_size_of_the_budget_keeps_its_links(monkeypatch):
    fake = two_people_fake()
    monkeypatch.setattr(jira_activity, "MESSAGE_BUDGET", len(linked(fake)))
    assert "key%20in" in linked(fake)


def test_the_middle_step_keeps_the_short_lists_when_only_the_long_ones_must_go(monkeypatch):
    long_list = [issue(f"RSA-{n}", histories=[change(stamp(22, "09:00"), "Vijai", ("description", "a", "b"))]) for n in range(1, 31)]
    short_list = [issue(f"CNP-{n}", histories=[change(stamp(22, "09:30"), "Bishmika", ("description", "a", "b"))]) for n in range(1, 4)]
    summary = read(FakeJira(long_list + short_list))
    full, middle, none = (render_linked(summary, max_link_keys=n) for n in (jira_activity.MAX_LINK_KEYS, 25, 0))
    assert len(none) < len(middle) < len(full)
    monkeypatch.setattr(jira_activity, "MESSAGE_BUDGET", len(middle))
    chosen = render_linked(summary)
    assert chosen == middle  # the 30-issue list went; the 3-issue list stayed
    assert "key%20in%20%28CNP-1" in chosen and "key%20in%20%28RSA-1" not in chosen


def test_comments_today_open_the_issues_that_were_commented_on_and_not_the_ones_changed():
    fake = FakeJira(
        [
            issue("RSA-1", histories=[change(stamp(22, "09:00"), "Vijai", ("description", "a", "b"))]),
            issue("RSA-2", comments=[remark(stamp(22, "11:00"), "Vijai")]),
        ]
    )
    text = linked(fake)
    today = next(line for line in text.splitlines() if line.startswith("- **Vijai**"))
    assert jql_of(link_for(today, "1 comment")) == "key in (RSA-2) ORDER BY key ASC"
    inside = next(line for line in text.splitlines() if line.startswith("  - Vijai: "))
    assert jql_of(link_for(inside, "1 comment")) == "key in (RSA-2) ORDER BY key ASC"
    assert jql_of(link_for(inside, "1 change")) == "key in (RSA-1) ORDER BY key ASC"


def test_the_project_a_person_was_active_in_without_logging_time_is_a_link_in_the_effort_section():
    text = linked(two_people_fake())
    effort = next(line for line in text.splitlines() if line.startswith("- **Vijai**: 0m logged"))
    assert f"Active in [RSA]({BASE}/browse/RSA)" in effort


def test_time_logged_on_a_project_the_source_did_not_name_is_not_given_a_made_up_project_link():
    from dataclasses import replace

    from worklog.models import WorkEntry

    summary = read(FakeJira([issue("CNP-1")]))
    entry = WorkEntry("1", "jira", "acc", date(2026, 10, 22), 60, "CNP-1 thing", f"{BASE}/browse/CNP-1", task_key="CNP-1", project_key=None, identity_display="Someone")
    text = render_linked(replace(summary, time_entries=[entry]))
    assert "in ?:" in text  # the time is still shown, against an unnamed project
    assert "/browse/?" not in text and "[?]" not in text  # in the time section and in the effort section


# ---- reading as a person would (2026-12-29)


def logged(when, who="Ann"):
    return change(when, who, ("timeestimate", "", "0"), ("timespent", "", "3600"), ("WorklogId", "", "10"))


def closed(when, who="Ann", before="To Do", after="Done"):
    return change(when, who, ("resolution", "", "Done"), ("status", before, after))


def test_logging_time_and_closing_an_issue_are_each_one_change():
    text = report(FakeJira([issue("RSA-1", histories=[logged(stamp(22, "09:00")), closed(stamp(22, "10:00"))])]))
    assert "- **Ann**: 2 changes on 1 issue in RSA (" in text
    assert "time logged 1" in text and "status 1" in text
    for field in ("timespent", "timeestimate", "WorklogId", "resolution"):
        assert field not in text


def test_an_estimate_changed_on_its_own_still_counts():
    text = report(FakeJira([issue("RSA-1", histories=[change(stamp(22), "Ann", ("timeestimate", "", "3600"))])]))
    assert "1 change on 1 issue in RSA (timeestimate 1)" in text


def test_work_in_progress_without_changes_is_listed_apart_from_activity():
    moved = issue("RSA-1", histories=[change(stamp(22), "Vijai", ("summary", "a", "b"))])
    text = report(FakeJira([moved, issue("VIZ-1", category="indeterminate", assignee="Bob")]))
    assert "## Projects with activity (1 of 2)" in text
    waiting = text.index("## Work in progress, nothing changed (1 project)")
    assert text.index("**RSA,") < waiting < text.index("**VIZ,")
    assert "Bob has 1 open issue assigned (0 to do, 1 in progress)" in text


def test_an_issue_that_moved_twice_is_one_line_in_order_and_is_not_listed_again_as_resolved():
    histories = [change(stamp(22, "09:00"), "Ann", ("status", "In Discovery", "To Do")), closed(stamp(22, "11:00"), "Bob")]
    text = report(FakeJira([issue("RSA-1", "Find duplicates", category="done", resolved=stamp(22, "11:00"), histories=histories)]))
    assert "  - RSA-1 Find duplicates: In Discovery → To Do → Done (Ann, Bob, Thu 22 Oct)" in text
    assert "resolved RSA-1" not in text
    assert "1 resolved" in text


def test_an_issue_resolved_without_a_status_change_in_the_period_keeps_its_line():
    text = report(FakeJira([issue("RSA-1", category="done", resolved=stamp(22))]))
    assert "  - resolved RSA-1 A thing (Thu 22 Oct)" in text


def test_issues_gone_since_the_last_report_are_named(tmp_path):
    seen = SeenItems(tmp_path / "worklog.db", "jira-activity")
    before = read(FakeJira([issue("RSA-1"), issue("RSA-2", "Removed thing"), issue("OLD-1")]))
    seen.compare(items_by_project(before), date(2026, 10, 21))
    seen.keep(date(2026, 10, 21))

    now = read(FakeJira([issue("RSA-1")]))
    mark_removed(now, *SeenItems(tmp_path / "worklog.db", "jira-activity").compare(items_by_project(now), THU))
    text = render_activity(now)

    assert "## Projects with activity (1 of 1)" in text
    assert "  - 1 no longer in Jira since the report of Wed 21 Oct (deleted or moved): RSA-2 Removed thing" in text
    assert "OLD-1" not in text  # its project is not one the account reads now, which is not the same as deleted


def test_the_first_report_and_a_second_one_the_same_day_compare_with_nothing_newer(tmp_path):
    first = SeenItems(tmp_path / "worklog.db", "jira-activity")
    assert first.compare({"RSA": {"RSA-1": "A", "RSA-2": "B"}}, THU) == (None, {})
    first.keep(THU)
    again = SeenItems(tmp_path / "worklog.db", "jira-activity")
    assert again.compare({"RSA": {"RSA-1": "A"}}, THU) == (None, {})
    again.keep(THU)  # the day is already held, so RSA-2 is still there for tomorrow to miss
    assert SeenItems(tmp_path / "worklog.db", "jira-activity").compare({"RSA": {"RSA-1": "A"}}, date(2026, 10, 23)) == (THU, {"RSA": {"RSA-2": "B"}})


def test_only_the_latest_days_are_kept(tmp_path):
    seen = SeenItems(tmp_path / "worklog.db", "jira-activity")
    for day in range(1, DAYS_KEPT + 4):
        seen.compare({"RSA": {f"RSA-{day}": "A"}}, date(2026, 10, day))
        seen.keep(date(2026, 10, day))
    assert seen.compare({"RSA": {}}, date(2026, 10, 3)) == (None, {})
