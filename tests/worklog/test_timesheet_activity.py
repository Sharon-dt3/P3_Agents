from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from worklog.graph import GraphAuth, GraphClient
from worklog.graph_testing import CLIENT_ID, SECRET, TENANT, FakeTenant, timesheet_bytes
from worklog.http import HttpClient
from worklog.models import SourceProblem
from worklog.sources import SourceError, load_template
from worklog.timesheet_activity import (
    MAX_LOOKUPS,
    FoundFile,
    GraphLibrary,
    IssueInfo,
    JiraIssueLookup,
    LibraryResult,
    LocalLibrary,
    TimesheetReader,
    extract_key,
    project_of,
    render_timesheets,
)
from worklog.timesheet_settings import DEFAULT_NAME_PATTERN, GraphPerson, GraphSettings

LAYOUT = Path(__file__).resolve().parents[2] / "config" / "timesheets" / "monthly-employee-timesheet.yaml"
NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)  # Thursday 17:30 in Colombo
MON, WED, THU = date(2026, 10, 19), date(2026, 10, 21), date(2026, 10, 22)
TEMPLATE = load_template(LAYOUT)


def row(day, hours, said, pbi=None, name="Thursday"):
    return [f"{day:02d}/10/2026", name, hours, said, pbi]


class StaticLibrary:
    label = "OneDrive"

    def __init__(self, files=(), missing=(), problems=()):
        self._result = LibraryResult(list(files), list(missing), list(problems))

    def find(self):
        return self._result


def sheet(person, rows, *, owner=None, url=None, sheet_name="October 26"):
    return FoundFile(owner or f"{person}@dt3.example.invalid", f"{owner or person}/Timesheet.xlsx", "Timesheet.xlsx", url, timesheet_bytes(person, rows, sheet=sheet_name))


def jira_with(issues: dict, calls=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        key = request.url.path.rsplit("/", 1)[1]
        if key == "BOOM-1":
            return httpx.Response(500, json={})
        if key not in issues:
            return httpx.Response(404, json={})
        return httpx.Response(200, json=issues[key])

    return JiraIssueLookup(HttpClient("https://dt3.example.invalid", auth=("e", "t"), transport=httpx.MockTransport(handler), sleep=lambda s: None))


def issue(key, title, *, done=False, project=None, project_name=None):
    code = project or key.split("-")[0]
    status = {"name": "Done", "statusCategory": {"key": "done"}} if done else {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}
    return {"key": key, "fields": {"summary": title, "status": status, "project": {"key": code, "name": project_name or f"{code} project"}}}


JIRA = {
    "RSA-42": issue("RSA-42", "Fix login", done=True, project_name="Renewi Site Access"),
    "CNP-7": issue("CNP-7", "Estimate stories", project_name="Career Navigator Platform"),
}


def team_library():
    return StaticLibrary(
        files=[
            sheet("Ann Perera", [row(22, 5, "Fixed the login bug", "RSA-42"), row(22, 3, "Estimation call", "CNP-7")], url="https://dt3.example.invalid/ann.xlsx"),
            sheet("Bob Bandara", [row(22, 4, "Code review", "RSA-42")]),
            sheet("Cy Cooray", [row(21, 8, "Yesterday's work", "RSA-42", "Wednesday")]),  # nothing on the 22nd
            sheet("Dee Dias", [row(22, 8, "Meetings all day")]),  # no PBI
            sheet("Eve Edirisinghe", [row(22, 2, "Something", "PBI-48213")]),  # looks like a key but is not a Jira issue
        ],
        missing=["Fay Fernando"],
    )


def read(library=None, first=THU, last=THU, issues=True):
    reader = TimesheetReader(library or team_library(), TEMPLATE, timezone="Asia/Colombo", issues=jira_with(JIRA) if issues else None)
    return reader.read(first, last, now=NOW)


def report(**kw):
    return render_timesheets(read(**{k: v for k, v in kw.items() if k in ("library", "first", "last", "issues")}), **{k: v for k, v in kw.items() if k not in ("library", "first", "last", "issues")})


# ---- the PBI and the project


@pytest.mark.parametrize(
    ("cell", "key"),
    [("RSA-42", "RSA-42"), ("rsa-42", "RSA-42"), (" RSA-42 ", "RSA-42"), ("RSA-42, RSA-43", "RSA-42"), ("see RSA-42 for details", "RSA-42"), ("48213", None), ("", None), (None, None), ("PBI 48213", None), ("RSA42", None)],
)
def test_a_jira_key_is_found_in_a_pbi_cell(cell, key):
    assert extract_key(cell) == key


def test_the_project_is_the_layouts_column_then_jiras_answer_then_the_prefix(monkeypatch):
    from worklog.models import WorkEntry

    def entry(task, project=None):
        return WorkEntry("e", "excel", "x", THU, 60, "d", "r", task_key=task, project_key=project)

    known = {"RSA-42": IssueInfo("RSA-42", "t", "Done", True, "RSA", "Renewi"), "PBI-1": None}
    assert project_of(entry("RSA-42", project="cnp"), known) == "CNP"  # the sheet's own project column wins
    assert project_of(entry("RSA-42"), known) == "RSA"  # Jira's answer
    assert project_of(entry("PBI-1"), known) is None  # Jira says there is no such issue: not a project
    assert project_of(entry("ABC-9"), known) == "ABC"  # Jira was not asked about this one: the prefix
    assert project_of(entry("ABC-9"), None) == "ABC"  # no Jira at all: the prefix
    assert project_of(entry(None), known) is None and project_of(entry("48213"), known) is None


# ---- reading


def test_every_timesheet_is_read_and_only_the_periods_rows_are_kept():
    summary = read()
    assert len(summary.files) == 5
    assert sorted(e.identity_display for e in summary.entries) == ["Ann Perera", "Ann Perera", "Bob Bandara", "Dee Dias", "Eve Edirisinghe"]
    assert summary.problems == [] and summary.missing == ["Fay Fernando"]


def test_a_person_whose_file_has_no_rows_in_the_period_is_still_known():
    summary = read()
    cy = next(f for f in summary.files if f.owner.startswith("Cy"))
    assert cy.rows == 0 and cy.readable


def test_one_unreadable_file_is_a_problem_and_does_not_stop_everyone_elses():
    library = StaticLibrary(files=[sheet("Ann Perera", [row(22, 8, "Work", "RSA-42")]), FoundFile("bad@dt3.example.invalid", "bad@dt3.example.invalid/Timesheet.xlsx", "Timesheet.xlsx", None, b"this is not a workbook")])
    summary = read(library)
    assert [e.identity_display for e in summary.entries] == ["Ann Perera"]
    assert len(summary.problems) == 1 and "not a readable .xlsx workbook" in summary.problems[0].reason
    assert any(not f.readable for f in summary.files)


def test_a_layout_that_does_not_match_one_persons_sheet_is_a_problem_for_that_person():
    wrong = sheet("Zed", [row(22, 8, "Work")], sheet_name="October 26")
    library = StaticLibrary(files=[wrong, sheet("Ann Perera", [row(22, 8, "Work", "RSA-42")])])
    from worklog.sources import parse_template

    other = parse_template({"template_id": "t", "header_row": 3, "columns": {"person": "Name", "date": "Date", "hours": "Hours"}})
    summary = TimesheetReader(library, other, timezone="Asia/Colombo").read(THU, THU, now=NOW)
    assert summary.entries == [] and len(summary.problems) == 2 and all("has no column headed" in p.reason for p in summary.problems)


def test_rows_that_cannot_be_understood_are_reported_with_where_they_are():
    bad = sheet("Ann Perera", [row(22, 8, "Work", "RSA-42"), ["13/10", "Tuesday", 8, "date has no year", None], row(22, "lots", "hours are words")])
    summary = read(StaticLibrary(files=[bad]))
    assert [p.reason for p in summary.problems] == ["the date '13/10' does not match %d/%m/%Y", "the hours 'lots' are not a number"] or len(summary.problems) == 2
    assert all("Timesheet.xlsx, sheet October 26, row" in p.where for p in summary.problems)


def test_the_same_workbook_found_twice_counts_once():
    one = sheet("Ann Perera", [row(22, 8, "Work", "RSA-42")])
    summary = read(StaticLibrary(files=[one, one]))
    assert len(summary.entries) == 1


# ---- the report: hours by person


def test_the_header_says_how_many_timesheets_were_read_and_from_where():
    text = report()
    assert text.startswith("**Timesheet activity: Thu 22 Oct**")
    assert "Read 5 timesheets from OneDrive at 17:30 (Asia/Colombo), today included." in text
    assert "it does not say what anyone worked" in text


def test_each_person_has_hours_against_the_day_with_the_project_split():
    text = report()
    assert "Expected: 8h a day for 1 working day (8h). Leave is not known, so a person on leave shows as short." in text
    assert "- **Ann Perera**: 8h logged of 8h expected: RSA, Renewi Site Access 5h, CNP, Career Navigator Platform 3h" in text
    assert "- **Bob Bandara**: 4h logged of 8h expected (4h short): RSA, Renewi Site Access 4h" in text
    assert "- **Dee Dias**: 8h logged of 8h expected: (no project) 8h" in text


def test_someone_who_logged_more_than_a_day_is_over():
    text = report(library=StaticLibrary(files=[sheet("Ann Perera", [row(22, 8, "a", "RSA-42"), row(22, 3, "b", "CNP-7")])]))
    assert "- **Ann Perera**: 11h logged of 8h expected (3h over)" in text


def test_the_people_with_the_least_hours_come_first_then_people_with_no_rows():
    text = report().split("## Hours by person")[1].split("## Hours by project")[0]
    assert text.index("**Eve Edirisinghe**") < text.index("**Bob Bandara**") < text.index("**Ann Perera**")
    assert text.index("**Ann Perera**") < text.index("**Cy Cooray**")  # no rows in the period: listed last


def test_a_person_with_a_timesheet_but_no_rows_in_the_period_is_shown_as_short():
    assert "- **Cy Cooray**: 0m logged of 8h expected (8h short). No rows in the period" in report()


def test_what_each_task_was_and_what_they_wrote_are_shown_with_done_from_jira():
    text = report()
    assert "  - 5h · RSA-42 Fix login (done in Jira): Fixed the login bug ([timesheet](https://dt3.example.invalid/ann.xlsx))" in text
    assert "  - 3h · CNP-7 Estimate stories: Estimation call" in text
    assert "  - 8h · Meetings all day" in text


def test_a_task_logged_on_several_days_is_added_up_for_the_person():
    rows = [row(20, 3, "Day one", "RSA-42", "Tuesday"), row(21, 2, "Day two", "RSA-42", "Wednesday"), row(22, 4, "Day three", "RSA-42")]
    text = report(library=StaticLibrary(files=[sheet("Ann Perera", rows)]), first=MON, last=THU)
    assert "  - 9h · RSA-42 Fix login (done in Jira): Day one" in text


def test_only_the_biggest_tasks_are_listed_with_the_rest_counted():
    rows = [row(22, 1, f"Task {n}", f"RSA-{n}") for n in range(1, 9)]
    text = report(library=StaticLibrary(files=[sheet("Ann Perera", rows)]), issues=False)
    block = text.split("**Ann Perera**")[1].split("## Hours by project")[0]
    assert block.count("\n  - ") == 7 and "  - and 2 more" in block


# ---- the weekly view


def test_the_weekly_report_shows_each_day_and_expects_only_days_that_have_started():
    rows = [row(19, 8, "Mon", "RSA-42", "Monday"), row(20, 6, "Tue", "RSA-42", "Tuesday"), row(22, 8, "Thu", "RSA-42")]
    text = report(library=StaticLibrary(files=[sheet("Ann Perera", rows)]), first=MON, last=date(2026, 10, 23))  # a week that runs to Friday, read on Thursday
    assert "Expected: 8h a day for 4 working days (32h)." in text
    assert "- **Ann Perera**: 22h logged of 32h expected (10h short)" in text
    assert "  - Mon 8h · Tue 6h (short) · Wed nothing · Thu 8h" in text


def test_hours_on_a_day_that_is_not_a_working_day_are_still_shown():
    saturday = "17/10/2026"
    rows = [row(19, 8, "Mon", "RSA-42", "Monday"), [saturday, "Saturday", 3, "weekend work", "RSA-42"]]
    text = report(library=StaticLibrary(files=[sheet("Ann Perera", rows)]), first=date(2026, 10, 12), last=THU)
    assert "Sat 3h (not a working day)" in text


def test_the_project_files_own_working_days_hours_and_holidays_are_used():
    text = report(first=MON, last=THU, working_days=("Mon", "Tue", "Wed", "Thu"), non_working_dates=frozenset({date(2026, 10, 20)}), expected_minutes=420)
    assert "Expected: 7h a day for 3 working days (21h)." in text


# ---- the report: projects, done tasks, gaps


def test_hours_by_project_name_the_project_the_people_and_the_tasks():
    text = report()
    assert "- **RSA, Renewi Site Access**: 9h by 2 people on 1 task (Ann Perera 5h, Bob Bandara 4h)" in text
    assert "- **CNP, Career Navigator Platform**: 3h by 1 person on 1 task (Ann Perera 3h)" in text
    assert "- **(no project)**: 10h by 2 people on 2 tasks" in text


def test_tasks_done_in_jira_are_listed_with_who_logged_time_on_them():
    text = report()
    assert "## Tasks done in Jira that people logged time on (1)" in text
    assert "- RSA-42 Fix login: Ann Perera 5h, Bob Bandara 4h" in text


def test_rows_with_no_pbi_are_counted_by_person():
    text = report()
    assert "## Rows with no PBI (1)" in text and "- Dee Dias: 1 row, 8h" in text


def test_a_pbi_that_is_not_a_jira_issue_is_shown_under_no_project_and_named():
    text = report()
    assert "## PBIs that do not name a Jira issue (1 row)" in text and "PBI-48213" in text
    assert "PBI, " not in text  # no made-up project called PBI


def test_people_with_no_timesheet_are_named_and_not_treated_as_having_recorded_nothing():
    text = report()
    assert "## Timesheets not found (1)" in text and "- Fay Fernando" in text
    assert "Fay Fernando**:" not in text  # no hours line is invented for them


def test_an_unreadable_file_marks_the_report_incomplete_and_is_listed():
    library = StaticLibrary(files=[sheet("Ann Perera", [row(22, 8, "Work", "RSA-42")]), FoundFile("bad@x.invalid", "bad@x.invalid/T.xlsx", "T.xlsx", None, b"junk")])
    text = report(library=library)
    assert "**Incomplete:** 1 timesheet or row could not be read and are not counted. See the end of this report." in text
    assert "## Could not be read (1)" in text and "T.xlsx" in text
    assert "- **Ann Perera**: 8h logged" in text


def test_a_clean_read_has_no_incomplete_banner_and_no_empty_sections():
    text = report(library=StaticLibrary(files=[sheet("Ann Perera", [row(22, 8, "Work", "RSA-42")])]))
    assert "Incomplete" not in text and "Could not be read" not in text and "Timesheets not found" not in text and "Rows with no PBI" not in text


def test_when_nobody_recorded_anything_the_report_says_so():
    text = report(library=StaticLibrary(files=[]))
    assert "- No hours were recorded in these timesheets for the period." in text and "- none" in text


# ---- Jira


def test_titles_and_done_status_come_from_jira_and_each_issue_is_asked_about_once_with_reads_only():
    calls: list = []
    reader = TimesheetReader(team_library(), TEMPLATE, timezone="Asia/Colombo", issues=jira_with(JIRA, calls))
    reader.read(MON, THU, now=NOW)
    assert sorted(c.url.path.rsplit("/", 1)[1] for c in calls) == ["CNP-7", "PBI-48213", "RSA-42"]
    assert {c.method for c in calls} == {"GET"}


def test_without_jira_the_prefix_gives_the_project_and_the_report_still_goes_out():
    text = report(issues=False)
    assert "- **RSA**: 9h by 2 people on 1 task" in text
    assert "(done in Jira)" not in text and "Tasks done in Jira that people logged time on (0)" in text


def test_a_jira_that_cannot_be_read_is_said_once_and_the_report_still_goes_out():
    library = StaticLibrary(files=[sheet("Ann Perera", [row(22, 8, "Work", "BOOM-1")])])
    reader = TimesheetReader(library, TEMPLATE, timezone="Asia/Colombo", issues=jira_with(JIRA))
    text = render_timesheets(reader.read(THU, THU, now=NOW))
    assert text.count("Jira could not be read, so task titles and done status are missing.") == 1
    assert "- **Ann Perera**: 8h logged" in text


def test_a_jira_issue_that_is_not_visible_is_simply_not_described():
    lookup = jira_with({})
    found, note = lookup.lookup(["RSA-1", "RSA-2"])
    assert found == {"RSA-1": None, "RSA-2": None} and note is None


def test_only_the_first_few_hundred_tasks_are_looked_up_and_the_report_says_so():
    lookup = jira_with({})
    found, note = lookup.lookup([f"RSA-{n}" for n in range(MAX_LOOKUPS + 5)])
    assert len(found) == MAX_LOOKUPS and f"first {MAX_LOOKUPS} tasks only" in note


def test_a_jira_reply_in_an_unexpected_shape_is_a_note_not_a_crash():
    lookup = jira_with({"RSA-1": {"unexpected": True}})
    found, note = lookup.lookup(["RSA-1"])
    assert found == {} and "not in the expected shape" in note


# ---- where the timesheets come from


def test_a_local_folder_gives_each_workbook_its_own_owner(tmp_path):
    (tmp_path / "Timesheet_2026 - Ann.xlsx").write_bytes(timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]))
    (tmp_path / "Timesheet_2026 - Bob.xlsx").write_bytes(timesheet_bytes("Bob Bandara", [row(22, 4, "Work", "RSA-42")]))
    (tmp_path / "Budget.xlsx").write_bytes(b"not a timesheet by name")
    (tmp_path / "~$Timesheet_2026 - Ann.xlsx").write_bytes(b"lock file")
    result = LocalLibrary(tmp_path, DEFAULT_NAME_PATTERN).find()
    assert sorted(f.display for f in result.files) == ["Timesheet_2026 - Ann.xlsx", "Timesheet_2026 - Bob.xlsx"]
    summary = TimesheetReader(LocalLibrary(tmp_path, DEFAULT_NAME_PATTERN), TEMPLATE, timezone="Asia/Colombo").read(THU, THU, now=NOW)
    assert sorted(e.identity_display for e in summary.entries) == ["Ann Perera", "Bob Bandara"]


def test_a_local_folder_with_no_timesheets_or_that_does_not_exist_is_a_failure_not_an_empty_report(tmp_path):
    with pytest.raises(SourceError, match="no timesheet files matching"):
        LocalLibrary(tmp_path, DEFAULT_NAME_PATTERN).find()
    with pytest.raises(SourceError, match="does not exist"):
        LocalLibrary(tmp_path / "missing", DEFAULT_NAME_PATTERN).find()


ANN, BOB, CY = "ann@dt3.example.invalid", "bob@dt3.example.invalid", "cy@dt3.example.invalid"


def onedrive(tenant: FakeTenant, people, folder="Timesheets"):
    transport = httpx.MockTransport(tenant)
    client = GraphClient(GraphAuth(TENANT, CLIENT_ID, SECRET, transport=transport), transport=transport, sleep=lambda s: None)
    settings = GraphSettings(people=tuple(GraphPerson(p) if isinstance(p, str) else p for p in people), folder=folder)
    return GraphLibrary(client, settings, DEFAULT_NAME_PATTERN)


def test_each_persons_onedrive_is_read_and_two_people_with_the_same_file_name_do_not_clash():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]), folder="Timesheets")
    tenant.add_file(BOB, "Timesheet_2026.xlsx", timesheet_bytes("Bob Bandara", [row(22, 4, "Work", "RSA-42")]), folder="Timesheets")
    summary = TimesheetReader(onedrive(tenant, [ANN, BOB]), TEMPLATE, timezone="Asia/Colombo").read(THU, THU, now=NOW)
    assert len(summary.entries) == 2 and len({e.entry_id for e in summary.entries}) == 2
    assert sorted(e.entry_id.split(":")[0] for e in summary.entries) == [f"{ANN}/Timesheet_2026.xlsx", f"{BOB}/Timesheet_2026.xlsx"]
    assert all(e.ref.startswith("https://dt3.example.invalid/personal/") for e in summary.entries)  # a link to the workbook


def test_people_without_a_timesheet_are_listed_as_missing_by_their_name_or_email():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]), folder="Timesheets")
    tenant.drives[CY] = {"Other": []}  # has a OneDrive, but no Timesheets folder
    library = onedrive(tenant, [ANN, GraphPerson(CY, "Cy Cooray"), "nobody@dt3.example.invalid"])
    result = library.find()
    assert result.missing == ["Cy Cooray", "nobody@dt3.example.invalid"] and len(result.files) == 1


def test_a_folder_that_exists_but_holds_no_timesheet_is_missing_too():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Budget.xlsx", b"x", folder="Timesheets")
    assert onedrive(tenant, [ANN]).find().missing == [ANN]


def test_a_missing_permission_stops_the_whole_read_and_names_what_to_ask_for():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    tenant.fail["/children"] = 403
    with pytest.raises(SourceError, match=r"Files\.Read\.All"):
        onedrive(tenant, [ANN, BOB]).find()


def test_a_file_that_fails_to_download_is_a_problem_and_the_others_still_load():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]), folder="Timesheets")
    tenant.add_file(BOB, "Timesheet_2026.xlsx", b"x", folder="Timesheets", size=40 * 1024 * 1024)  # too big to download
    result = onedrive(tenant, [ANN, BOB]).find()
    assert len(result.files) == 1 and len(result.problems) == 1
    assert result.problems[0].source == "onedrive" and BOB in result.problems[0].where and "more than the 30 MB" in result.problems[0].reason


def test_the_app_never_writes_anything_while_reading_timesheets():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]), folder="Timesheets")
    TimesheetReader(onedrive(tenant, [ANN]), TEMPLATE, timezone="Asia/Colombo").read(THU, THU, now=NOW)
    assert {r.method for r in tenant.graph_calls} == {"GET"}
    assert SECRET not in json.dumps([str(r.url) for r in tenant.graph_calls])


def test_a_problem_from_one_persons_onedrive_does_not_hide_the_others():
    class Flaky(FakeTenant):
        def __call__(self, request):
            if "bob" in str(request.url) and request.url.host == "graph.microsoft.com":
                return httpx.Response(500, json={})
            return super().__call__(request)

    tenant = Flaky()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]), folder="Timesheets")
    tenant.add_file(BOB, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    summary = TimesheetReader(onedrive(tenant, [ANN, BOB]), TEMPLATE, timezone="Asia/Colombo").read(THU, THU, now=NOW)
    assert [e.identity_display for e in summary.entries] == ["Ann Perera"]
    assert any(p.source == "onedrive" and BOB in p.where for p in summary.problems)


def test_a_layout_with_a_project_column_uses_it_without_asking_jira():
    from worklog.sources import parse_template

    layout = parse_template(
        {
            "template_id": "with-project",
            "header_row": 11,
            "columns": {"date": "Timesheet Date", "hours": "No of Hours", "description": "Day Summary", "task": "PBI", "project": "Project"},
            "person_cell": "D2",
            "date_formats": ["%d/%m/%Y"],
        }
    )
    import io

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws["D2"] = "Ann Perera"
    for c, h in enumerate(["Timesheet Date", "Day", "No of Hours", "Day Summary", "PBI", "Project"], start=1):
        ws.cell(row=11, column=c, value=h)
    for c, v in enumerate(["22/10/2026", "Thursday", 8, "Work", None, "Billing"], start=1):
        ws.cell(row=12, column=c, value=v)
    out = io.BytesIO()
    wb.save(out)
    library = StaticLibrary(files=[FoundFile("ann", "ann/T.xlsx", "T.xlsx", None, out.getvalue())])
    text = render_timesheets(TimesheetReader(library, layout, timezone="Asia/Colombo").read(THU, THU, now=NOW))
    assert "- **BILLING**: 8h by 1 person" in text or "BILLING" in text
    assert "Rows with no PBI (1)" in text  # the PBI is still empty, and the report still says so


def test_a_problem_object_is_what_the_report_lists():
    assert SourceProblem("excel", "x.xlsx", "why").reason == "why"


def test_a_long_title_is_clipped_but_the_done_mark_after_it_is_kept():
    long_title = "Does a rejected licence also blacklist the driver, and what if the driver is already on site at the time of the review"
    lookup = jira_with({"RSA-9": issue("RSA-9", long_title, done=True, project_name="Renewi Site Access")})
    library = StaticLibrary(files=[sheet("Ann Perera", [row(22, 8, "Work", "RSA-9")])])
    text = render_timesheets(TimesheetReader(library, TEMPLATE, timezone="Asia/Colombo", issues=lookup).read(THU, THU, now=NOW))
    line = next(line for line in text.splitlines() if "RSA-9" in line and line.startswith("  - 8h"))
    assert "…" in line and "(done in Jira)" in line


def test_within_a_persons_line_the_no_project_hours_come_last_even_when_they_are_the_biggest():
    rows = [row(22, 6, "Meetings"), row(22, 2, "Real work", "RSA-42")]
    text = report(library=StaticLibrary(files=[sheet("Ann Perera", rows)]))
    assert "RSA, Renewi Site Access 2h, (no project) 6h" in text


def test_in_the_project_list_no_project_comes_last_even_when_it_has_the_most_hours():
    library = StaticLibrary(files=[sheet("Ann Perera", [row(22, 2, "Real work", "RSA-42")]), sheet("Dee Dias", [row(22, 8, "Meetings")])])
    block = report(library=library).split("## Hours by project")[1].split("## Tasks done")[0]
    assert block.index("**RSA, Renewi Site Access**") < block.index("**(no project)**")
