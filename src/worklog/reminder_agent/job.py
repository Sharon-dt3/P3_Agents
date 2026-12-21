"""When the reminder agent runs: for a Jira or Azure DevOps activity project, a short while after its daily report time, on the same days, for the same day the report covers.

Opt-in (WORKLOG_REMINDER_AGENT=1). Only projects whose report is jira_activity or azure_devops_activity are given the job: both are read into the same activity summary. Nothing here posts or proposes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from spine.scheduling.scheduler import ScheduleSpec, add_scheduled_jobs

from worklog.config import AZURE_DEVOPS_ACTIVITY, JIRA_ACTIVITY, ProjectConfig
from worklog.reminder_agent.agent import enabled, run_reminder_agent
from worklog.runner_calendar import clock, fire_days

logger = logging.getLogger(__name__)

ACTIVITY_REPORTS = (JIRA_ACTIVITY, AZURE_DEVOPS_ACTIVITY)
AFTER_REPORT_MINUTES = 20  # after the day's report, so a person sees the report first
JOB_ID = "worklog_reminders"


def job_id(project_id: str) -> str:
    return f"{JOB_ID}:{project_id}"


def run_time(config: ProjectConfig):
    shifted = datetime.combine(date(2000, 1, 1), clock(config.daily_report_time)) + timedelta(minutes=AFTER_REPORT_MINUTES)
    return shifted.time().replace(second=0, microsecond=0)


def _gateway():
    from p1.llm.gateway import LLMGateway

    return LLMGateway()


def fire(config: ProjectConfig, reader, *, db_path: str | Path, now_fn: Callable[[], datetime], gateway_factory: Callable[[], object] = _gateway) -> str:
    """What the scheduler calls at the project's time: the day the report covers, in the project's own timezone. Never raises."""
    now = now_fn()
    today = now.astimezone(ZoneInfo(config.timezone)).date()
    day = today - timedelta(days=config.day_offset)
    try:
        done = run_reminder_agent(config, reader, day, gateway=gateway_factory(), db_path=db_path, now=now)
    except Exception as exc:  # noqa: BLE001 - tried again tomorrow
        logger.warning("reminder agent job failed for %s: %s: %s", config.project_id, type(exc).__name__, exc)
        return f"failed: {type(exc).__name__}"
    return f"{len(done)} person-day(s) judged, none acted on"


def add_reminder_jobs(
    scheduler: BackgroundScheduler, runtimes, *, db_path: str | Path, now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    gateway_factory: Callable[[], object] = _gateway,
) -> list[str]:
    """Add one job per Jira or Azure DevOps activity project that can start. Returns the project ids it added for (none unless switched on)."""
    if not enabled():
        return []
    chosen = [rt for rt in runtimes if rt.config.report in ACTIVITY_REPORTS and rt.source is not None]
    by_id = {rt.config.project_id: rt for rt in chosen}
    add_scheduled_jobs(
        scheduler, [rt.config for rt in chosen],
        lambda c: ScheduleSpec(job_id(c.project_id), c.timezone, fire_days(c), [], run_time(c)),
        lambda project_id: fire(by_id[project_id].config, by_id[project_id].source, db_path=db_path, now_fn=now_fn, gateway_factory=gateway_factory),
        lambda c: {"project_id": c.project_id},
    )
    return sorted(by_id)
