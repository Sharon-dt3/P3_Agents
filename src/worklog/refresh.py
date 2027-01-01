"""Re-reading Jira when a Jira activity report is approved, so the report that goes out is the latest, and never one the approver has not seen.

The rule that makes it safe: approving does not post a text the approver has not read. On approval the report is read again from Jira.
  * If nothing but the "read at" time changed, the fresh report is the one that is sent.
  * If anything else changed, nothing is sent. The waiting report is replaced by the fresh one, and the approver reads it and approves again.
  * If Jira cannot be read, nothing is sent and the report stays waiting. The approver can choose to send the version prepared earlier instead.

Only reports still waiting for a decision are refreshed. An approved report that failed to send is retried exactly as it was approved.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from spine.approval.proposals import Proposal

from worklog import activity_job, timesheet_job
from worklog.activity_seen import SeenItems
from worklog.audit import scrub
from worklog.config import AZURE_DEVOPS_ACTIVITY, ConfigError, ProjectConfig
from worklog.hours import week_start_for
from worklog.job import (
    ACTIVITY_DAILY_TYPE,
    ACTIVITY_WEEKLY_TYPE,
    TIMESHEET_DAILY_TYPE,
    TIMESHEET_WEEKLY_TYPE,
)
from worklog.secrets import MissingSecretError, SecretProvider
from worklog.sources import SourceError, TemplateError
from worklog.wiring import build_sources, load_projects

READ_AT = re.compile(r"^Read .+ at \d{2}:\d{2} \([^)]+\)")  # the header line that says when the source was read ("Read from host at 17:30 (Asia/Colombo)"); it changes every time


class RefreshError(Exception):
    """Jira could not be re-read. The message says why, with no address or secret in it."""


@dataclass(frozen=True)
class Refresh:
    changed: bool  # anything other than the "read at" time differs from what was prepared
    content: str
    refs: list[str]
    incomplete: bool | None = None  # for a report that can be incomplete (timesheets): whether the fresh read is


def _substance(text: str) -> list[str]:
    return [line for line in text.splitlines() if not READ_AT.match(line)]


def same_substance(prepared: str, fresh: str) -> bool:
    """True when two reports differ at most in the line saying when Jira was read."""
    return _substance(prepared) == _substance(fresh)


def _period(proposal: Proposal) -> tuple[date, date]:
    first = date.fromisoformat(str(proposal.payload["date"]))
    if proposal.type in (ACTIVITY_DAILY_TYPE, TIMESHEET_DAILY_TYPE):
        return first, first
    last = proposal.payload.get("last_day")
    return (week_start_for(first), date.fromisoformat(str(last)) if last else first + timedelta(days=4))


ReaderFactory = Callable[[ProjectConfig, SecretProvider], object]
ACTIVITY_TYPES = (ACTIVITY_DAILY_TYPE, ACTIVITY_WEEKLY_TYPE)
TIMESHEET_TYPES = (TIMESHEET_DAILY_TYPE, TIMESHEET_WEEKLY_TYPE)


def make_activity_refresher(
    projects_dir: str | Path,
    secrets: SecretProvider,
    *,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    reader_factory: ReaderFactory | None = None,
    base_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> Callable[[Proposal], Refresh | None]:
    """A function to hand to approve_and_send. It returns None for anything that is not a Jira activity or timesheet activity report. `base_dir` is where a timesheet
    report's layout file and local folder are found (the repository's root)."""
    base = Path(base_dir) if base_dir else Path.cwd()

    def default_factory(config: ProjectConfig, secrets: SecretProvider) -> object:
        return build_sources(config, secrets, base_dir=base)

    def refresher(proposal: Proposal) -> Refresh | None:
        if proposal.type not in (*ACTIVITY_TYPES, *TIMESHEET_TYPES):
            return None
        project_id = str(proposal.payload.get("project_id", ""))
        loaded = load_projects(projects_dir)
        config = next((c for c in loaded.projects if c.project_id == project_id), None)
        if config is None or (proposal.type in ACTIVITY_TYPES and (config.azure_devops if config.report == AZURE_DEVOPS_ACTIVITY else config.jira) is None):
            raise RefreshError(f"the settings for {project_id or 'this report'} cannot be found in {Path(projects_dir).name}, so it cannot be re-read")
        try:
            reader = (reader_factory or default_factory)(config, secrets)
            first, last = _period(proposal)
            if proposal.type in TIMESHEET_TYPES:
                content, refs, incomplete = timesheet_job.build_timesheet_content(config, reader, first, last, now_fn())  # type: ignore[arg-type]
            else:
                seen = SeenItems(db_path, project_id) if db_path else None
                content, refs, incomplete = activity_job.build_activity_content(config, reader, first, last, now_fn(), seen=seen)  # type: ignore[arg-type]
        except MissingSecretError as exc:
            raise RefreshError(str(exc)) from None
        except SourceError as exc:
            raise RefreshError(scrub(str(exc))) from None
        except (ConfigError, TemplateError, ValueError, KeyError) as exc:
            raise RefreshError(scrub(f"{type(exc).__name__}: {exc}")) from None
        return Refresh(changed=not same_substance(str(proposal.payload.get("content", "")), content), content=content, refs=refs, incomplete=incomplete)

    return refresher
