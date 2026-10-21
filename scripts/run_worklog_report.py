#!/usr/bin/env python3
"""Preview a V2 worklog report on the screen. Reads records, prints the report, and writes nothing: no proposal, no post, no database.

  uv run python scripts/run_worklog_report.py --kind daily  --date 2026-10-12
  uv run python scripts/run_worklog_report.py --kind weekly --date 2026-10-16

--date is the day to report on (the week's last day for weekly). The defaults read the fictional sample project.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    sys.path.insert(0, str(_path))

from worklog.config import ConfigError, load_project_config  # noqa: E402
from worklog.hours import breakdown_for_day, breakdown_for_week, week_start_for  # noqa: E402
from worklog.report import render_daily, render_weekly  # noqa: E402
from worklog.sources import MockWorkRecordSource, SourceError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preview a worklog report; nothing is proposed or posted.")
    parser.add_argument("--config", default=str(_REPO_ROOT / "config" / "projects" / "sample-project.yaml"))
    parser.add_argument("--entries", default=str(_REPO_ROOT / "seed" / "worklog" / "sample_entries.json"))
    parser.add_argument("--kind", choices=["daily", "weekly"], default="daily")
    parser.add_argument("--date", required=True, help="the day to report on, like 2026-10-12")
    args = parser.parse_args(argv)

    try:
        day = date.fromisoformat(args.date)
        config = load_project_config(args.config)
        source = MockWorkRecordSource(args.entries)
        first_day = week_start_for(day) if args.kind == "weekly" else day
        entries = source.fetch(config.project_id, first_day, day)
    except ValueError as exc:
        print(f"--date must look like 2026-10-12: {exc}")
        return 2
    except (ConfigError, SourceError) as exc:
        print(f"cannot make the report: {exc}")
        return 1

    if args.kind == "weekly":
        print(render_weekly(config, breakdown_for_week(config, entries, day)))
    else:
        print(render_daily(config, breakdown_for_day(config, entries, day)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
