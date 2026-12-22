#!/usr/bin/env python3
"""Post one labelled test line to a Teams channel, as the Worklog Summary agent would.

  uv run python scripts/worklog_test_message.py --channel=19:...@thread.tacv2

DEB runs this from its New agents page before an agent goes live in a channel. It prints one JSON line.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from dotenv import load_dotenv

from worklog.connectivity import main

if __name__ == "__main__":
    load_dotenv(_REPO_ROOT / ".env")
    raise SystemExit(main())
