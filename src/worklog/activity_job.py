"""The scheduled Jira activity reports: read Jira, write the summary, propose it, and send it only once a person has approved.

Same gate as the work-record reports (job._propose_and_send): one proposal per report per day or week, refreshed while it is still waiting, sent only
through guarded_send. A tracker (Jira, Azure DevOps) that cannot be read stops the job and posts nothing; it is never turned into "nothing happened".
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

from spine.approval.proposals import ProposalStore
from spine.config.calendar import is_working_day

from p1.storage.db import DEFAULT_DB_PATH
from worklog import job
from worklog.activity_seen import SeenItems
from worklog.azure_devops_activity import AZURE_DEVOPS, AzureDevOpsActivityReader
from worklog.config import AZURE_DEVOPS_ACTIVITY, JIRA_ACTIVITY, ProjectConfig
from worklog.hours import week_start_for
from worklog.identity import identify
from worklog.jira_activity import JIRA, JiraActivityReader, items_by_project, mark_removed, render_activity
from worklog.sources.base import SourceError

ActivityReader = JiraActivityReader | AzureDevOpsActivityReader


def tracker_name(config: ProjectConfig) -> str:
    return AZURE_DEVOPS.tracker if config.report == AZURE_DEVOPS_ACTIVITY else JIRA.tracker


def build_activity_content(config: ProjectConfig, reader: ActivityReader, first_day: date, last_day: date, now: datetime | None = None, *, seen: SeenItems | None = None) -> tuple[str, list[str], bool]:
    """The report text for a period, the Jira issues or Azure DevOps work items it cites, and whether it is incomplete (something could not be read or counted).
    Raises SourceError when the system cannot be read. Used by the schedule and by the refresh at approval."""
    only = tuple(config.jira.project_keys) if config.jira and config.report == JIRA_ACTIVITY else ()
    summary = reader.read(first_day, last_day, now=now or datetime.now(timezone.utc), only=only)
    if seen is not None:
        mark_removed(summary, *seen.compare(items_by_project(summary), first_day))
    prefix = "jira" if config.report == JIRA_ACTIVITY else "azure_devops"
    refs = sorted({f"{prefix}:{issue}" for project in summary.projects for issue in project.touched})
    text = render_activity(summary, working_days=config.working_days, non_working_dates=config.non_working_dates, expected_minutes=config.expected_minutes_per_day)
    return identify(config, text), refs, bool(summary.problems)


def _run(
    config: ProjectConfig,
    reader: ActivityReader,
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
    seen = SeenItems(db_path, config.project_id)
    try:
        content, refs, incomplete = build_activity_content(config, reader, first_day, last_day, now, seen=seen)
    except SourceError as exc:
        return job.JobResult(config.project_id, key_day.isoformat(), job.FAILED, f"could not read {tracker_name(config)}, nothing was posted: {exc}")
    result = job._propose_and_send(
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
        extra={"last_day": last_day.isoformat()},  # a refresh at approval must read the same period
    )
    if result.status in (job.PUBLISHED, job.AWAITING_APPROVAL, job.ALREADY_PUBLISHED):
        seen.keep(last_day)
    return result


def run_activity_daily(
    config: ProjectConfig,
    reader: ActivityReader,
    day: date,
    *,
    publisher: job.Publisher,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ProposalStore | None = None,
    allow_auto_approve: bool = True,
    now: datetime | None = None,
) -> job.JobResult:
    """What happened in Jira on one day."""
    if not is_working_day(day, config):
        return job.JobResult(config.project_id, day.isoformat(), job.SKIPPED_NON_WORKING_DAY, "not a working day for this report")
    return _run(config, reader, day, day, proposal_type=job.ACTIVITY_DAILY_TYPE, key_day=day, publisher=publisher, db_path=db_path, store=store, allow_auto_approve=allow_auto_approve, now=now)


def run_activity_weekly(
    config: ProjectConfig,
    reader: ActivityReader,
    last_day: date,
    *,
    publisher: job.Publisher,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ProposalStore | None = None,
    allow_auto_approve: bool = True,
    now: datetime | None = None,
) -> job.JobResult:
    """What happened in Jira from the week's Monday through last_day."""
    first_day = week_start_for(last_day)
    return _run(config, reader, first_day, last_day, proposal_type=job.ACTIVITY_WEEKLY_TYPE, key_day=first_day, publisher=publisher, db_path=db_path, store=store, allow_auto_approve=allow_auto_approve, now=now)
