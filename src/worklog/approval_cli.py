"""The command behind scripts/worklog_approve.py: list, show, approve and reject V2 reports.

  list                      the reports waiting for a person (add --status approved|applied|rejected to see others)
  show ID                   one report in full, with its audit trail
  approve ID --as WHO       approve it and send it (to a file in shadow mode, to Teams with --publisher teams).
                            A Jira activity report is re-read from Jira first; if Jira changed since you read it, nothing is sent and you approve the
                            updated report again. --no-refresh sends the version as it was prepared.
  reject ID --as WHO        reject it; it will never be sent. --reason is kept in the audit trail.

WHO is whatever you declare, as in P1's dashboard. If the project's file lists approvers, only they are accepted. ID can be the first few characters.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from pathlib import Path

from worklog import approval
from worklog.audit import read_audit
from worklog.publishers import SHADOW, TEAMS, build_publisher, teams_of
from worklog.refresh import make_activity_refresher
from worklog.secrets import EnvSecretProvider
from worklog.wiring import load_projects


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="List, read, approve and reject work-record reports.")
    parser.add_argument("--db", default="data/worklog.db")
    parser.add_argument("--projects-dir", default="config/projects")
    parser.add_argument("--as", dest="approver", default=None, help="who you are (or set WORKLOG_APPROVER_ID)")
    parser.add_argument("--publisher", choices=[SHADOW, TEAMS], default=SHADOW, help="shadow writes to a file; teams posts through P1's Teams publisher")
    parser.add_argument("--shadow-file", default="data/logs/worklog_shadow.log")
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--status", choices=["pending", "approved", "applied", "rejected"], default="pending")
    show = sub.add_parser("show")
    show.add_argument("proposal_id")
    ok = sub.add_parser("approve")
    ok.add_argument("proposal_id")
    ok.add_argument("--no-refresh", action="store_true", help="send a Jira activity report as it was prepared, without re-reading Jira first")
    settings = sub.add_parser("settings", help="who may approve a project's reports, and whether --as is accepted; reads only")
    settings.add_argument("--project", required=True)
    no = sub.add_parser("reject")
    no.add_argument("proposal_id")
    no.add_argument("--reason", default=None)
    return parser


def main(argv: list[str] | None = None, *, base_dir: str | Path | None = None, print_fn: Callable[[str], None] = print) -> int:
    args = build_parser().parse_args(argv)
    base = Path(base_dir) if base_dir else Path.cwd()
    db_path = base / args.db
    if args.command == "settings":
        return _settings(args, base, print_fn)
    if not db_path.exists():
        print_fn(f"No database at {db_path}. Run the worker first so there is something to approve.")
        return 2
    approver = (args.approver or os.environ.get("WORKLOG_APPROVER_ID", "")).strip()

    try:
        if args.command == "list":
            rows = approval.list_reports(db_path, status=args.status)
            if not rows:
                print_fn(f"No {args.status} reports.")
                return 0
            for r in rows:
                note = "  (incomplete: some records could not be read)" if r.incomplete else ""
                print_fn(f"{r.proposal_id[:8]}  {r.project_id}  {r.kind} {r.day}  {r.status}{note}")
            return 0

        proposal = approval.resolve(db_path, args.proposal_id)
        project_id = str(proposal.payload.get("project_id", ""))

        if args.command == "show":
            print_fn(f"id: {proposal.id}\nproject: {project_id}\nkind: {'daily' if proposal.type == 'worklog_daily_publish' else 'weekly'}  day: {proposal.payload.get('date')}")
            print_fn(f"status: {proposal.status}" + ("  (incomplete: some records could not be read)" if proposal.payload.get("incomplete") else ""))
            print_fn(f"would post to: {proposal.payload.get('target_channel')}\ncites {len(proposal.source_refs)} record(s)\n")
            print_fn(proposal.payload["content"])
            print_fn("--- audit trail")
            for row in read_audit(db_path, proposal.id):
                detail = ", ".join(f"{k}={v}" for k, v in row["details"].items() if v not in (None, "", False))
                print_fn(f"{row['created_at']}  {row['actor']}  {row['action']}" + (f"  ({detail})" if detail else ""))
            return 0

        allowed = approval.allowed_approvers_for(base / args.projects_dir, project_id)
        if args.command == "approve":
            try:
                teams = teams_of(load_projects(base / args.projects_dir).projects)
                publisher = build_publisher(args.publisher, shadow_path=base / args.shadow_file, **({"teams": teams} if teams else {}))
            except (RuntimeError, ValueError) as exc:
                print_fn(f"could not set up the publisher: {exc}")
                return 2
            refresher = None if args.no_refresh else make_activity_refresher(base / args.projects_dir, EnvSecretProvider(), base_dir=base, db_path=db_path)
            result = approval.approve_and_send(proposal.id, approver_id=approver, publisher=publisher, db_path=db_path, allowed_approvers=allowed, refresher=refresher)
        else:
            result = approval.reject(proposal.id, approver_id=approver, db_path=db_path, reason=args.reason, allowed_approvers=allowed)
        print_fn(f"{result.outcome}: {result.detail}")
        return 0 if result.outcome in (approval.SENT, approval.REJECTED_OUTCOME) else 1
    except approval.ApprovalError as exc:
        print_fn(str(exc))
        return 2


def _settings(args: argparse.Namespace, base: Path, print_fn: Callable[[str], None]) -> int:
    approver = (args.approver or os.environ.get("WORKLOG_APPROVER_ID", "")).strip()
    try:
        allowed = approval.allowed_approvers_for(base / args.projects_dir, args.project)
    except approval.ApprovalError as exc:
        print_fn(str(exc))
        return 2
    for line in approval.describe_approvers(approver, allowed):
        print_fn(line)
    return 0
