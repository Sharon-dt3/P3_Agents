"""Excel timesheets as a source. Reads .xlsx files through a per-layout template and turns each row into a WorkEntry.

Timesheet files do not all look the same (each person or team may keep their own layout), so nothing is guessed: a template (config/timesheets/*.yaml) says which sheets to read,
which row holds the headers, which headers are the date, the person, the hours and the description, and how hours and dates are written.

What happens to what is not understood, by size:
  * The file cannot be opened, or its headers are not where the template says: a SourceError. The whole read fails and nothing is posted,
    because a changed layout must be noticed, not turned into "nobody recorded time".
  * A row has some data but a date or hours that cannot be read: a SourceProblem. The row is reported by file, sheet and row number, the
    report says it is incomplete, and the row is not counted.
  * A row that is empty, a total, or only notes: ignored, because it is not time.

Dates typed day/month in a month/day Excel come out swapped (1 September becomes 9 January) whenever the day is 12 or less, and the cell looks like
a perfectly good date. A template that names a `weekday` column settles each such date by the day name beside it: the reading that falls on that
weekday is used. If neither reading fits, or both do, or the day name is missing, the row is reported rather than guessed. Dates with a day above 12
cannot be swapped and are used as read.

A template may also name a `project` column, for layouts that say which project each row is for; a layout without one leaves the project to be worked out
from the ticket (the PBI) elsewhere.

Entries are identified by file, sheet and row, so reading the same file twice counts once. Each entry carries a short fingerprint of
the file's contents (source_version), so a report can say which version of a timesheet it used.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import yaml
from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel

from worklog.models import SourceProblem, WorkEntry
from worklog.sources.base import SourceError, SourceResult

REQUIRED_COLUMNS = ("date", "hours")
HOURS_FORMATS = ("decimal", "hhmm", "minutes")
DEFAULT_TOTAL_ROWS = (r"(grand\s+|sub)?totals?", r"weekly total", r"total hours")
MAX_MINUTES_PER_ROW = 24 * 60
_HHMM = re.compile(r"^\s*(\d{1,3}):(\d{2})(?::(\d{2}))?\s*$")
_DECIMAL = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*$")


class TemplateError(ValueError):
    """The timesheet template file cannot be used, and the message says which part and why."""


@dataclass(frozen=True)
class TimesheetTemplate:
    template_id: str
    header_row: int
    columns: dict[str, str]  # field -> the header text that holds it: date, hours, person, description, task
    sheets: tuple[str, ...] | None = None  # None means every visible sheet
    person_cell: str | None = None  # a fixed cell holding the person's name, when each person has their own sheet
    hours_format: str = "decimal"
    date_formats: tuple[str, ...] = ("%Y-%m-%d",)
    fill_down: frozenset[str] = frozenset()  # fields written once and merged over the rows below ("person", "date")
    total_row_patterns: tuple[str, ...] = DEFAULT_TOTAL_ROWS
    default_description: str = "Timesheet row"
    _total_res: tuple[re.Pattern[str], ...] = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_total_res", tuple(re.compile(p, re.IGNORECASE) for p in self.total_row_patterns))


def parse_template(data: dict[str, Any]) -> TimesheetTemplate:
    if not isinstance(data, dict):
        raise TemplateError("the template must be a mapping of settings")
    tid = str(data.get("template_id") or "")
    if not tid:
        raise TemplateError("'template_id' is required")
    where = f"template {tid}"
    header_row = data.get("header_row")
    if isinstance(header_row, bool) or not isinstance(header_row, int) or header_row < 1:
        raise TemplateError(f"{where}: 'header_row' must be a row number, 1 or more")
    columns = {str(k): str(v) for k, v in (data.get("columns") or {}).items()}
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise TemplateError(f"{where}: columns must name the headers for {', '.join(missing)}")
    person_cell = data.get("person_cell")
    if "person" not in columns and not person_cell:
        raise TemplateError(f"{where}: say where the person is, with a 'person' column or a 'person_cell'")
    if person_cell is not None and not re.fullmatch(r"[A-Za-z]{1,3}[1-9]\d*", str(person_cell)):
        raise TemplateError(f"{where}: person_cell {person_cell!r} is not a cell like B1")
    hours_format = str(data.get("hours_format", "decimal"))
    if hours_format not in HOURS_FORMATS:
        raise TemplateError(f"{where}: hours_format must be one of {', '.join(HOURS_FORMATS)}")
    date_formats = tuple(str(f) for f in (data.get("date_formats") or ("%Y-%m-%d",)))
    fill_down = frozenset(str(f) for f in (data.get("fill_down") or ()))
    bad_fill = fill_down - {"person", "date"}
    if bad_fill:
        raise TemplateError(f"{where}: fill_down can only name person or date, got {sorted(bad_fill)}")
    sheets = data.get("sheets")
    patterns = tuple(str(p) for p in (data.get("total_row_patterns") or DEFAULT_TOTAL_ROWS))
    try:
        for pattern in patterns:
            re.compile(pattern)
    except re.error as exc:
        raise TemplateError(f"{where}: total_row_patterns has an invalid pattern: {exc}") from exc
    return TimesheetTemplate(
        template_id=tid,
        header_row=header_row,
        columns=columns,
        sheets=tuple(str(s) for s in sheets) if sheets else None,
        person_cell=str(person_cell).upper() if person_cell else None,
        hours_format=hours_format,
        date_formats=date_formats,
        fill_down=fill_down,
        total_row_patterns=patterns,
        default_description=str(data.get("default_description", "Timesheet row")),
    )


def load_template(path: str | Path) -> TimesheetTemplate:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise TemplateError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise TemplateError(f"{path} is not valid YAML: {exc}") from exc
    return parse_template(data)


@dataclass(frozen=True)
class TimesheetFile:
    path: Path
    template: TimesheetTemplate


class _RowProblem(Exception):
    """One row's date or hours cannot be read. Becomes a SourceProblem."""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def parse_date(value: Any, formats: tuple[str, ...]) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 20000 <= value <= 80000:  # an Excel date serial: 1954 to 2119
            return from_excel(value).date()
        raise _RowProblem(f"the date {value!r} is a number that is not a date")
    text = _text(value)
    if not text:
        raise _RowProblem("the date is empty")
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date()  # noqa: DTZ007 -- a calendar date from text, no timezone involved
        except ValueError:
            continue
    raise _RowProblem(f"the date {text!r} does not match {' or '.join(formats)}")


_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _weekday_of(label: Any) -> int | None:
    return _WEEKDAYS.get(_text(label).casefold()[:3])


def resolve_date(value: Any, formats: tuple[str, ...], weekday_label: Any = None, *, check_weekday: bool = False) -> date:
    """The date in a cell. With check_weekday, a real Excel date that could have its day and month swapped is settled by the day name beside it."""
    read_date = parse_date(value, formats)
    if not check_weekday or not isinstance(value, date):  # text dates were read with the template's own format, so they are not swapped
        return read_date
    if read_date.day > 12 or read_date.day == read_date.month:  # the two readings are the same date, or the swapped one is not a date
        return read_date
    swapped = date(read_date.year, read_date.day, read_date.month)
    wanted = _weekday_of(weekday_label)
    shown = f"{read_date:%a %d %b %Y} or, if the day and month are swapped, {swapped:%a %d %b %Y}"
    if wanted is None:
        raise _RowProblem(f"the date could be {shown}, and the day name {_text(weekday_label)!r} cannot settle which")
    as_read, as_swapped = read_date.weekday() == wanted, swapped.weekday() == wanted
    if as_read and not as_swapped:
        return read_date
    if as_swapped and not as_read:
        return swapped
    if as_read and as_swapped:
        raise _RowProblem(f"the date could be {shown}, and the day name {_text(weekday_label)!r} fits both")
    raise _RowProblem(f"the date could be {shown}, and the day name {_text(weekday_label)!r} fits neither")


def parse_minutes(value: Any, hours_format: str) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise _RowProblem("the hours are empty (a formula that was never calculated also reads as empty)")
    if isinstance(value, bool):
        raise _RowProblem(f"the hours {value!r} are not a number")
    if isinstance(value, datetime):
        raise _RowProblem(f"the hours cell holds a date and time, {value!r}")
    if isinstance(value, time):
        minutes = value.hour * 60 + value.minute + (1 if value.second >= 30 else 0)
    elif isinstance(value, timedelta):
        minutes = round(value.total_seconds() / 60)
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            raise _RowProblem("the hours are not a number")
        if hours_format == "hhmm":
            raise _RowProblem(f"the hours {value!r} are a plain number in a column that should hold hh:mm")
        minutes = round(value * 60) if hours_format == "decimal" else round(value)
    else:
        text = str(value).strip()
        if hours_format == "hhmm":
            match = _HHMM.match(text)
            if match is None:
                raise _RowProblem(f"the hours {text!r} are not hh:mm")
            minutes = int(match.group(1)) * 60 + int(match.group(2))
        else:
            match = _DECIMAL.match(text)
            if match is None:
                raise _RowProblem(f"the hours {text!r} are not a number")
            number = float(match.group(1).replace(",", "."))
            minutes = round(number * 60) if hours_format == "decimal" else round(number)
    if minutes < 0:
        raise _RowProblem(f"the hours are negative ({minutes} minutes)")
    if minutes > MAX_MINUTES_PER_ROW:
        raise _RowProblem(f"the hours are more than a day ({minutes // 60}h {minutes % 60}m)")
    return minutes


def _file_version(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


class ExcelTimesheetSource:
    """Reads the configured timesheet files. Read-only: the files are opened, never written."""

    name = "excel"

    def __init__(self, files: list[TimesheetFile]) -> None:
        self._files = list(files)

    def fetch(self, project_id: str, first_day: date, last_day: date) -> list[WorkEntry]:
        return self.read(project_id, first_day, last_day).entries

    def read(self, project_id: str, first_day: date, last_day: date) -> SourceResult:
        entries: list[WorkEntry] = []
        problems: list[SourceProblem] = []
        for tsfile in self._files:
            file_entries, file_problems = self._read_file(tsfile, first_day, last_day)
            entries.extend(file_entries)
            problems.extend(file_problems)
        return SourceResult(entries, problems)

    def _read_file(self, tsfile: TimesheetFile, first_day: date, last_day: date) -> tuple[list[WorkEntry], list[SourceProblem]]:
        path, template = tsfile.path, tsfile.template
        try:
            version = _file_version(path)
            workbook = load_workbook(path, read_only=True, data_only=True)
        except OSError as exc:
            raise SourceError(f"cannot read {path.name}: {exc.strerror or exc}") from exc
        except Exception as exc:
            raise SourceError(f"{path.name} is not a readable .xlsx workbook: {exc}") from exc
        return self._read_workbook(workbook, path.name, version, template, first_day, last_day, ref_url=None)

    def read_bytes(
        self, name: str, data: bytes, template: TimesheetTemplate, first_day: date, last_day: date, *, ref_url: str | None = None
    ) -> tuple[list[WorkEntry], list[SourceProblem]]:
        """One workbook that is already in memory, for example downloaded from OneDrive. `name` identifies it in entries and problems (make it unique across
        people), and `ref_url`, when given, is the link each entry carries instead of a file-and-row text."""
        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise SourceError(f"{name} is not a readable .xlsx workbook: {exc}") from exc
        return self._read_workbook(workbook, name, hashlib.sha256(data).hexdigest()[:12], template, first_day, last_day, ref_url=ref_url)

    def _read_workbook(
        self, workbook: Any, name: str, version: str, template: TimesheetTemplate, first_day: date, last_day: date, *, ref_url: str | None
    ) -> tuple[list[WorkEntry], list[SourceProblem]]:
        entries: list[WorkEntry] = []
        problems: list[SourceProblem] = []
        try:
            wanted = template.sheets
            names = list(wanted) if wanted else [ws.title for ws in workbook.worksheets if ws.sheet_state == "visible"]
            for sheet_name in names:
                if sheet_name not in workbook.sheetnames:
                    raise SourceError(f"{name} has no sheet named {sheet_name!r}; it has {', '.join(workbook.sheetnames)}")
                sheet_entries, sheet_problems = self._read_sheet(workbook[sheet_name], name, version, template, first_day, last_day, ref_url=ref_url)
                entries.extend(sheet_entries)
                problems.extend(sheet_problems)
        finally:
            workbook.close()
        return entries, problems

    def _read_sheet(
        self, ws: Any, file_name: str, version: str, template: TimesheetTemplate, first_day: date, last_day: date, *, ref_url: str | None = None
    ) -> tuple[list[WorkEntry], list[SourceProblem]]:
        rows = list(ws.iter_rows(values_only=True))
        where_sheet = f"{file_name}, sheet {ws.title}"
        if len(rows) < template.header_row:
            raise SourceError(f"{where_sheet} has no row {template.header_row}, where the headers should be")
        header = [_text(c).casefold() for c in rows[template.header_row - 1]]
        index: dict[str, int] = {}
        for fld, header_text in template.columns.items():
            try:
                index[fld] = header.index(header_text.casefold())
            except ValueError:
                raise SourceError(
                    f"{where_sheet}, row {template.header_row} has no column headed {header_text!r} (for {fld}); "
                    f"it has {', '.join(h for h in header if h) or 'no headers'}"
                ) from None

        person_from_cell = ""
        if template.person_cell:
            match = re.fullmatch(r"([A-Z]+)(\d+)", template.person_cell)
            col_letters, row_number = match.group(1), int(match.group(2))
            col_index = 0
            for ch in col_letters:
                col_index = col_index * 26 + (ord(ch) - 64)
            if row_number <= len(rows) and col_index <= len(rows[row_number - 1]):
                person_from_cell = _text(rows[row_number - 1][col_index - 1])
            if not person_from_cell:
                raise SourceError(f"{where_sheet}: cell {template.person_cell}, which should hold the person's name, is empty")

        entries: list[WorkEntry] = []
        problems: list[SourceProblem] = []
        carried: dict[str, Any] = {}
        for row_number, row in enumerate(rows[template.header_row :], start=template.header_row + 1):
            cells = list(row) + [None] * max(0, max(index.values()) + 1 - len(row))
            if all(_text(c) == "" for c in cells):
                continue
            if any(rx.fullmatch(_text(c)) for c in cells if _text(c) for rx in template._total_res):
                continue
            values = {fld: cells[i] for fld, i in index.items()}
            for fld in template.fill_down:
                if fld in values:
                    if _text(values[fld]) == "":
                        values[fld] = carried.get(fld)
                    else:
                        carried[fld] = values[fld]
            if _text(values.get("date")) == "" and _text(values.get("hours")) == "":
                continue  # notes under the table: no date and no hours means no time
            where = f"{where_sheet}, row {row_number}"
            try:
                work_date = resolve_date(values["date"], template.date_formats, values.get("weekday"), check_weekday="weekday" in index)
            except _RowProblem as exc:
                problems.append(SourceProblem("excel", where, str(exc)))
                continue
            if not (first_day <= work_date <= last_day):
                continue
            try:
                minutes = parse_minutes(values["hours"], template.hours_format)
                person = person_from_cell or _text(values.get("person"))
                if not person:
                    raise _RowProblem("the person's name is empty")
            except _RowProblem as exc:
                problems.append(SourceProblem("excel", where, str(exc)))
                continue
            description = _text(values.get("description")) or template.default_description
            entries.append(
                WorkEntry(
                    entry_id=f"{file_name}:{ws.title}:{row_number}",
                    source="excel",
                    identity=person,
                    work_date=work_date,
                    minutes=minutes,
                    description=description,
                    ref=ref_url or where,
                    task_key=_text(values.get("task")) or None,
                    project_key=_text(values.get("project")) or None,
                    source_version=version,
                    identity_display=person,
                )
            )
        return entries, problems
