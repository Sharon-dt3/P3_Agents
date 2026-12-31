"""The scheduled timesheet activity reports: read everyone's timesheets, write the summary, propose it, and send it only once a person has approved (or, for a project that
says so, as soon as it is made).

Same gate as the other reports (job._propose_and_send). Timesheets that cannot be found at all (no permission, no folder) stop the job and post nothing. A person's file that
cannot be read, or a row that cannot be understood, is shown in the report, which is then marked Incomplete. It is posted like any other where the project needs no approval.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

from spine.approval.proposals import ProposalStore
from spine.config.calendar import is_working_day

from p1.storage.db import DEFAULT_DB_PATH
from worklog import job
from worklog.config import ProjectConfig
from worklog.hours import week_start_for
from worklog.identity import identify
from worklog.sources.base import SourceError
from worklog.timesheet_activity import TimesheetReader, render_timesheets


def build_timesheet_content(
    config: ProjectConfig, reader: TimesheetReader, first_day: date, last_day: date, now: datetime | None = None
) -> tuple[str, list[str], bool]:
    """The report text for a period, the timesheet rows it cites, and whether it is incomplete. Raises SourceError when nothing could be read."""
    summary = reader.read(first_day, last_day, now=now or datetime.now(timezone.utc))
    text = render_timesheets(summary, working_days=config.working_days, non_working_dates=config.non_working_dates, expected_minutes=config.expected_minutes_per_day)
    return identify(config, text), sorted({f"excel:{e.entry_id}" for e in summary.entries}), bool(summary.problems)


def _run(
    config: ProjectConfig,
    reader: TimesheetReader,
    first_day: date,
    last_day: date,
    *,
    proposal_type: str,
    key_day: date,
    publisher: job.Publisher,
    db_path: str | Path,
    store: ProposalStore | None,
    allow_auto_approve: bool,
    now: datetime | None,
) -> job.JobResult:
    store = store or ProposalStore(db_path)
    try:
        content, refs, incomplete = build_timesheet_content(config, reader, first_day, last_day, now)
    except SourceError as exc:
        return job.JobResult(config.project_id, key_day.isoformat(), job.FAILED, f"could not read the timesheets, nothing was posted: {exc}")
    return job._propose_and_send(
        config,
        proposal_type=proposal_type,
        key=f"{config.project_id}:{key_day.isoformat()}:{proposal_type}",
        day_text=key_day.isoformat(),
        content=content,
        refs=refs,
        incomplete=incomplete,
        allow_auto_approve=allow_auto_approve,
        publisher=publisher,
        store=store,
        db_path=db_path,
        extra={"last_day": last_day.isoformat()},
    )


def run_timesheet_daily(
    config: ProjectConfig,
    reader: TimesheetReader,
    day: date,
    *,
    publisher: job.Publisher,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ProposalStore | None = None,
    allow_auto_approve: bool = True,
    now: datetime | None = None,
) -> job.JobResult:
    """What people recorded in their timesheets for one day."""
    if not is_working_day(day, config):
        return job.JobResult(config.project_id, day.isoformat(), job.SKIPPED_NON_WORKING_DAY, "not a working day for this report")
    return _run(config, reader, day, day, proposal_type=job.TIMESHEET_DAILY_TYPE, key_day=day, publisher=publisher, db_path=db_path, store=store, allow_auto_approve=allow_auto_approve, now=now)


def run_timesheet_weekly(
    config: ProjectConfig,
    reader: TimesheetReader,
    last_day: date,
    *,
    publisher: job.Publisher,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ProposalStore | None = None,
    allow_auto_approve: bool = True,
    now: datetime | None = None,
) -> job.JobResult:
    """What people recorded from the week's Monday through last_day."""
    first_day = week_start_for(last_day)
    return _run(config, reader, first_day, last_day, proposal_type=job.TIMESHEET_WEEKLY_TYPE, key_day=first_day, publisher=publisher, db_path=db_path, store=store, allow_auto_approve=allow_auto_approve, now=now)
