"""The monthly employee timesheet: the employee's name in a cell at the top, a header block above the table, and dates Excel may have swapped.

The workbook here is made up. It copies the quirks of a real DT3 timesheet (a header block, a name in D2, real Excel dates whose day and month are
swapped when the day is 12 or less, text dates for the rest, day names typed by hand) without any of its content.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from worklog.sources import (
    ExcelTimesheetSource,
    TemplateError,
    TimesheetFile,
    load_template,
    parse_template,
)
from worklog.sources.excel import _RowProblem, resolve_date

REAL_LAYOUT = Path(__file__).resolve().parents[2] / "config" / "timesheets" / "monthly-employee-timesheet.yaml"
FORMATS = ("%d/%m/%Y",)


def excel_date(year: int, month: int, day: int) -> datetime:
    """What openpyxl returns for a date cell: a datetime with no timezone."""
    return datetime(year, month, day)  # noqa: DTZ001 -- an Excel date cell has no timezone


def layout(**changes):
    data = {
        "template_id": "monthly",
        "header_row": 11,
        "columns": {"date": "Timesheet Date", "weekday": "Day", "hours": "No of Hours", "description": "Day Summary", "task": "PBI"},
        "person_cell": "D2",
        "hours_format": "decimal",
        "date_formats": list(FORMATS),
    }
    data.update(changes)
    return parse_template(data)


def monthly_workbook(tmp_path, rows, *, name="Timesheet - Ann.xlsx", sheet="September 26", employee="Ann Perera"):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws["A1"] = "Monthly Timesheet"
    ws.merge_cells("A1:D1")
    for row, label, value in ((2, "Employee Name", employee), (3, "Reporting To", "A Manager"), (4, "Timesheet Month", "September"), (5, "Total Business Days", 22), (8, "Total Logged Hours", 999)):
        ws[f"A{row}"] = label
        ws.merge_cells(f"A{row}:C{row}")
        ws[f"D{row}"] = value
    for col, head in enumerate(["Timesheet Date", "Day", "No of Hours", "Day Summary", "PBI"], start=1):
        ws.cell(row=11, column=col, value=head)
    for offset, row in enumerate(rows):
        for col, value in enumerate(row, start=1):
            ws.cell(row=12 + offset, column=col, value=value)
    path = tmp_path / name
    wb.save(path)
    return path


def read(path, tpl=None, first=date(2026, 9, 1), last=date(2026, 9, 30)):
    return ExcelTimesheetSource([TimesheetFile(path, tpl or layout())]).read("p", first, last)


def by_day(result):
    return {e.work_date: e for e in result.entries}


# Excel in a month/day setting read "1/9/2026" typed as day/month as 9 January. The rows below are what such a sheet holds.
SWAPPED_AND_TEXT = [
    [excel_date(2026, 1, 9), "Tuesday", 8, "built the thing", None],  # 1 September, swapped
    [excel_date(2026, 2, 9), "Wednesday", 7.5, "tested the thing", "PBI-7"],  # 2 September, swapped
    [excel_date(2026, 9, 9), "Wednesday", 8, "same either way round", None],  # day and month the same, so nothing to settle
    [excel_date(2026, 10, 9), "Thursday", 8, "10 September, swapped", None],
    ["14/9/2026", "Monday", 8, "a text date, day first", None],
    ["29/09/2026", "Wednesday", 8, "a text date with a wrong day name: 29 September 2026 is a Tuesday", None],
]


def test_swapped_dates_are_put_right_by_the_day_name(tmp_path):
    result = read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT))
    assert result.problems == []
    assert sorted(by_day(result)) == [date(2026, 9, d) for d in (1, 2, 9, 10, 14, 29)]


def test_text_dates_are_used_as_written_even_when_the_day_name_is_wrong(tmp_path):
    result = read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT))
    assert date(2026, 9, 29) in by_day(result) and result.problems == []  # the date cannot be swapped, so a typo in the day name changes nothing


def test_a_real_date_that_was_read_correctly_is_left_alone(tmp_path):
    rows = [[excel_date(2026, 9, 3), "Thursday", 8, "read correctly in a day/month Excel", None], [excel_date(2026, 9, 18), "Friday", 8, "day above 12", None]]
    assert sorted(by_day(read(monthly_workbook(tmp_path, rows)))) == [date(2026, 9, 3), date(2026, 9, 18)]


def test_without_a_weekday_column_dates_are_used_as_read_so_the_rule_is_opt_in(tmp_path):
    columns = {"date": "Timesheet Date", "hours": "No of Hours", "description": "Day Summary"}
    result = read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT), layout(columns=columns), first=date(2026, 1, 1), last=date(2026, 12, 31))
    assert date(2026, 1, 9) in by_day(result) and date(2026, 9, 1) not in by_day(result)


def test_the_name_hours_description_and_task_come_from_the_right_places(tmp_path):
    entry = by_day(read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT)))[date(2026, 9, 2)]
    assert entry.identity == "Ann Perera"
    assert entry.minutes == 450
    assert entry.description == "tested the thing"
    assert entry.task_key == "PBI-7"
    assert entry.ref == "Timesheet - Ann.xlsx, sheet September 26, row 13"
    assert by_day(read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT)))[date(2026, 9, 1)].task_key is None


def test_the_header_block_and_its_totals_are_not_read_as_time(tmp_path):
    result = read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT), first=date(2020, 1, 1), last=date(2030, 12, 31))
    assert len(result.entries) == 6 and result.problems == []  # the 22 business days and 999 total hours in the block are not rows of the table


def test_a_row_the_day_name_cannot_settle_is_reported_not_guessed(tmp_path):
    rows = [
        [excel_date(2026, 3, 5), "Friday", 8, "5 March 2026 is a Thursday and 3 May a Sunday", None],
        [excel_date(2026, 4, 5), None, 8, "no day name", None],
        [excel_date(2026, 6, 5), "someday", 8, "a day name that is not one", None],
    ]
    result = read(monthly_workbook(tmp_path, rows), first=date(2026, 1, 1), last=date(2026, 12, 31))
    assert result.entries == []
    assert [p.where for p in result.problems] == [f"Timesheet - Ann.xlsx, sheet September 26, row {n}" for n in (12, 13, 14)]
    assert "fits neither" in result.problems[0].reason
    assert "cannot settle which" in result.problems[1].reason and "cannot settle which" in result.problems[2].reason
    assert "Thu 05 Mar 2026" in result.problems[0].reason and "Sun 03 May 2026" in result.problems[0].reason


def _same_weekday_both_ways() -> tuple[date, date]:
    for month in range(1, 13):
        for day in range(1, 13):
            if day != month and date(2026, month, day).weekday() == date(2026, day, month).weekday():
                return date(2026, month, day), date(2026, day, month)
    raise AssertionError("no such date in 2026")


def test_a_date_whose_day_name_fits_both_readings_is_reported_not_guessed():
    as_read, swapped = _same_weekday_both_ways()
    label = as_read.strftime("%A")
    with pytest.raises(_RowProblem, match="fits both"):
        resolve_date(excel_date(as_read.year, as_read.month, as_read.day), FORMATS, label, check_weekday=True)
    assert swapped.weekday() == as_read.weekday()


@pytest.mark.parametrize(
    ("value", "label", "expected"),
    [
        (excel_date(2026, 1, 9), "Tuesday", date(2026, 9, 1)),
        (excel_date(2026, 1, 9), "tue", date(2026, 9, 1)),
        (excel_date(2026, 1, 9), " TUESDAY ", date(2026, 9, 1)),
        (excel_date(2026, 1, 9), "Friday", date(2026, 1, 9)),  # 9 January 2026 really is a Friday
        (excel_date(2026, 12, 10), "Monday", date(2026, 10, 12)),  # the 12th is the last day that can be swapped: 12 October read as 10 December
        (excel_date(2026, 9, 13), "Sunday", date(2026, 9, 13)),  # the 13th cannot be swapped (there is no 13th month)
        (excel_date(2026, 6, 9), "Sunday", date(2026, 9, 6)),  # 6 September is a Sunday
        (date(2026, 2, 9), "Wednesday", date(2026, 9, 2)),
        ("14/9/2026", "Sunday", date(2026, 9, 14)),
    ],
)
def test_resolving_a_date(value, label, expected):
    assert resolve_date(value, FORMATS, label, check_weekday=True) == expected


def test_resolving_without_the_check_never_swaps():
    assert resolve_date(excel_date(2026, 1, 9), FORMATS, "Tuesday") == date(2026, 1, 9)


def test_the_weekday_column_must_exist_in_the_sheet(tmp_path):
    columns = {"date": "Timesheet Date", "weekday": "Weekday", "hours": "No of Hours"}
    with pytest.raises(Exception, match="no column headed 'Weekday'"):
        read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT), layout(columns=columns))


def test_an_empty_name_cell_stops_the_read_instead_of_attributing_time_to_nobody(tmp_path):
    with pytest.raises(Exception, match="cell D2, which should hold the person's name, is empty"):
        read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT, employee=None))


def test_one_sheet_per_month_are_all_read(tmp_path):
    path = monthly_workbook(tmp_path, SWAPPED_AND_TEXT[:2])
    from openpyxl import load_workbook

    wb = load_workbook(path)
    october = wb.copy_worksheet(wb["September 26"])
    october.title = "October 26"
    october["A12"] = "05/10/2026"
    october["B12"] = "Monday"
    wb.save(path)
    result = read(path, first=date(2026, 9, 1), last=date(2026, 10, 31))
    assert date(2026, 10, 5) in by_day(result) and date(2026, 9, 1) in by_day(result)


def test_the_shipped_template_for_this_layout_loads_and_reads_the_made_up_sheet(tmp_path):
    tpl = load_template(REAL_LAYOUT)
    assert tpl.person_cell == "D2" and tpl.header_row == 11 and "weekday" in tpl.columns
    result = read(monthly_workbook(tmp_path, SWAPPED_AND_TEXT), tpl)
    assert len(result.entries) == 6 and result.problems == []


def test_a_template_with_a_bad_person_cell_is_still_refused():
    with pytest.raises(TemplateError, match="person_cell"):
        layout(person_cell="not a cell")


def _check_script():
    import importlib.util

    spec = importlib.util.spec_from_file_location("worklog_check_excel", Path(__file__).resolve().parents[2] / "scripts" / "worklog_check_excel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def test_the_check_script_prints_counts_dates_and_the_name_but_never_the_task_text(tmp_path, capsys):
    path = monthly_workbook(tmp_path, SWAPPED_AND_TEXT)
    code = _check_script()(["--file", str(path), "--template", str(REAL_LAYOUT)])
    out = capsys.readouterr().out
    assert code == 0
    assert "6 row(s) counted, 0 row(s) that could not be read" in out
    assert "Ann Perera" in out
    assert "Dates: 2026-09-01 to 2026-09-29, 6 distinct day(s), 47.5 hours in total." in out
    assert "2026-09: 47.5h" in out
    for text in ("built the thing", "tested the thing", "same either way round"):
        assert text not in out


def test_the_check_script_exits_1_and_names_the_row_when_a_row_cannot_be_read(tmp_path, capsys):
    path = monthly_workbook(tmp_path, [[excel_date(2026, 3, 5), "Friday", 8, "x", None]])
    code = _check_script()(["--file", str(path), "--template", str(REAL_LAYOUT)])
    out = capsys.readouterr().out
    assert code == 1
    assert "PROBLEM Timesheet - Ann.xlsx, sheet September 26, row 12: the date could be" in out


def test_the_check_script_flags_a_weekend_and_a_very_long_day(tmp_path, capsys):
    rows = [["05/09/2026", "Saturday", 8, "x", None], ["07/09/2026", "Monday", 9, "x", None], ["07/09/2026", "Monday", 4, "x", None]]
    code = _check_script()(["--file", str(monthly_workbook(tmp_path, rows)), "--template", str(REAL_LAYOUT)])
    out = capsys.readouterr().out
    assert code == 0
    assert "1 day(s) fall on a weekend: 2026-09-05" in out
    assert "more than 12 hours on 2026-09-07" in out


def test_the_check_script_refuses_a_missing_file_and_a_missing_template(tmp_path, capsys):
    assert _check_script()(["--file", str(tmp_path / "nope.xlsx"), "--template", str(REAL_LAYOUT)]) == 2
    assert "does not exist" in capsys.readouterr().out
    path = monthly_workbook(tmp_path, SWAPPED_AND_TEXT)
    assert _check_script()(["--file", str(path), "--template", str(tmp_path / "nope.yaml")]) == 2
    assert "cannot start" in capsys.readouterr().out


def test_the_check_script_fails_clearly_when_the_name_cell_is_empty(tmp_path, capsys):
    path = monthly_workbook(tmp_path, SWAPPED_AND_TEXT, employee=None)
    assert _check_script()(["--file", str(path), "--template", str(REAL_LAYOUT)]) == 1
    assert "FAILED:" in capsys.readouterr().out
