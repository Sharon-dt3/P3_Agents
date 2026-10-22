#!/usr/bin/env python3
"""A read-only preview of the timesheet activity report: what people recorded in their Excel timesheets, daily or weekly. Prints it and saves it; nothing is posted.

  uv run python scripts/timesheet_activity_report.py                  # this week so far, Monday to today
  uv run python scripts/timesheet_activity_report.py --today          # today only
  uv run python scripts/timesheet_activity_report.py --from 2026-09-14 --to 2026-09-18

Reads the project file data/live/projects/timesheet-activity.yaml (or --project-file). Where the timesheets come from is set there: a folder on this machine, or each
person's OneDrive through Microsoft Graph. The report names real people, so it is saved under data/ (git-ignored).
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

from worklog.timesheet_tools import preview

if __name__ == "__main__":
    load_dotenv(_REPO_ROOT / ".env")  # only when run as a command
    raise SystemExit(preview(base_dir=_REPO_ROOT))
