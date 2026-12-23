"""The scheduled jobs: read the records, build the report, propose it, and send it only once a person has approved.

Same shape as P1's daily digest job, so the approval gate, the audit log and the write guard are the existing ones, not new ones:
one proposal per project per day (or week), refreshed while it is still pending, and sent only through guarded_send.

Two rules specific to this agent:
  * A report is always proposed for a person to approve. A report that names who recorded nothing is about individuals, so
    auto-approval after the first one is off unless the project's config turns it on.
  * A source that cannot be read stops the job and posts nothing. It is never turned into "nobody recorded anything".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Protocol

from spine.approval.proposals import APPLIED, PENDING, REJECTED, ProposalStore
from spine.approval.kill_switch import HELD_BY_KILL_SWITCH
from spine.approval.write_guard import KillSwitchPressedError, WriteRefusedError, guarded_send
from spine.config.calendar import is_working_day

from p1.storage.db import DEFAULT_DB_PATH
from worklog.audit import write_audit
from worklog.config import ProjectConfig
from worklog.hours import breakdown_for_day, breakdown_for_week, dedupe, week_start_for
from worklog.identity import identify
from worklog.models import SourceProblem
from worklog.report import render_daily, render_weekly, source_refs
from worklog.sources.base import SourceError, WorkRecordSource, read_source

DAILY_TYPE = "worklog_daily_publish"
WEEKLY_TYPE = "worklog_weekly_publish"
ACTIVITY_DAILY_TYPE = "jira_activity_daily_publish"
ACTIVITY_WEEKLY_TYPE = "jira_activity_weekly_publish"
TIMESHEET_DAILY_TYPE = "timesheet_activity_daily_publish"
TIMESHEET_WEEKLY_TYPE = "timesheet_activity_weekly_publish"
AUTO_APPROVE_APPROVER_ID = "system:auto-approve"

PUBLISHED = "published"
AWAITING_APPROVAL = "awaiting_approval"
REJECTED_STATUS = "rejected"
ALREADY_PUBLISHED = "already_published"
SKIPPED_NON_WORKING_DAY = "skipped_non_working_day"
NOT_DUE = "not_due"  # a full cycle found the report's time has not come yet, and made nothing
FAILED = "failed"


class Publisher(Protocol):
    def post_channel_message(self, channel_id: str, content: str) -> object: ...


@dataclass(frozen=True)
class JobResult:
    project_id: str
    day: str
    status: str
    detail: str
    proposal_id: str | None = None
    incomplete: bool = False  # some records could not be read; the report says so and is never auto-approved


def _has_applied(store: ProposalStore, config: ProjectConfig, proposal_type: str) -> bool:
    return any(p.payload.get("project_id") == config.project_id for p in store.list_by_status(APPLIED) if p.type == proposal_type)


def _propose_and_send(
    config: ProjectConfig,
    *,
    proposal_type: str,
    key: str,
    day_text: str,
    content: str,
    refs: list[str],
    incomplete: bool,
    allow_auto_approve: bool,
    publisher: Publisher,
    store: ProposalStore,
    db_path: str | Path,
    extra: dict | None = None,
) -> JobResult:
    payload = {
        "project_id": config.project_id,
        "date": day_text,
        "target_channel": config.target_channel_id,
        "content": content,
        "incomplete": incomplete,
        **(extra or {}),
    }
    proposal = store.get_by_idempotency_key(key)
    if proposal is None:
        first_ever = not _has_applied(store, config, proposal_type)
        proposal = store.create(type=proposal_type, payload=payload, original_model_output=payload, source_refs=refs, idempotency_key=key)
        write_audit(
            db_path,
            actor="agent",
            action="proposal.created",
            entity_id=proposal.id,
            details={"type": proposal_type, "project": config.project_id, "date": day_text, "incomplete": incomplete, "records": len(refs)},
        )
        automatic = (not config.require_approval) or (config.auto_approve_after_first and not first_ever)
        if automatic and allow_auto_approve and not incomplete:
            proposal = store.approve(proposal.id, approver_id=AUTO_APPROVE_APPROVER_ID)
            write_audit(db_path, actor=AUTO_APPROVE_APPROVER_ID, action="proposal.approved", entity_id=proposal.id, details={"automatic": True})
    elif proposal.status == PENDING:
        proposal = store.refresh_payload(proposal.id, payload=payload, source_refs=refs)

    def send_fn() -> object:
        fresh = store.get(proposal.id)
        return publisher.post_channel_message(fresh.payload["target_channel"], fresh.payload["content"])

    try:
        guarded_send(proposal.id, action_type="channel_post", target=config.target_channel_id, send_fn=send_fn, store=store, db_path=db_path)
    except KillSwitchPressedError:
        # DEB's kill switch (PL-04): not sent, not failed and not done. The proposal is left as it is, so the report is made up
        # once the switch is released (at the next start of the worker, or by a run once).
        return JobResult(config.project_id, day_text, HELD_BY_KILL_SWITCH, "the kill switch is pressed: nothing was sent", proposal.id, incomplete)
    except WriteRefusedError:
        status = store.get(proposal.id).status
        if status == PENDING:
            return JobResult(config.project_id, day_text, AWAITING_APPROVAL, "awaiting human approval", proposal.id, incomplete)
        if status == REJECTED:
            return JobResult(config.project_id, day_text, REJECTED_STATUS, "this report was rejected", proposal.id, incomplete)
        if status == APPLIED:
            return JobResult(config.project_id, day_text, ALREADY_PUBLISHED, "already sent", proposal.id, incomplete)
        raise
    write_audit(db_path, actor="agent", action="proposal.sent", entity_id=proposal.id, details={"target": config.target_channel_id})
    return JobResult(config.project_id, day_text, PUBLISHED, "sent", proposal.id, incomplete)


def run_daily_report(
    config: ProjectConfig,
    source: WorkRecordSource,
    day: date,
    *,
    publisher: Publisher,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ProposalStore | None = None,
    allow_auto_approve: bool = True,
) -> JobResult:
    store = store or ProposalStore(db_path)
    if not is_working_day(day, config):
        return JobResult(config.project_id, day.isoformat(), SKIPPED_NON_WORKING_DAY, "not a working day for this project")
    try:
        result = read_source(source, config.project_id, day - timedelta(days=1), day + timedelta(days=1))
    except SourceError as exc:
        return JobResult(config.project_id, day.isoformat(), FAILED, f"could not read the records, nothing was posted: {exc}")
    entries = dedupe(result.entries)
    problems: list[SourceProblem] = list(result.problems)
    breakdown = breakdown_for_day(config, entries, day)
    shown = [e for p in breakdown.people for e in p.entries] + list(breakdown.unmatched)
    return _propose_and_send(
        config,
        proposal_type=DAILY_TYPE,
        key=f"{config.project_id}:{day.isoformat()}:worklog_daily_publish",
        day_text=day.isoformat(),
        content=identify(config, render_daily(config, breakdown, problems)),
        refs=source_refs(shown),
        incomplete=bool(problems),
        allow_auto_approve=allow_auto_approve,
        publisher=publisher,
        store=store,
        db_path=db_path,
    )


def run_weekly_report(
    config: ProjectConfig,
    source: WorkRecordSource,
    last_day: date,
    *,
    publisher: Publisher,
    db_path: str | Path = DEFAULT_DB_PATH,
    store: ProposalStore | None = None,
    allow_auto_approve: bool = True,
) -> JobResult:
    """The week from its Monday through last_day (normally the Friday)."""
    store = store or ProposalStore(db_path)
    first_day = week_start_for(last_day)
    try:
        result = read_source(source, config.project_id, first_day - timedelta(days=1), last_day + timedelta(days=1))
    except SourceError as exc:
        return JobResult(config.project_id, first_day.isoformat(), FAILED, f"could not read the records, nothing was posted: {exc}")
    entries = dedupe(result.entries)
    problems: list[SourceProblem] = list(result.problems)
    week = breakdown_for_week(config, entries, last_day)
    shown = [e for d in week.days for p in d.people for e in p.entries] + list(week.unmatched)
    return _propose_and_send(
        config,
        proposal_type=WEEKLY_TYPE,
        key=f"{config.project_id}:{first_day.isoformat()}:worklog_weekly_publish",
        day_text=first_day.isoformat(),
        content=identify(config, render_weekly(config, week, problems)),
        refs=source_refs(shown),
        incomplete=bool(problems),
        allow_auto_approve=allow_auto_approve,
        publisher=publisher,
        store=store,
        db_path=db_path,
    )
