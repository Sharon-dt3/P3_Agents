#!/usr/bin/env python3
"""List, read, approve and reject V2 work-record reports.

  uv run python scripts/worklog_approve.py list
  uv run python scripts/worklog_approve.py show 8911489c
  uv run python scripts/worklog_approve.py --as you@digitalt3.com approve 8911489c
  uv run python scripts/worklog_approve.py --as you@digitalt3.com reject 8911489c --reason "wrong week"

Approving sends the report at once: to data/logs/worklog_shadow.log by default, or to Teams with --publisher teams.
This is separate from P1's approve_cli.py, which is for P1's own proposals and uses P1's Teams publisher.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

from worklog.approval_cli import main

if __name__ == "__main__":
    load_dotenv(_REPO_ROOT / ".env")
    raise SystemExit(main(base_dir=_REPO_ROOT))
