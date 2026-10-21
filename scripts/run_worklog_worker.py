#!/usr/bin/env python3
"""Run the V2 work-record report worker for every project in config/projects/.

  uv run python scripts/run_worklog_worker.py --check
  uv run python scripts/run_worklog_worker.py --once --project sample-project --kind daily --date 2026-10-12
  uv run python scripts/run_worklog_worker.py

Reports go to a local file (shadow mode) unless you pass --publisher teams. Each report is proposed for a person to approve first.
Credentials are read from .env and the environment; none is printed.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

from worklog.cli import configure_logging, main

if __name__ == "__main__":
    load_dotenv(_REPO_ROOT / ".env")
    configure_logging()
    raise SystemExit(main(base_dir=_REPO_ROOT))
