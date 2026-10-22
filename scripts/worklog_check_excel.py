#!/usr/bin/env python3
"""Check that a timesheet file can be read with a layout template, and print only counts, dates, hours and problems. Reads, never writes.

  uv run python scripts/worklog_check_excel.py --file "data/samples/Timesheet_2026 - Sharon.xlsx" --template config/timesheets/monthly-employee-timesheet.yaml

Prints no task text. It does print the name the sheet gives the employee, because that is the text to put under `identities: excel:` in a project file.
By default it reads every date in the file; --from and --to narrow it.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from worklog.sources import (
    ExcelTimesheetSource,
    SourceError,
    TemplateError,
    TimesheetFile,
    load_template,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that a timesheet can be read; prints counts only.")
    parser.add_argument("--file", required=True)
    parser.add_argument("--template", required=True)
    parser.add_argument("--from", dest="first", default="2000-01-01")
    parser.add_argument("--to", dest="last", default="2100-12-31")
    args = parser.parse_args(argv)

    try:
        first, last = date.fromisoformat(args.first), date.fromisoformat(args.last)
        template = load_template(args.template)
    except (ValueError, TemplateError) as exc:
        print(f"cannot start: {exc}")
        return 2
    path = Path(args.file)
    if not path.exists():
        print(f"cannot start: {path} does not exist")
        return 2
    try:
        result = ExcelTimesheetSource([TimesheetFile(path, template)]).read("check", first, last)
    except SourceError as exc:
        print(f"FAILED: {exc}")
        return 1

    entries = result.entries
    print(f"Read {path.name} with layout {template.template_id}: {len(entries)} row(s) counted, {len(result.problems)} row(s) that could not be read.")
    if entries:
        names = sorted({e.identity for e in entries})
        print(f"Name(s) in the sheet (put under identities: excel:): {', '.join(names)}")
        days = sorted(e.work_date for e in entries)
        print(f"Dates: {days[0]} to {days[-1]}, {len(set(days))} distinct day(s), {sum(e.minutes for e in entries) / 60:g} hours in total.")
        months: dict[str, int] = defaultdict(int)
        for e in entries:
            months[e.work_date.strftime("%Y-%m")] += e.minutes
        for month, minutes in sorted(months.items()):
            print(f"  {month}: {minutes / 60:g}h")
        over = sorted({e.work_date for e in entries if e.work_date.weekday() >= 5})
        if over:
            print(f"  note: {len(over)} day(s) fall on a weekend: {', '.join(d.isoformat() for d in over)}")
        per_day: dict[tuple[str, date], int] = defaultdict(int)
        for e in entries:
            per_day[(e.identity, e.work_date)] += e.minutes
        double = sorted({d for (_, d), m in per_day.items() if m > 12 * 60})
        if double:
            print(f"  note: more than 12 hours on {', '.join(d.isoformat() for d in double)}")
    for problem in result.problems:
        print(f"  PROBLEM {problem.where}: {problem.reason}")
    return 1 if result.problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
