"""The approval page for V2 work-record reports: read a report as it will be posted, then approve or reject it.

  uv run streamlit run app/worklog_approvals.py --server.port 8503

It calls the same functions as scripts/worklog_approve.py, so a decision made here and one made there are identical: the same checks, the same
write guard, the same audit trail. Nothing here has its own rules.

Safe by default: an approved report goes to a local file (shadow mode), and nothing is posted to Teams unless you choose Teams in the sidebar and
confirm it. This page is separate from P1's dashboard on purpose: that one is built for P1's proposals and sends through P1's Teams publisher.

Who is deciding is whatever name you type, as in P1's dashboard: it is recorded, but this is not a login. List `publish.approvers` in the project
file to limit who may decide.

Test seams (a Streamlit script cannot take arguments): WORKLOG_DB_PATH, WORKLOG_PROJECTS_DIR, WORKLOG_SHADOW_FILE, WORKLOG_APPROVER_ID.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import streamlit as st

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from worklog import approval, refresh
from worklog.audit import read_audit
from worklog.publishers import SHADOW, TEAMS, build_publisher
from worklog.secrets import EnvSecretProvider

DB_PATH = Path(os.environ.get("WORKLOG_DB_PATH", str(_REPO_ROOT / "data" / "worklog.db")))
PROJECTS_DIR = Path(os.environ.get("WORKLOG_PROJECTS_DIR", str(_REPO_ROOT / "config" / "projects")))
SHADOW_FILE = Path(os.environ.get("WORKLOG_SHADOW_FILE", str(_REPO_ROOT / "data" / "logs" / "worklog_shadow.log")))

VIEWS = {
    "Waiting for a decision": "pending",
    "Approved, not yet sent": "approved",
    "Sent": "applied",
    "Rejected": "rejected",
}
SHADOW_LABEL = "Shadow file (nothing is posted)"
TEAMS_LABEL = "Teams (posts for real)"

st.set_page_config(page_title="Work-record reports: approvals", layout="wide")
st.title("Work-record reports: approvals")

# ---- sidebar: who you are and where an approved report goes
st.sidebar.header("You")
approver = st.sidebar.text_input("Your name or email (recorded as the approver)", value=os.environ.get("WORKLOG_APPROVER_ID", ""), key="approver").strip()
st.sidebar.header("Where an approved report goes")
destination = st.sidebar.radio("Destination", [SHADOW_LABEL, TEAMS_LABEL], index=0, key="destination", label_visibility="collapsed")
teams_confirmed = True
if destination == TEAMS_LABEL:
    st.sidebar.warning("Approving will post the report to the project's Teams channel through the Power Automate flow.")
    teams_confirmed = st.sidebar.checkbox("Yes, post approved reports to Teams", value=False, key="confirm_teams")
    publisher_kind = TEAMS
else:
    st.sidebar.info(f"Approved reports are written to {SHADOW_FILE.name} on this machine. Nothing leaves it.")
    publisher_kind = SHADOW

st.sidebar.header("Jira activity reports")
reread_jira = st.sidebar.checkbox(
    "Re-read Jira when I approve (recommended)",
    value=True,
    key="reread_jira",
    help="Approving re-reads Jira. If anything changed since you read the report, nothing is sent: the report is updated and you approve it again. Untick to send it as it was prepared.",
)

if "flash" in st.session_state:
    kind, text = st.session_state.pop("flash")
    {"success": st.success, "warning": st.warning, "error": st.error}[kind](text)

if not DB_PATH.exists():
    st.info("No reports yet. Run the worker first (scripts/run_worklog_worker.py), so there is something to approve.")
    st.stop()


def _for_display(text: str) -> str:
    """The report's headings are sized for a channel post. In the preview they are shrunk to fit a card. The 'Exact text' tab is not changed."""
    lines = []
    for line in text.splitlines():
        if line.startswith("## "):
            lines.append("##### " + line[3:])
        elif line.startswith("# "):
            lines.append("#### " + line[2:])
        else:
            lines.append(line)
    return "\n".join(lines)


def _flash(result: approval.ActionResult) -> None:
    kind = {approval.SENT: "success", approval.REJECTED_OUTCOME: "warning", approval.REFRESHED: "warning"}.get(result.outcome, "error")
    st.session_state["flash"] = (kind, f"{result.proposal_id[:8]}: {result.outcome}: {result.detail}")


def _decide(action: str, proposal_id: str, project_id: str, reason: str | None) -> None:
    try:
        allowed = approval.allowed_approvers_for(PROJECTS_DIR, project_id)
        if action == "reject":
            result = approval.reject(proposal_id, approver_id=approver, db_path=DB_PATH, reason=reason or None, allowed_approvers=allowed)
        else:
            if publisher_kind == TEAMS:
                from dotenv import load_dotenv

                load_dotenv(_REPO_ROOT / ".env")  # only now, and only when posting for real: the Teams publisher needs the flow address
            publisher = build_publisher(publisher_kind, shadow_path=SHADOW_FILE)
            refresher = None
            if reread_jira:
                from dotenv import load_dotenv

                load_dotenv(_REPO_ROOT / ".env")  # the Jira sign-in, needed only to re-read Jira
                refresher = refresh.make_activity_refresher(PROJECTS_DIR, EnvSecretProvider(), base_dir=_REPO_ROOT)
            result = approval.approve_and_send(proposal_id, approver_id=approver, publisher=publisher, db_path=DB_PATH, allowed_approvers=allowed, refresher=refresher)
    except approval.ApprovalError as exc:
        st.session_state["flash"] = ("error", f"{proposal_id[:8]}: {exc}")
    except (RuntimeError, ValueError) as exc:  # the Teams publisher cannot be built, for example the flow address is not set
        st.session_state["flash"] = ("error", f"{proposal_id[:8]}: could not set up the publisher: {exc}")
    else:
        _flash(result)
    st.rerun()


view = st.radio("Show", list(VIEWS), horizontal=True, key="view")
status = VIEWS[view]
reports = approval.list_reports(DB_PATH, status=status)
if not reports:
    st.info(f"No reports in '{view}'.")

for report in reports:
    proposal = approval.resolve(DB_PATH, report.proposal_id)
    with st.container(border=True):
        st.subheader(f"{report.project_id}: {report.kind} report for {report.day}")
        created = report.created_at.split(".")[0].replace("T", " ")
        st.caption(f"id {report.proposal_id[:8]} · created {created} UTC · status {report.status} · would post to {proposal.payload.get('target_channel')}")
        if report.incomplete:
            st.warning("Incomplete: some records could not be read and are not counted. The report lists them at the end.")
        preview, exact, trail = st.tabs(["Report", "Exact text to post", "Audit trail"])
        with preview:
            st.markdown(_for_display(proposal.payload["content"]))
        with exact:
            st.text(proposal.payload["content"])
        with trail:
            rows = read_audit(DB_PATH, report.proposal_id)
            if not rows:
                st.caption("Nothing recorded yet.")
            for row in rows:
                detail = ", ".join(f"{k}={v}" for k, v in row["details"].items() if v not in (None, "", False))
                st.write(f"`{row['created_at']}` · **{row['actor']}** · {row['action']}" + (f" ({detail})" if detail else ""))

        if status in ("pending", "approved"):
            reason = st.text_input("Reason (kept in the audit trail if you reject)", key=f"reason_{report.proposal_id}") if status == "pending" else ""
            blocked = destination == TEAMS_LABEL and not teams_confirmed
            if not approver:
                st.caption("Type your name in the sidebar to decide.")
            left, right = st.columns(2)
            label = "Approve and send" if status == "pending" else "Retry sending"
            if left.button(label, key=f"approve_{report.proposal_id}", type="primary", disabled=blocked):
                _decide("approve", report.proposal_id, report.project_id, None)
            if status == "pending" and right.button("Reject", key=f"reject_{report.proposal_id}"):  # rejecting posts nothing, so it is never blocked
                _decide("reject", report.proposal_id, report.project_id, reason)
