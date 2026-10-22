#!/usr/bin/env python3
"""Check, step by step, whether the app can read people's timesheets from OneDrive. Prints counts and hours only: no names, no task text, no secrets. Reads, never writes.

  uv run python scripts/worklog_check_graph.py
  uv run python scripts/worklog_check_graph.py --project-file data/live/projects/timesheet-activity.yaml --limit 3

Needs GRAPH_APP_CLIENT_ID and GRAPH_APP_CLIENT_SECRET in .env (and GRAPH_APP_TENANT_ID, or AZURE_TENANT_ID), and a project file with a `graph` section. The app
registration must have the Microsoft Graph Application permission Files.Read.All with admin consent. Run this the moment the permission is granted.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

from worklog.timesheet_tools import check

if __name__ == "__main__":
    load_dotenv(_REPO_ROOT / ".env")
    raise SystemExit(check(base_dir=_REPO_ROOT))
