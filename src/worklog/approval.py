"""Listing, reading, approving and rejecting V2 reports. Every decision is recorded, and an approved report is sent through the write guard.

This is separate from P1's approval command on purpose: that one is built for P1's own proposal types and sends through P1's Teams publisher.
This one only touches worklog reports, sends only through the publisher it is given (shadow unless asked), and refuses anything else.

Rules:
  * A report is approved or rejected by a named person. If the project's file lists approvers, only they may decide.
  * Approving sends at once, through guarded_send, so the same gate and write log apply as anywhere else. An approved report whose send failed
    stays approved, and approving it again retries the send. A report is never sent twice.
  * A rejected report is never sent. The reason, if given, is kept in the audit trail.
  * Audit rows never carry report text or a web address.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from spine.approval.proposals import (
    APPLIED,
    APPROVED,
    PENDING,
    REJECTED,
    IllegalTransitionError,
    Proposal,
    ProposalNotFoundError,
    ProposalStore,
)
from spine.approval.kill_switch import kill_switch_pressed
from spine.approval.write_guard import WriteRefusedError, guarded_send

from worklog.audit import scrub, write_audit
from worklog.config import normalise_identity
from worklog.job import (
    ACTIVITY_DAILY_TYPE,
    ACTIVITY_WEEKLY_TYPE,
    DAILY_TYPE,
    TIMESHEET_DAILY_TYPE,
    TIMESHEET_WEEKLY_TYPE,
    WEEKLY_TYPE,
)
from worklog.wiring import load_projects

REPORT_TYPES = (DAILY_TYPE, WEEKLY_TYPE, ACTIVITY_DAILY_TYPE, ACTIVITY_WEEKLY_TYPE, TIMESHEET_DAILY_TYPE, TIMESHEET_WEEKLY_TYPE)
SENT = "sent"
REJECTED_OUTCOME = "rejected"
REFUSED = "refused"
KILL_SWITCH_ON = "The kill switch is on, so nothing was approved or sent. Approve it again once the switch is released."
SEND_FAILED = "send_failed"
REFRESHED = "refreshed"  # Jira changed since the report was prepared: nothing was sent, the report was updated, and it needs approving again
REFRESH_FAILED = "refresh_failed"  # Jira could not be re-read: nothing was sent


class ApprovalError(Exception):
    """The request cannot be understood or is not allowed. The message says why."""


class Publisher(Protocol):
    def post_channel_message(self, channel_id: str, content: str) -> object: ...


@dataclass(frozen=True)
class ActionResult:
    proposal_id: str
    outcome: str
    detail: str


@dataclass(frozen=True)
class ReportSummary:
    proposal_id: str
    project_id: str
    kind: str  # daily | weekly
    day: str
    status: str
    incomplete: bool
    created_at: str


def _summary(p: Proposal) -> ReportSummary:
    return ReportSummary(
        p.id,
        str(p.payload.get("project_id", "")),
        "daily" if p.type in (DAILY_TYPE, ACTIVITY_DAILY_TYPE, TIMESHEET_DAILY_TYPE) else "weekly",
        str(p.payload.get("date", "")),
        p.status,
        bool(p.payload.get("incomplete", False)),
        p.created_at,
    )


def list_reports(db_path: str | Path, *, status: str = PENDING) -> list[ReportSummary]:
    store = ProposalStore(db_path)
    return sorted((_summary(p) for p in store.list_by_status(status) if p.type in REPORT_TYPES), key=lambda s: (s.created_at, s.proposal_id))


def resolve(db_path: str | Path, text: str) -> Proposal:
    """The report named by a full id or by the start of one."""
    store = ProposalStore(db_path)
    wanted = text.strip().lower()
    if not wanted:
        raise ApprovalError("give the id of a report (see the list command)")
    candidates = [p for status in (PENDING, APPROVED, APPLIED, REJECTED) for p in store.list_by_status(status) if p.id.lower().startswith(wanted)]
    if not candidates:
        raise ApprovalError(f"no report with id {text!r}")
    exact = [p for p in candidates if p.id.lower() == wanted]
    if len(candidates) > 1 and not exact:
        raise ApprovalError(f"{text!r} matches {len(candidates)} reports; give more of the id")
    proposal = (exact or candidates)[0]
    if proposal.type not in REPORT_TYPES:
        raise ApprovalError(f"{proposal.id[:8]} is not a work-record report (it is a {proposal.type}); this command only handles reports")
    return proposal


def check_approver(approver_id: str, allowed: tuple[str, ...]) -> None:
    if not approver_id.strip():
        raise ApprovalError("say who you are (the --as option, or WORKLOG_APPROVER_ID)")
    if allowed and normalise_identity(approver_id) not in {normalise_identity(a) for a in allowed}:
        raise ApprovalError(f"{approver_id!r} is not one of this project's approvers")


def describe_approvers(approver_id: str, allowed: tuple[str, ...]) -> list[str]:
    """What a person should know before deciding: who may, and whether this name is accepted. The
    approvers themselves are not named."""
    who = "anyone who names themselves" if not allowed else f"{len(allowed)} named on the project's list"
    try:
        check_approver(approver_id, allowed)
    except ApprovalError:
        accepted = "NO, approving or rejecting would be refused"
    else:
        accepted = "yes"
    return [f"approvers: {who}", f"you are accepted as an approver: {accepted}"]


def allowed_approvers_for(projects_dir: str | Path, project_id: str) -> tuple[str, ...]:
    """The project's approvers. Fails closed: a report whose project file cannot be found cannot be decided."""
    for config in load_projects(projects_dir).projects:
        if config.project_id == project_id:
            return config.approvers
    raise ApprovalError(f"cannot check who may decide reports for project {project_id!r}: its project file was not found or could not be read")


def _send(proposal: Proposal, *, approver_id: str, publisher: Publisher, store: ProposalStore, db_path: str | Path) -> ActionResult:
    def send_fn() -> object:
        fresh = store.get(proposal.id)
        return publisher.post_channel_message(fresh.payload["target_channel"], fresh.payload["content"])

    target = str(proposal.payload["target_channel"])
    try:
        guarded_send(proposal.id, action_type="channel_post", target=target, send_fn=send_fn, store=store, db_path=db_path)
    except WriteRefusedError as exc:
        return ActionResult(proposal.id, REFUSED, scrub(str(exc)))
    except Exception as exc:  # noqa: BLE001 -- guarded_send has logged the failure; the person is told it is approved but not sent, and can retry
        write_audit(db_path, actor="agent", action="proposal.send_failed", entity_id=proposal.id, details={"error": f"{type(exc).__name__}: {exc}"})
        return ActionResult(proposal.id, SEND_FAILED, f"approved, but sending failed ({type(exc).__name__}); approve it again to retry")
    write_audit(db_path, actor=approver_id, action="proposal.sent", entity_id=proposal.id, details={"target": target})
    return ActionResult(proposal.id, SENT, f"sent to {target}")


def approve_and_send(
    proposal_id: str,
    *,
    approver_id: str,
    publisher: Publisher,
    db_path: str | Path,
    allowed_approvers: tuple[str, ...] = (),
    refresher: Callable[[Proposal], object | None] | None = None,
) -> ActionResult:
    """Approve a waiting report and send it. With a refresher (see worklog.refresh), a Jira activity report is re-read first and is sent only if what
    the approver was shown is still what Jira says; otherwise it is updated on screen and needs approving again."""
    check_approver(approver_id, allowed_approvers)
    proposal = resolve(db_path, proposal_id)
    store = ProposalStore(db_path)
    if proposal.status == APPLIED:
        return ActionResult(proposal.id, REFUSED, "this report was already sent")
    if proposal.status == REJECTED:
        return ActionResult(proposal.id, REFUSED, "this report was rejected and cannot be sent")
    # DEB's kill switch (PL-04): before anything is decided or re-read, so the report is left exactly as it was.
    if kill_switch_pressed():
        return ActionResult(proposal.id, REFUSED, KILL_SWITCH_ON)
    if proposal.status == PENDING and refresher is not None:
        outcome = _refresh(proposal, refresher, store, db_path, approver_id)
        if isinstance(outcome, ActionResult):
            return outcome
        proposal = outcome
    if proposal.status == PENDING:
        try:
            store.approve(proposal.id, approver_id=approver_id)
        except IllegalTransitionError as exc:
            return ActionResult(proposal.id, REFUSED, scrub(str(exc)))
        write_audit(db_path, actor=approver_id, action="proposal.approved", entity_id=proposal.id, details={"type": proposal.type, "project": proposal.payload.get("project_id")})
        proposal = store.get(proposal.id)
    return _send(proposal, approver_id=approver_id, publisher=publisher, store=store, db_path=db_path)


def _refresh(proposal: Proposal, refresher: Callable[[Proposal], object | None], store: ProposalStore, db_path: str | Path, approver_id: str) -> Proposal | ActionResult:
    """Re-read what the report is made from. Returns the proposal to carry on approving, or the result that ends this attempt without sending."""
    from worklog.refresh import RefreshError

    try:
        fresh = refresher(proposal)
    except RefreshError as exc:
        write_audit(db_path, actor="agent", action="proposal.refresh_failed", entity_id=proposal.id, details={"error": str(exc)})
        return ActionResult(proposal.id, REFRESH_FAILED, f"could not re-read Jira, so nothing was sent: {scrub(str(exc))}. Try again, or send the version prepared earlier.")
    if fresh is None:
        return proposal
    payload = {**proposal.payload, "content": fresh.content}
    if fresh.incomplete is not None:
        payload["incomplete"] = fresh.incomplete
    try:
        store.refresh_payload(proposal.id, payload=payload, source_refs=fresh.refs)
    except IllegalTransitionError:
        # Someone else got there first while the source was being read: the worker sent it, another screen approved it, or the button was pressed twice.
        # Say so and send nothing, rather than letting the page crash.
        status = store.get(proposal.id).status
        if status == APPLIED:
            return ActionResult(proposal.id, REFUSED, "this report was already sent while you were reading it, so nothing more was sent")
        if status == REJECTED:
            return ActionResult(proposal.id, REFUSED, "this report was rejected while you were reading it, so nothing was sent")
        return ActionResult(proposal.id, REFUSED, f"this report is now {status}, so it was not refreshed or sent")
    write_audit(db_path, actor=approver_id, action="proposal.refreshed", entity_id=proposal.id, details={"changed": fresh.changed})
    if fresh.changed:
        return ActionResult(proposal.id, REFRESHED, "Jira changed since this report was prepared. It has been updated; read it and approve again to send it.")
    return store.get(proposal.id)


def reject(
    proposal_id: str,
    *,
    approver_id: str,
    db_path: str | Path,
    reason: str | None = None,
    allowed_approvers: tuple[str, ...] = (),
) -> ActionResult:
    check_approver(approver_id, allowed_approvers)
    proposal = resolve(db_path, proposal_id)
    if proposal.status != PENDING:
        return ActionResult(proposal.id, REFUSED, f"this report is already {proposal.status} and cannot be rejected")
    try:
        ProposalStore(db_path).reject(proposal.id, approver_id=approver_id)
    except IllegalTransitionError as exc:
        return ActionResult(proposal.id, REFUSED, scrub(str(exc)))
    write_audit(db_path, actor=approver_id, action="proposal.rejected", entity_id=proposal.id, details={"reason": reason or None})
    return ActionResult(proposal.id, REJECTED_OUTCOME, "rejected; it will not be sent")


__all__ = [
    "REFRESHED",
    "REFRESH_FAILED",
    "ActionResult",
    "ApprovalError",
    "ProposalNotFoundError",
    "ReportSummary",
    "allowed_approvers_for",
    "describe_approvers",
    "approve_and_send",
    "check_approver",
    "list_reports",
    "reject",
    "resolve",
]
