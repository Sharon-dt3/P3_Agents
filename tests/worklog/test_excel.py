from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from openpyxl import Workbook

from worklog.hours import breakdown_for_day
from worklog.report import render_daily
from worklog.sources import (
    ExcelTimesheetSource,
    SourceError,
    TemplateError,
    TimesheetFile,
    load_template,
    parse_template,
    read_source,
)
from worklog.sources.excel import parse_date, parse_minutes
from worklog.testing import MON, TUE, WED

EXAMPLE_TEMPLATE = Path(__file__).resolve().parents[2] / "config" / "timesheets" / "example-timesheet.yaml"
FIRST, LAST = date(2026, 10, 12), date(2026, 10, 18)


def template(**overrides):
    data = {
        "template_id": "t",
        "header_row": 1,
        "columns": {"person": "Name", "date": "Date", "hours": "Hours", "description": "Task"},
        "date_formats": ["%d/%m/%Y"],
    }
    data.update(overrides)
    return parse_template(data)


def workbook(tmp_path, name="ts.xlsx", sheets=None, hidden=()):
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in (sheets or {}).items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
        if title in hidden:
            ws.sheet_state = "hidden"
    path = tmp_path / name
    wb.save(path)
    return path


def read(path, tpl, first=FIRST, last=LAST):
    return ExcelTimesheetSource([TimesheetFile(path, tpl)]).read("p", first, last)


HEADER = ["Name", "Date", "Hours", "Task"]


def test_the_example_template_loads():
    tpl = load_template(EXAMPLE_TEMPLATE)
    assert tpl.template_id == "example-timesheet"
    assert tpl.header_row == 3
    assert tpl.fill_down == frozenset({"person"})


def test_a_simple_timesheet_becomes_entries_with_a_record_reference(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["Sanduni", date(2026, 10, 12), 7.5, "UAT support"], ["Sanduni", date(2026, 10, 13), 8, "UAT support"]]})
    result = read(path, template())
    assert result.problems == []
    first = result.entries[0]
    assert (first.source, first.identity, first.work_date, first.minutes, first.description) == ("excel", "Sanduni", MON, 450, "UAT support")
    assert first.entry_id == "ts.xlsx:S:2"
    assert first.ref == "ts.xlsx, sheet S, row 2"
    assert first.source_version and len(first.source_version) == 12
    assert [e.minutes for e in result.entries] == [450, 480]


def test_only_rows_in_the_requested_days_are_returned(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", date(2026, 10, 12), 8, "x"], ["A", date(2026, 10, 20), 8, "y"]]})
    assert len(read(path, template(), first=MON, last=MON).entries) == 1
    assert read(path, template(), first=TUE, last=TUE).entries == []


def test_the_same_file_read_twice_gives_the_same_ids_and_version(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", date(2026, 10, 12), 8, "x"]]})
    a, b = read(path, template()).entries[0], read(path, template()).entries[0]
    assert (a.entry_id, a.source_version) == (b.entry_id, b.source_version)


def test_a_changed_file_has_a_different_version(tmp_path):
    one = workbook(tmp_path, "a.xlsx", {"S": [HEADER, ["A", date(2026, 10, 12), 8, "x"]]})
    two = workbook(tmp_path, "b.xlsx", {"S": [HEADER, ["A", date(2026, 10, 12), 7, "x"]]})
    assert read(one, template()).entries[0].source_version != read(two, template()).entries[0].source_version


def test_text_dates_use_the_templates_formats(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", "13/10/2026", 8, "x"]]})
    assert read(path, template()).entries[0].work_date == TUE


def test_excel_date_serial_numbers_are_read(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", 46307, 8, "x"]]})  # 2026-10-12
    assert read(path, template()).entries[0].work_date == MON


def test_a_date_without_a_year_is_reported_not_guessed(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", "13/10", 8, "x"], ["A", date(2026, 10, 12), 8, "ok"]]})
    result = read(path, template())
    assert len(result.entries) == 1
    assert len(result.problems) == 1
    problem = result.problems[0]
    assert problem.where == "ts.xlsx, sheet S, row 2"
    assert "'13/10'" in problem.reason


@pytest.mark.parametrize(
    ("hours", "word"),
    [("8h30", "not a number"), ("TBD", "not a number"), (-2, "negative"), (30, "more than a day"), (None, "empty"), ("#REF!", "not a number")],
)
def test_bad_hours_are_reported_with_the_reason(tmp_path, hours, word):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", date(2026, 10, 12), hours, "x"]]})
    result = read(path, template())
    assert result.entries == []
    assert word in result.problems[0].reason


def test_a_formula_that_was_never_calculated_is_reported_not_counted_as_zero(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", date(2026, 10, 12), "=4+4", "x"]]})  # openpyxl stores no cached value
    result = read(path, template())
    assert result.entries == []
    assert "empty" in result.problems[0].reason


def test_a_bad_hours_row_outside_the_window_is_not_a_problem_for_this_report(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", date(2026, 11, 2), "TBD", "x"]]})
    assert read(path, template()).problems == []


def test_total_rows_blank_rows_and_notes_are_ignored(tmp_path):
    rows = [HEADER, ["A", date(2026, 10, 12), 8, "x"], [], ["Total", None, 8, None], [None, None, None, "Remember to send by Friday"]]
    result = read(workbook(tmp_path, sheets={"S": rows}), template())
    assert len(result.entries) == 1
    assert result.problems == []


def test_a_missing_person_is_reported(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, [None, date(2026, 10, 12), 8, "x"]]})
    assert "name is empty" in read(path, template()).problems[0].reason


def test_a_name_written_once_and_merged_down_is_carried_to_the_rows_below(tmp_path):
    rows = [HEADER, ["Ruwan", date(2026, 10, 12), 4, "a"], [None, date(2026, 10, 13), 4, "b"], [None, date(2026, 10, 14), 4, "c"]]
    result = read(workbook(tmp_path, sheets={"S": rows}), template(fill_down=["person"]))
    assert [e.identity for e in result.entries] == ["Ruwan", "Ruwan", "Ruwan"]


def test_without_fill_down_the_blank_names_are_reported(tmp_path):
    rows = [HEADER, ["Ruwan", date(2026, 10, 12), 4, "a"], [None, date(2026, 10, 13), 4, "b"]]
    result = read(workbook(tmp_path, sheets={"S": rows}), template())
    assert len(result.entries) == 1
    assert len(result.problems) == 1


def test_hours_as_hh_mm_text_and_as_excel_time_cells(tmp_path):
    rows = [HEADER, ["A", date(2026, 10, 12), "7:30", "t"], ["A", date(2026, 10, 13), time(8, 0), "t"], ["A", date(2026, 10, 14), timedelta(hours=6, minutes=15), "t"]]
    result = read(workbook(tmp_path, sheets={"S": rows}), template(hours_format="hhmm"))
    assert [e.minutes for e in result.entries] == [450, 480, 375]


def test_a_plain_number_in_an_hh_mm_column_is_reported_not_guessed(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", date(2026, 10, 12), 7.5, "t"]]})
    assert "should hold hh:mm" in read(path, template(hours_format="hhmm")).problems[0].reason


def test_decimal_hours_with_a_comma_and_minutes_columns(tmp_path):
    result = read(workbook(tmp_path, sheets={"S": [HEADER, ["A", date(2026, 10, 12), "7,5", "t"]]}), template())
    assert result.entries[0].minutes == 450
    result = read(workbook(tmp_path, "m.xlsx", {"S": [HEADER, ["A", date(2026, 10, 12), 450, "t"]]}), template(hours_format="minutes"))
    assert result.entries[0].minutes == 450


def test_one_sheet_per_person_with_the_name_in_a_fixed_cell(tmp_path):
    sheets = {
        "Sanduni": [["Name:", "Sanduni W"], [], ["Date", "Hours", "Task"], [date(2026, 10, 12), 8, "UAT"]],
        "Ruwan": [["Name:", "Ruwan S"], [], ["Date", "Hours", "Task"], [date(2026, 10, 12), 4, "Review"]],
    }
    tpl = template(header_row=3, person_cell="B1", columns={"date": "Date", "hours": "Hours", "description": "Task"}, date_formats=["%Y-%m-%d"])
    result = read(workbook(tmp_path, sheets=sheets), tpl)
    assert sorted((e.identity, e.minutes) for e in result.entries) == [("Ruwan S", 240), ("Sanduni W", 480)]


def test_an_empty_person_cell_is_an_error(tmp_path):
    sheets = {"S": [["Name:", None], [], ["Date", "Hours"], [date(2026, 10, 12), 8]]}
    tpl = template(header_row=3, person_cell="B1", columns={"date": "Date", "hours": "Hours"})
    with pytest.raises(SourceError, match="cell B1"):
        read(workbook(tmp_path, sheets=sheets), tpl)


def test_hidden_sheets_are_skipped_unless_named(tmp_path):
    sheets = {"Visible": [HEADER, ["A", date(2026, 10, 12), 8, "x"]], "Scratch": [HEADER, ["A", date(2026, 10, 12), 8, "y"]]}
    path = workbook(tmp_path, sheets=sheets, hidden=("Scratch",))
    assert [e.description for e in read(path, template()).entries] == ["x"]
    assert [e.description for e in read(path, template(sheets=["Scratch"])).entries] == ["y"]


def test_a_missing_sheet_is_an_error(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER]})
    with pytest.raises(SourceError, match="no sheet named 'Hours'"):
        read(path, template(sheets=["Hours"]))


def test_headers_not_where_the_template_says_is_an_error_that_names_what_was_found(tmp_path):
    path = workbook(tmp_path, sheets={"S": [["Employee", "Day", "Time", "Notes"], ["A", date(2026, 10, 12), 8, "x"]]})
    with pytest.raises(SourceError, match="no column headed 'Name'.*employee, day, time, notes"):
        read(path, template())


def test_a_header_row_beyond_the_sheet_is_an_error(tmp_path):
    with pytest.raises(SourceError, match="no row 5"):
        read(workbook(tmp_path, sheets={"S": [HEADER]}), template(header_row=5))


def test_a_file_that_is_not_a_workbook_is_an_error(tmp_path):
    bad = tmp_path / "bad.xlsx"
    bad.write_text("not a workbook", encoding="utf-8")
    with pytest.raises(SourceError, match="not a readable .xlsx"):
        read(bad, template())


def test_a_missing_file_is_an_error_not_an_empty_timesheet(tmp_path):
    with pytest.raises(SourceError, match="cannot read missing.xlsx"):
        read(tmp_path / "missing.xlsx", template())


def test_headers_match_without_regard_to_case_or_spaces(tmp_path):
    path = workbook(tmp_path, sheets={"S": [[" name ", "DATE", "hours", "TASK"], ["A", date(2026, 10, 12), 8, "x"]]})
    assert len(read(path, template()).entries) == 1


def test_a_second_file_with_a_problem_does_not_hide_the_first_files_entries(tmp_path):
    good = workbook(tmp_path, "good.xlsx", {"S": [HEADER, ["A", date(2026, 10, 12), 8, "x"]]})
    bad = workbook(tmp_path, "bad.xlsx", {"S": [HEADER, ["B", "13/10", 8, "y"]]})
    source = ExcelTimesheetSource([TimesheetFile(good, template()), TimesheetFile(bad, template())])
    result = source.read("p", FIRST, LAST)
    assert [e.identity for e in result.entries] == ["A"]
    assert "bad.xlsx" in result.problems[0].where


def test_a_whole_report_from_a_real_shaped_timesheet(config, tmp_path):
    rows = [HEADER, ["Bob B", date(2026, 10, 12), 5, "UAT"], ["Bob B", date(2026, 10, 12), 3, "Support"], ["Bob B", "12.10", 8, "bad date"]]
    result = read(workbook(tmp_path, sheets={"S": rows}), template())
    entries = [e.__class__(**{**e.__dict__, "source": "excel", "identity": "Bob B"}) for e in result.entries]
    text = render_daily(config, breakdown_for_day(config, entries, MON), result.problems)
    assert "- **Bob**: 8h of 8h" in text
    assert "**Incomplete:** 1 record(s) could not be read" in text
    assert "row 4: the date '12.10' does not match %d/%m/%Y" in text


def test_read_source_uses_the_excel_sources_own_read(tmp_path):
    path = workbook(tmp_path, sheets={"S": [HEADER, ["A", "bad", 8, "x"]]})
    assert read_source(ExcelTimesheetSource([TimesheetFile(path, template())]), "p", FIRST, LAST).problems


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"template_id": ""}, "template_id"),
        ({"header_row": 0}, "header_row"),
        ({"columns": {"person": "Name", "date": "Date"}}, "hours"),
        ({"columns": {"date": "Date", "hours": "Hours"}}, "where the person is"),
        ({"hours_format": "fractions"}, "hours_format"),
        ({"fill_down": ["hours"]}, "fill_down"),
        ({"person_cell": "somewhere", "columns": {"date": "Date", "hours": "Hours"}}, "not a cell"),
        ({"total_row_patterns": ["("]}, "invalid pattern"),
    ],
)
def test_a_bad_template_names_what_is_wrong(change, message):
    data = {"template_id": "t", "header_row": 1, "columns": {"person": "Name", "date": "Date", "hours": "Hours"}}
    data.update(change)
    with pytest.raises(TemplateError, match=message):
        parse_template(data)


def test_an_unreadable_template_file_is_a_clear_error(tmp_path):
    with pytest.raises(TemplateError, match="cannot read"):
        load_template(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("template_id: [unclosed", encoding="utf-8")
    with pytest.raises(TemplateError, match="not valid YAML"):
        load_template(bad)


def test_date_and_hours_parsers_directly():
    assert parse_date(datetime(2026, 10, 12, 9, 30), ("%Y-%m-%d",)) == MON  # noqa: DTZ001 -- a date cell has no timezone
    assert parse_date("2026-10-14", ("%Y-%m-%d",)) == WED
    assert parse_minutes("08:15", "hhmm") == 495
    assert parse_minutes(0, "decimal") == 0
    assert parse_minutes(7.33, "decimal") == 440
