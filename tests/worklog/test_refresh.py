from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from spine.approval.proposals import APPLIED, PENDING, ProposalStore
from streamlit.testing.v1 import AppTest

from p1.storage.db import init_db
from worklog import activity_job, approval, job
from worklog import approval_cli as cli_module
from worklog.audit import read_audit
from worklog.config import parse_project_config
from worklog.jira_activity import ActivitySummary, Change, IssueRow, ProjectActivity
from worklog.refresh import RefreshError, make_activity_refresher, same_substance
from worklog.secrets import EnvSecretProvider
from worklog.sources import SourceError
from worklog.testing import RecordingPublisher, project_data

COLOMBO = ZoneInfo("Asia/Colombo")
BASE = "https://dt3.example.invalid"
T1 = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)  # 17:30 in Colombo, when the report was prepared
T2 = datetime(2026, 10, 22, 12, 30, tzinfo=timezone.utc)  # 18:00, when it is approved
THU, SAT = date(2026, 10, 22), date(2026, 10, 24)
APPROVER = "boss@example.invalid"


def activity_data(**overrides):
    data = {
        "project_id": "jira-activity",
        "display_name": "Jira activity",
        "report": "jira_activity",
        "timezone": "Asia/Colombo",
        "jira": {"base_url": BASE},
        "publish": {"target_channel_id": "activity-channel", "approvers": [APPROVER]},
    }
    data.update(overrides)
    return data


def config():
    return parse_project_config(activity_data())


class Jira:
    """A Jira whose answer can change between reads: each name in `who` made one change today."""

    def __init__(self, who=("Vijai",), fail=None):
        self.who = list(who)
        self.fail = fail
        self.calls: list[tuple[date, date]] = []

    def read(self, first_day, last_day, *, now, only=()):
        self.calls.append((first_day, last_day))
        if self.fail:
            raise SourceError(self.fail)
        row = IssueRow("RSA-1", "A thing", "RSA", "To Do", "To Do", None, datetime(2026, 10, 1, tzinfo=COLOMBO), None)
        project = ProjectActivity("RSA", "Renewi Site Access", issues=[row])
        for i, name in enumerate(self.who):
            project.changes.append(Change(datetime(2026, 10, 22, 9 + i, tzinfo=COLOMBO), name, f"RSA-{i + 1}", "A thing", "RSA", "description", "a", "b"))
            project.touched.add(f"RSA-{i + 1}")
        return ActivitySummary(first_day, last_day, THU, now, "dt3.example.invalid", "Asia/Colombo", [project], [], None)


@pytest.fixture
def env(tmp_path):
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "a.yaml").write_text(yaml.safe_dump(activity_data()), encoding="utf-8")
    db = str(tmp_path / "w.db")
    init_db(db)
    return tmp_path, db


def prepare(db, jira, *, weekly=False, last=THU):
    run = activity_job.run_activity_weekly if weekly else activity_job.run_activity_daily
    return run(config(), jira, last, publisher=RecordingPublisher(), db_path=db, now=T1).proposal_id


def refresher(env, jira, now=T2):
    return make_activity_refresher(env[0] / "projects", EnvSecretProvider({}), now_fn=lambda: now, reader_factory=lambda settings, secrets: jira)


def approve(env, pid, jira, posts, **kw):
    return approval.approve_and_send(pid, approver_id=APPROVER, publisher=posts, db_path=env[1], allowed_approvers=(APPROVER,), refresher=kw.get("refresher", refresher(env, jira)))


def content_of(db, pid):
    return ProposalStore(db).get(pid).payload["content"]


def actions(db, pid):
    return [(r["action"], r["details"]) for r in read_audit(db, pid)]


# ---- what counts as a change


def test_two_reports_that_differ_only_in_when_jira_was_read_are_the_same():
    a = "**T**\n\nRead from h at 17:30 (Asia/Colombo). This.\n\n- x"
    assert same_substance(a, a.replace("17:30", "18:00"))
    assert not same_substance(a, a.replace("- x", "- y"))
    assert not same_substance(a, a + "\n- more")


# ---- approving


def test_an_unchanged_report_is_sent_with_the_fresh_read_time(env):
    jira = Jira()
    pid = prepare(env[1], jira)
    assert "at 17:30" in content_of(env[1], pid)
    posts = RecordingPublisher()
    result = approve(env, pid, jira, posts)
    assert result.outcome == approval.SENT
    assert len(posts.posts) == 1 and "at 18:00" in posts.posts[0][1] and "at 17:30" not in posts.posts[0][1]
    assert ProposalStore(env[1]).get(pid).status == APPLIED
    assert ("proposal.refreshed", {"changed": False}) in actions(env[1], pid)


def test_a_changed_report_is_not_sent_it_is_updated_and_needs_approving_again(env):
    jira = Jira(who=["Vijai"])
    pid = prepare(env[1], jira)
    before = content_of(env[1], pid)
    jira.who.append("Esandu")  # someone else changed something between 17:30 and approval
    posts = RecordingPublisher()
    result = approve(env, pid, jira, posts)
    assert result.outcome == approval.REFRESHED
    assert "Jira changed since this report was prepared" in result.detail and "approve again" in result.detail
    assert posts.posts == []
    proposal = ProposalStore(env[1]).get(pid)
    assert proposal.status == PENDING and proposal.payload["content"] != before and "Esandu" in proposal.payload["content"]
    assert len(proposal.source_refs) == 2
    assert ("proposal.refreshed", {"changed": True}) in actions(env[1], pid)
    # the person has now read the updated report; approving again sends exactly that text
    again = approve(env, pid, jira, posts)
    assert again.outcome == approval.SENT
    assert "Esandu" in posts.posts[0][1] and "at 18:00" in posts.posts[0][1]


def test_what_is_sent_is_never_a_text_the_approver_was_not_shown(env):
    jira = Jira(who=["Vijai"])
    pid = prepare(env[1], jira)
    jira.who.append("Esandu")
    posts = RecordingPublisher()
    approve(env, pid, jira, posts)  # refreshed, not sent
    jira.who.append("Ann")  # and it changes again before the second click
    second = approve(env, pid, jira, posts)
    assert second.outcome == approval.REFRESHED and posts.posts == []


def test_a_jira_that_cannot_be_read_sends_nothing_and_leaves_the_report_waiting(env):
    pid = prepare(env[1], Jira())
    posts = RecordingPublisher()
    result = approve(env, pid, Jira(fail="Jira refused access (HTTP 401) at https://secret.example.invalid/x?sig=ABC"), posts)
    assert result.outcome == approval.REFRESH_FAILED
    assert "could not re-read Jira, so nothing was sent" in result.detail and "send the version prepared earlier" in result.detail
    assert "secret.example.invalid" not in result.detail and "ABC" not in result.detail
    assert posts.posts == [] and ProposalStore(env[1]).get(pid).status == PENDING
    assert any(a == "proposal.refresh_failed" for a, _ in actions(env[1], pid))


def test_a_missing_jira_token_is_a_clear_refusal_not_a_crash(env):
    pid = prepare(env[1], Jira())
    no_token = make_activity_refresher(env[0] / "projects", EnvSecretProvider({"JIRA_EMAIL": "e@example.invalid"}))
    result = approve(env, pid, None, RecordingPublisher(), refresher=no_token)
    assert result.outcome == approval.REFRESH_FAILED and "JIRA_API_TOKEN" in result.detail


def test_a_report_whose_settings_have_gone_cannot_be_refreshed(env):
    pid = prepare(env[1], Jira())
    (env[0] / "projects" / "a.yaml").unlink()
    result = approve(env, pid, Jira(), RecordingPublisher())
    assert result.outcome == approval.REFRESH_FAILED and "cannot be found" in result.detail


def test_choosing_not_to_refresh_sends_the_report_as_prepared_without_reading_jira(env):
    jira = Jira()
    pid = prepare(env[1], jira)
    jira.calls.clear()
    posts = RecordingPublisher()
    result = approval.approve_and_send(pid, approver_id=APPROVER, publisher=posts, db_path=env[1], allowed_approvers=(APPROVER,))
    assert result.outcome == approval.SENT and jira.calls == [] and "at 17:30" in posts.posts[0][1]


def test_someone_who_may_not_approve_never_triggers_a_jira_read(env):
    jira = Jira()
    pid = prepare(env[1], jira)
    jira.calls.clear()
    with pytest.raises(approval.ApprovalError, match="not one of this project's approvers"):
        approval.approve_and_send(pid, approver_id="stranger", publisher=RecordingPublisher(), db_path=env[1], allowed_approvers=(APPROVER,), refresher=refresher(env, jira))
    assert jira.calls == []


def test_a_work_record_report_is_not_touched_by_the_refresh(env):
    class Source:
        name = "mock"

        def fetch(self, project_id, first_day, last_day):
            return []

    wr = parse_project_config(project_data(project_id="wr", publish={"target_channel_id": "wc"}))
    result = job.run_daily_report(wr, Source(), date(2026, 10, 12), publisher=RecordingPublisher(), db_path=env[1])
    jira = Jira()
    posts = RecordingPublisher()
    sent = approval.approve_and_send(result.proposal_id, approver_id="anyone", publisher=posts, db_path=env[1], refresher=refresher(env, jira))
    assert sent.outcome == approval.SENT and jira.calls == []


def test_an_approved_report_whose_send_failed_is_retried_exactly_as_approved(env):
    class Down:
        def post_channel_message(self, channel_id, content):
            raise RuntimeError("flow is down")

    jira = Jira()
    pid = prepare(env[1], jira)
    first = approve(env, pid, jira, Down())
    assert first.outcome == approval.SEND_FAILED and ProposalStore(env[1]).get(pid).status == "approved"
    approved_text = content_of(env[1], pid)
    jira.calls.clear()
    jira.who.append("Esandu")  # Jira has moved on, but what was approved is what is retried
    posts = RecordingPublisher()
    retry = approve(env, pid, jira, posts)
    assert retry.outcome == approval.SENT and jira.calls == [] and posts.posts[0][1] == approved_text


def test_a_weekly_report_is_refreshed_for_the_same_period_it_was_prepared_for(env):
    jira = Jira()
    pid = prepare(env[1], jira, weekly=True, last=THU)  # Monday 19 to Thursday 22
    jira.calls.clear()
    posts = RecordingPublisher()
    result = approval.approve_and_send(
        pid, approver_id=APPROVER, publisher=posts, db_path=env[1], allowed_approvers=(APPROVER,), refresher=refresher(env, jira, now=datetime(2026, 10, 24, 5, tzinfo=timezone.utc))
    )  # approved on Saturday morning
    assert result.outcome == approval.SENT
    assert jira.calls == [(date(2026, 10, 19), THU)]


def test_the_error_type_carries_a_message():
    assert str(RefreshError("why")) == "why"


# ---- the command


def run_cli(env, monkeypatch, *args, captured):
    def fake_approve(proposal_id, **kwargs):
        captured.update(kwargs)
        return approval.ActionResult(proposal_id, approval.SENT, "sent to activity-channel")

    monkeypatch.setattr(cli_module.approval, "approve_and_send", fake_approve)
    out: list[str] = []
    code = cli_module.main(["--db", "w.db", "--projects-dir", "projects", "--as", APPROVER, *args], base_dir=env[0], print_fn=out.append)
    return code, "\n".join(out)


def test_the_command_re_reads_jira_by_default_and_not_with_no_refresh(env, monkeypatch):
    pid = prepare(env[1], Jira())
    captured: dict = {}
    code, _ = run_cli(env, monkeypatch, "approve", pid[:8], captured=captured)
    assert code == 0 and callable(captured["refresher"])
    captured.clear()
    run_cli(env, monkeypatch, "approve", pid[:8], "--no-refresh", captured=captured)
    assert captured["refresher"] is None


def test_the_command_exits_1_and_says_why_when_jira_changed(env, monkeypatch):
    jira = Jira()
    pid = prepare(env[1], jira)
    jira.who.append("Esandu")
    monkeypatch.setattr(cli_module, "make_activity_refresher", lambda projects_dir, secrets, base_dir=None: refresher(env, jira))
    out: list[str] = []
    code = cli_module.main(["--db", "w.db", "--projects-dir", "projects", "--as", APPROVER, "approve", pid[:8]], base_dir=env[0], print_fn=out.append)
    assert code == 1 and "refreshed: Jira changed since this report was prepared" in "\n".join(out)


# ---- the dashboard


APP = str(Path(__file__).resolve().parents[2] / "app" / "worklog_approvals.py")


@pytest.fixture
def page_env(env, monkeypatch):
    monkeypatch.setenv("WORKLOG_DB_PATH", env[1])
    monkeypatch.setenv("WORKLOG_PROJECTS_DIR", str(env[0] / "projects"))
    monkeypatch.setenv("WORKLOG_SHADOW_FILE", str(env[0] / "shadow.log"))
    monkeypatch.setenv("WORKLOG_APPROVER_ID", APPROVER)
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)  # a test must never read the real .env
    return env


def patch_refresher(monkeypatch, env, jira):
    from worklog import refresh

    monkeypatch.setattr(refresh, "make_activity_refresher", lambda projects_dir, secrets, base_dir=None: refresher(env, jira))


def test_the_page_re_reads_jira_by_default_and_the_choice_is_in_the_sidebar(page_env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert at.sidebar.checkbox(key="reread_jira").value is True
    assert any("Re-read Jira" in c.label for c in at.sidebar.checkbox)


def test_on_the_page_a_changed_report_is_updated_and_the_second_click_sends_it(page_env, monkeypatch):
    jira = Jira(who=["Vijai"])
    pid = prepare(page_env[1], jira)
    jira.who.append("Esandu")
    patch_refresher(monkeypatch, page_env, jira)
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.button(key=f"approve_{pid}").click().run()
    assert any("Jira changed since this report was prepared" in w.value for w in at.warning)
    assert any("Esandu" in t.value for t in at.text)  # the card now shows the updated report
    assert ProposalStore(page_env[1]).get(pid).status == PENDING
    at.button(key=f"approve_{pid}").click().run()
    assert any("sent:" in s.value for s in at.success)
    assert ProposalStore(page_env[1]).get(pid).status == APPLIED
    assert "Esandu" in (page_env[0] / "shadow.log").read_text(encoding="utf-8")


def test_on_the_page_unticking_the_box_sends_the_report_as_prepared(page_env, monkeypatch):
    jira = Jira(who=["Vijai"])
    pid = prepare(page_env[1], jira)
    jira.who.append("Esandu")
    patch_refresher(monkeypatch, page_env, jira)
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.sidebar.checkbox(key="reread_jira").uncheck().run()
    at.button(key=f"approve_{pid}").click().run()
    assert any("sent:" in s.value for s in at.success)
    shadow = (page_env[0] / "shadow.log").read_text(encoding="utf-8")
    assert "Esandu" not in shadow and "at 17:30" in shadow


def test_on_the_page_an_unreadable_jira_is_an_error_and_nothing_is_sent(page_env, monkeypatch):
    pid = prepare(page_env[1], Jira())
    patch_refresher(monkeypatch, page_env, Jira(fail="Jira could not be reached"))
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.button(key=f"approve_{pid}").click().run()
    assert any("could not re-read Jira, so nothing was sent" in e.value for e in at.error)
    assert ProposalStore(page_env[1]).get(pid).status == PENDING and not (page_env[0] / "shadow.log").exists()


def test_the_read_at_line_is_recognised_in_both_kinds_of_report_and_nothing_else_is_ignored():
    jira = "**T**\n\nRead from digitalt3.atlassian.net at 17:30 (Asia/Colombo), today included. This is.\n\n- x"
    sheets = "**T**\n\nRead 5 timesheets from OneDrive at 17:30 (Asia/Colombo), today included. This lists.\n\n- x"
    for text in (jira, sheets):
        assert same_substance(text, text.replace("17:30", "18:00"))
        assert not same_substance(text, text.replace("- x", "- y"))
    assert not same_substance("Read the room at 17:30 later\n- x", "Read the room at 18:00 later\n- x")  # an ordinary line that merely starts with Read is not the header
