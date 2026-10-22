from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from spine.approval.proposals import ProposalStore
from streamlit.testing.v1 import AppTest

from p1.storage.db import init_db
from worklog import job
from worklog.audit import read_audit
from worklog.config import parse_project_config
from worklog.testing import MON, RecordingPublisher, make_entry, project_data

APP = str(Path(__file__).resolve().parents[2] / "app" / "worklog_approvals.py")
SHADOW = "Shadow file (nothing is posted)"
TEAMS = "Teams (posts for real)"


class FixedSource:
    name = "mock"

    def __init__(self, entries=None):
        self.entries = entries if entries is not None else [make_entry()]

    def fetch(self, project_id, first_day, last_day):
        return [e for e in self.entries if first_day <= e.work_date <= last_day]


class StubbornSource:
    """One readable entry and one the report must list as unreadable."""

    name = "mock"

    def read(self, project_id, first_day, last_day):
        from worklog.models import SourceProblem
        from worklog.sources import SourceResult

        return SourceResult([make_entry()], [SourceProblem("excel", "x.xlsx, sheet S, row 4", "the date '13/10' has no year")])


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "projects").mkdir()
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "worklog.db"
    monkeypatch.setenv("WORKLOG_DB_PATH", str(db))
    monkeypatch.setenv("WORKLOG_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("WORKLOG_SHADOW_FILE", str(tmp_path / "shadow.log"))
    monkeypatch.delenv("WORKLOG_APPROVER_ID", raising=False)
    return tmp_path


def write_project(env, approvers=None, **extra):
    publish = {"target_channel_id": "summary-channel"}
    if approvers is not None:
        publish["approvers"] = approvers
    (env / "projects" / "p.yaml").write_text(yaml.safe_dump(project_data(publish=publish, **extra)), encoding="utf-8")
    return parse_project_config(project_data(publish=publish, **extra))


def make_report(env, source=None, approvers=None, day=MON):
    config = write_project(env, approvers)
    db = env / "data" / "worklog.db"
    init_db(db)
    return job.run_daily_report(config, source or FixedSource(), day, publisher=RecordingPublisher(), db_path=db).proposal_id


def start():
    return AppTest.from_file(APP, default_timeout=15).run()


def messages(at):
    return [e.value for e in at.success] + [e.value for e in at.warning] + [e.value for e in at.error] + [e.value for e in at.info]


def test_with_no_database_the_page_says_what_to_do_first(env):
    at = start()
    assert not at.exception
    assert any("Run the worker first" in m for m in messages(at))


def test_a_waiting_report_is_shown_in_full_with_its_destination(env):
    pid = make_report(env)
    at = start()
    assert not at.exception
    assert any("sample" not in s.value and "p: daily report for 2026-10-12" in s.value for s in at.subheader)
    assert any("would post to summary-channel" in c.value for c in at.caption)
    assert any("- **Ann**: 8h of 8h" in m.value for m in at.markdown)
    assert any("- **Ann**: 8h of 8h" in t.value for t in at.text)
    assert at.button(key=f"approve_{pid}").label == "Approve and send"


def test_shadow_is_the_default_and_the_sidebar_says_nothing_is_posted(env):
    make_report(env)
    at = start()
    assert at.sidebar.radio(key="destination").value == SHADOW
    assert any("Nothing leaves it" in i.value for i in at.sidebar.info)


def test_deciding_without_a_name_is_refused_and_nothing_changes(env):
    pid = make_report(env)
    at = start()
    at.button(key=f"approve_{pid}").click().run()
    assert any("say who you are" in e.value for e in at.error)
    assert not (env / "shadow.log").exists()
    assert ProposalStore(env / "data" / "worklog.db").get(pid).status == "pending"


def test_approving_with_a_name_sends_to_the_shadow_file_and_records_it(env):
    pid = make_report(env)
    at = start()
    at.sidebar.text_input(key="approver").set_value("lead@example.invalid").run()
    at.button(key=f"approve_{pid}").click().run()
    assert not at.exception
    assert any("sent: sent to summary-channel" in s.value for s in at.success)
    assert "would post to summary-channel" in (env / "shadow.log").read_text(encoding="utf-8")
    db = env / "data" / "worklog.db"
    assert [r["action"] for r in read_audit(db, pid)] == ["proposal.created", "proposal.approved", "proposal.sent"]
    assert any("No reports in 'Waiting for a decision'" in i.value for i in at.info)


def test_rejecting_keeps_the_reason_and_posts_nothing(env):
    pid = make_report(env)
    at = start()
    at.sidebar.text_input(key="approver").set_value("lead@example.invalid").run()
    at.text_input(key=f"reason_{pid}").set_value("wrong week").run()
    at.button(key=f"reject_{pid}").click().run()
    assert any("rejected" in w.value for w in at.warning)
    assert not (env / "shadow.log").exists()
    assert read_audit(env / "data" / "worklog.db", pid)[-1]["details"]["reason"] == "wrong week"
    at.radio(key="view").set_value("Rejected").run()
    assert any("p: daily report for 2026-10-12" in s.value for s in at.subheader)


def test_a_name_not_on_the_projects_approvers_list_cannot_decide(env):
    pid = make_report(env, approvers=["lead@example.invalid"])
    at = start()
    at.sidebar.text_input(key="approver").set_value("intruder@example.invalid").run()
    at.button(key=f"approve_{pid}").click().run()
    assert any("not one of this project's approvers" in e.value for e in at.error)
    at.button(key=f"reject_{pid}").click().run()
    assert any("not one of this project's approvers" in e.value for e in at.error)
    assert ProposalStore(env / "data" / "worklog.db").get(pid).status == "pending"
    assert not (env / "shadow.log").exists()


def test_an_incomplete_report_carries_a_warning_before_you_decide(env):
    make_report(env, source=StubbornSource())
    at = start()
    assert any("Incomplete: some records could not be read" in w.value for w in at.warning)
    assert any("the date '13/10' has no year" in t.value for t in at.text)


def test_choosing_teams_needs_a_confirmation_before_approving_and_never_blocks_a_rejection(env):
    pid = make_report(env)
    at = start()
    at.sidebar.radio(key="destination").set_value(TEAMS).run()
    assert any("post the report to the project's Teams channel" in w.value for w in at.sidebar.warning)
    assert at.button(key=f"approve_{pid}").disabled is True
    assert at.button(key=f"reject_{pid}").disabled is False
    at.sidebar.checkbox(key="confirm_teams").check().run()
    assert at.button(key=f"approve_{pid}").disabled is False


def test_an_approved_but_unsent_report_can_be_retried_from_its_own_view(env):
    pid = make_report(env)
    ProposalStore(env / "data" / "worklog.db").approve(pid, approver_id="lead@example.invalid")
    at = start()
    at.radio(key="view").set_value("Approved, not yet sent").run()
    assert at.button(key=f"approve_{pid}").label == "Retry sending"
    at.sidebar.text_input(key="approver").set_value("lead@example.invalid").run()
    at.button(key=f"approve_{pid}").click().run()
    assert any("sent: sent to summary-channel" in s.value for s in at.success)
    assert (env / "shadow.log").exists()


def test_a_sent_report_shows_its_audit_trail_and_has_no_buttons(env):
    pid = make_report(env)
    ProposalStore(env / "data" / "worklog.db").approve(pid, approver_id="lead@example.invalid")
    from worklog import approval

    approval.approve_and_send(pid, approver_id="lead@example.invalid", publisher=RecordingPublisher(), db_path=env / "data" / "worklog.db")
    at = start()
    at.radio(key="view").set_value("Sent").run()
    assert not at.button
    assert any("proposal.sent" in m.value for m in at.markdown)


def test_a_report_for_a_project_with_no_file_cannot_be_decided_but_can_be_read(env):
    pid = make_report(env)
    (env / "projects" / "p.yaml").unlink()
    at = start()
    assert not at.exception
    at.sidebar.text_input(key="approver").set_value("lead@example.invalid").run()
    at.button(key=f"approve_{pid}").click().run()
    assert any("project file was not found" in e.value for e in at.error)
    assert any("- **Ann**: 8h of 8h" in t.value for t in at.text)


def test_the_preview_shrinks_section_headings_but_the_exact_text_does_not_change(env):
    make_report(env)
    at = start()
    preview = next(m.value for m in at.markdown if "Ann" in m.value and "8h of 8h" in m.value)
    assert preview.startswith("**Project P: time recorded on Mon 12 Oct**")
    assert "\n##### Recorded a full day (1)" in preview
    exact = next(t.value for t in at.text if "Ann" in t.value)
    assert exact.startswith("**Project P: time recorded on Mon 12 Oct**")
    assert "\n## Recorded a full day (1)" in exact


# ---- the same page, inside the P1 dashboard


PAGES = Path(__file__).resolve().parents[2] / "app" / "pages"
P1_DASHBOARD = Path(__file__).resolve().parents[2] / "app" / "approval_dashboard.py"


def test_the_p1_dashboard_picks_up_the_work_record_page_from_the_pages_folder():
    from streamlit.runtime.pages_manager import PagesManager
    from streamlit.source_util import page_icon_and_name

    assert PagesManager(str(P1_DASHBOARD)).uses_pages_directory  # Streamlit sees app/pages next to the dashboard's own script
    assert [f.name for f in PAGES.glob("*.py")] == ["Work-record_reports.py"]
    assert page_icon_and_name(PAGES / "Work-record_reports.py")[1] == "Work-record_reports"  # the sidebar shows it with the underscore as a space


def test_the_work_record_page_inside_the_dashboard_is_the_same_page_and_shows_waiting_reports(env):
    config = write_project(env)
    init_db(str(env / "data" / "worklog.db"))
    job.run_daily_report(config, FixedSource(), MON, publisher=RecordingPublisher(), db_path=str(env / "data" / "worklog.db"))
    at = AppTest.from_file(str(PAGES / "Work-record_reports.py"), default_timeout=30).run()
    assert not at.exception
    assert at.title[0].value == "Work-record reports: approvals"
    assert any("p: daily report for 2026-10-12" in sub.value for sub in at.subheader)


def test_the_page_works_alone_too(env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception and at.title[0].value == "Work-record reports: approvals"
