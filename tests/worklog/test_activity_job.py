from __future__ import annotations

import re

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import yaml
from spine.approval.proposals import APPLIED, PENDING, ProposalStore

from p1.storage.db import init_db
from worklog import activity_job, approval, job
from worklog.cli import main
from worklog.config import ConfigError, parse_project_config
from worklog.jira_activity import (
    ActivitySummary,
    Change,
    IssueRow,
    JiraActivityReader,
    ProjectActivity,
)
from worklog.runner import DAILY, WEEKLY, ProjectRuntime, RunLedger, Worker
from worklog.secrets import EnvSecretProvider
from worklog.sources import SourceError
from worklog.testing import RecordingPublisher, project_data
from worklog.wiring import build_sources, try_build_sources

COLOMBO = ZoneInfo("Asia/Colombo")
BASE = "https://dt3.example.invalid"
NOW = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)  # Thursday 13:30 in Colombo
THU, FRI, SAT = date(2026, 10, 22), date(2026, 10, 23), date(2026, 10, 24)


def activity_data(**overrides):
    data = {
        "project_id": "jira-activity",
        "display_name": "Jira activity",
        "report": "jira_activity",
        "timezone": "Asia/Colombo",
        "jira": {"base_url": BASE},
        "publish": {"target_channel_id": "activity-channel", "approvers": ["boss@example.invalid"]},
    }
    data.update(overrides)
    return data


def config(**overrides):
    return parse_project_config(activity_data(**overrides))


def summary(first, last, touched=("RSA-1", "RSA-2")):
    row = IssueRow("RSA-1", "A thing", "RSA", "To Do", "To Do", None, datetime(2026, 10, 1, tzinfo=COLOMBO), None)
    project = ProjectActivity("RSA", "Renewi Site Access", issues=[row])
    when = datetime(2026, 10, 22, 9, tzinfo=COLOMBO)
    project.changes.append(Change(when, "Vijai", "RSA-1", "A thing", "RSA", "description", "a", "b"))
    project.touched.update(touched)
    return ActivitySummary(first, last, THU, NOW, "dt3.example.invalid", "Asia/Colombo", [project], [], None)


class StubReader:
    """Stands in for the Jira reader: it records what it was asked and returns a fixed summary, or fails."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def read(self, first_day, last_day, *, now, only=()):
        self.calls.append((first_day, last_day, only))
        if self.fail:
            raise SourceError(self.fail)
        result = summary(first_day, last_day)
        result.today = now.astimezone(COLOMBO).date()  # the day the report is being made
        return result


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


# ---- the project file


def test_an_activity_report_needs_no_people_no_sources_and_no_project_keys():
    c = config()
    assert (c.report, c.sources, c.jira.project_keys, c.people) == ("jira_activity", ("jira",), (), ())


def test_an_empty_list_of_project_keys_also_means_every_project():
    assert config(jira={"base_url": BASE, "project_keys": []}).jira.project_keys == ()


def test_an_activity_report_can_be_limited_to_some_projects():
    assert config(jira={"base_url": BASE, "project_keys": ["RSA", "BA"]}).jira.project_keys == ("RSA", "BA")


def test_an_activity_report_still_checks_its_schedule_channel_and_timezone():
    c = config(schedule={"daily_report_time": "18:00", "weekly_report_day": "Thu"})
    assert (c.daily_report_time, c.weekly_report_day, c.target_channel_id) == ("18:00", "Thu", "activity-channel")
    with pytest.raises(ConfigError, match="timezone"):
        config(timezone="Asia")


def test_an_unknown_report_kind_is_refused_with_the_choices():
    with pytest.raises(ConfigError, match="'report' must be one of work_records, jira_activity, timesheet_activity, azure_devops_activity, got 'weekly'"):
        parse_project_config(project_data(report="weekly"))


def test_an_activity_report_reads_jira_only():
    with pytest.raises(ConfigError, match=r"reads Jira only"):
        config(sources=["jira", "excel"])


def test_a_work_record_project_is_as_strict_as_before():
    base = project_data()
    assert parse_project_config(base).report == "work_records"
    with pytest.raises(ConfigError, match="'people' must list everyone"):
        parse_project_config({**base, "people": []})
    with pytest.raises(ConfigError, match="'sources' must list at least one"):
        parse_project_config({**base, "sources": []})
    with pytest.raises(ConfigError, match="at least one project key"):
        parse_project_config(project_data(sources=["jira"], jira={"base_url": BASE, "project_keys": []}))


# ---- the report job


def test_the_daily_activity_report_is_proposed_for_that_one_day_and_waits_for_approval(db):
    reader, posts = StubReader(), RecordingPublisher()
    result = activity_job.run_activity_daily(config(), reader, THU, publisher=posts, db_path=db, now=NOW)
    assert (result.status, result.day) == (job.AWAITING_APPROVAL, "2026-10-22")
    assert reader.calls == [(THU, THU, ())]
    assert posts.posts == []
    proposal = ProposalStore(db).get(result.proposal_id)
    assert proposal.type == job.ACTIVITY_DAILY_TYPE and proposal.status == PENDING
    assert proposal.payload["target_channel"] == "activity-channel"
    assert proposal.payload["content"].startswith("**Jira activity: Thu 22 Oct**")
    assert list(proposal.source_refs) == ["jira:RSA-1", "jira:RSA-2"]


def test_the_weekly_activity_report_covers_monday_through_that_day_and_is_filed_under_the_monday(db):
    reader = StubReader()
    result = activity_job.run_activity_weekly(config(), reader, FRI, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert reader.calls == [(date(2026, 10, 19), FRI, ())]
    assert result.day == "2026-10-19"
    proposal = ProposalStore(db).get(result.proposal_id)
    assert proposal.type == job.ACTIVITY_WEEKLY_TYPE
    assert proposal.payload["content"].startswith("**Jira activity: Mon 19 Oct to Fri 23 Oct**")


def test_the_projects_named_in_the_file_are_what_the_reader_is_asked_for(db):
    reader = StubReader()
    activity_job.run_activity_daily(config(jira={"base_url": BASE, "project_keys": ["RSA", "BA"]}), reader, THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert reader.calls[0][2] == ("RSA", "BA")


def test_running_again_refreshes_the_waiting_report_instead_of_making_a_second_one(db):
    first = activity_job.run_activity_daily(config(), StubReader(), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    second = activity_job.run_activity_daily(config(), StubReader(), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert first.proposal_id == second.proposal_id
    assert len(ProposalStore(db).list_by_status(PENDING)) == 1


def test_a_weekend_is_skipped_for_the_daily_report_but_not_the_weekly(db):
    daily = activity_job.run_activity_daily(config(), StubReader(), SAT, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert daily.status == job.SKIPPED_NON_WORKING_DAY
    weekly = activity_job.run_activity_weekly(config(), StubReader(), SAT, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert weekly.status == job.AWAITING_APPROVAL


def test_a_jira_that_cannot_be_read_posts_nothing_and_proposes_nothing(db):
    posts = RecordingPublisher()
    result = activity_job.run_activity_daily(config(), StubReader(fail="Jira refused access (HTTP 401)"), THU, publisher=posts, db_path=db, now=NOW)
    assert result.status == job.FAILED
    assert "could not read Jira, nothing was posted: Jira refused access (HTTP 401)" in result.detail
    assert posts.posts == [] and ProposalStore(db).list_by_status(PENDING) == []


def test_after_approval_it_is_posted_once_to_the_channel_and_never_twice(db):
    posts = RecordingPublisher()
    result = activity_job.run_activity_daily(config(), StubReader(), THU, publisher=posts, db_path=db, now=NOW)
    sent = approval.approve_and_send(result.proposal_id, approver_id="boss@example.invalid", publisher=posts, db_path=db, allowed_approvers=("boss@example.invalid",))
    assert sent.outcome == approval.SENT
    assert [c for c, _ in posts.posts] == ["activity-channel"] and posts.posts[0][1].startswith("**Jira activity: Thu 22 Oct**")
    again = activity_job.run_activity_daily(config(), StubReader(), THU, publisher=posts, db_path=db, now=NOW)
    assert again.status == job.ALREADY_PUBLISHED and len(posts.posts) == 1
    assert ProposalStore(db).get(result.proposal_id).status == APPLIED


# ---- approvals see the new reports


def test_the_approval_list_shows_activity_reports_as_daily_and_weekly(db):
    activity_job.run_activity_daily(config(), StubReader(), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    activity_job.run_activity_weekly(config(), StubReader(), FRI, publisher=RecordingPublisher(), db_path=db, now=NOW)
    rows = approval.list_reports(db)
    assert sorted((r.project_id, r.kind) for r in rows) == [("jira-activity", "daily"), ("jira-activity", "weekly")]


def test_only_the_approvers_in_the_activity_file_may_decide(db, tmp_path):
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "a.yaml").write_text(yaml.safe_dump(activity_data()), encoding="utf-8")
    allowed = approval.allowed_approvers_for(tmp_path / "projects", "jira-activity")
    assert allowed == ("boss@example.invalid",)
    result = activity_job.run_activity_daily(config(), StubReader(), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    with pytest.raises(approval.ApprovalError, match="not one of this project's approvers"):
        approval.approve_and_send(result.proposal_id, approver_id="someone.else", publisher=RecordingPublisher(), db_path=db, allowed_approvers=allowed)


# ---- the worker runs them on schedule


def worker(db, reader, *, now=NOW):
    cfg = config()
    clock = {"now": now}
    w = Worker([ProjectRuntime(cfg, reader, None)], publisher=RecordingPublisher(), db_path=db, ledger=RunLedger(db, now=now - timedelta(days=30)), now_fn=lambda: clock["now"])
    return w, clock


def test_the_worker_runs_the_activity_daily_and_weekly_jobs_and_records_them_as_done(db):
    reader = StubReader()
    w, _ = worker(db, reader)
    daily = w.execute("jira-activity", DAILY, THU)
    weekly = w.execute("jira-activity", WEEKLY, FRI)
    assert (daily.status, weekly.status) == (job.AWAITING_APPROVAL, job.AWAITING_APPROVAL)
    assert [c[:2] for c in reader.calls] == [(THU, THU), (date(2026, 10, 19), FRI)]
    assert w._ledger.has_run("worklog_daily:jira-activity", Worker.scheduled_for(w.runtimes[0].config, DAILY, THU))


def test_a_failing_jira_makes_the_worker_report_a_failed_run_with_the_reason(db):
    w, _ = worker(db, StubReader(fail="Jira could not be reached"))
    result = w.execute("jira-activity", DAILY, THU)
    assert result.status == job.FAILED and "Jira could not be reached" in result.detail
    assert w._alert_store.failure_for("worklog_daily:jira-activity", Worker.scheduled_for(w.runtimes[0].config, DAILY, THU)) is not None


def test_the_scheduler_has_a_daily_and_a_weekly_job_for_the_activity_report(db):
    w, _ = worker(db, StubReader())
    jobs = {j.id: j for j in w.scheduler().get_jobs()}
    assert {"worklog_daily:jira-activity", "worklog_weekly:jira-activity"} <= set(jobs)
    assert "hour='17'" in str(jobs["worklog_daily:jira-activity"].trigger) and "day_of_week='fri'" in str(jobs["worklog_weekly:jira-activity"].trigger)


def test_the_worker_firing_at_the_scheduled_time_reports_on_that_day(db):
    reader = StubReader()
    w, _ = worker(db, reader, now=datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc))  # 17:30 in Colombo
    result = w.fire("jira-activity", DAILY)
    assert result.day == "2026-10-22" and reader.calls[0][:2] == (THU, THU)


def test_describe_says_it_is_a_jira_activity_report_and_for_which_projects():
    everything = "\n".join(Worker.describe_runtimes([ProjectRuntime(config(), StubReader(), None)]))
    assert "Jira activity report for every project the Jira account can see: daily at 17:30 on Mon, Tue, Wed, Thu, Fri; weekly on Fri at 17:45" in everything
    some = "\n".join(Worker.describe_runtimes([ProjectRuntime(config(jira={"base_url": BASE, "project_keys": ["RSA", "BA"]}), StubReader(), None)]))
    assert "Jira activity report for projects RSA, BA" in some and "sources:" not in some


# ---- wiring and the command


def test_the_reader_is_built_from_the_jira_sign_in(tmp_path):
    reader = build_sources(config(), EnvSecretProvider({"JIRA_EMAIL": "e@example.invalid", "JIRA_API_TOKEN": "t"}), base_dir=tmp_path)
    assert isinstance(reader, JiraActivityReader)


def test_a_missing_jira_token_is_a_reason_not_a_crash(tmp_path):
    source, problem = try_build_sources(config(), EnvSecretProvider({"JIRA_EMAIL": "e@example.invalid"}), base_dir=tmp_path)
    assert source is None and "JIRA_API_TOKEN" in problem


def test_an_activity_file_without_a_jira_section_cannot_start_and_says_why(tmp_path):
    source, problem = try_build_sources(parse_project_config(activity_data(jira=None)), EnvSecretProvider({}), base_dir=tmp_path)
    assert source is None and "needs a 'jira' section" in problem


def cli(tmp_path, monkeypatch, *args, reader=None):
    folder = tmp_path / "config" / "projects"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "activity.yaml").write_text(yaml.safe_dump(activity_data()), encoding="utf-8")
    from worklog import cli as cli_module

    monkeypatch.setattr(cli_module, "try_build_sources", lambda config, secrets, base_dir: (reader or StubReader(), None))
    out: list[str] = []
    code = main(list(args), secrets=EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: NOW, block=False, print_fn=out.append)
    return code, "\n".join(out)


def test_check_lists_the_activity_report(tmp_path, monkeypatch):
    code, text = cli(tmp_path, monkeypatch, "--check")
    assert code == 0 and "jira-activity (Asia/Colombo): sources ready" in text and "Jira activity report for every project" in text


def test_once_makes_the_activity_report_and_prints_it_without_posting(tmp_path, monkeypatch):
    code, text = cli(tmp_path, monkeypatch, "--once", "--project", "jira-activity", "--kind", "daily", "--date", "2026-10-22")
    assert code == 0
    assert "awaiting_approval: awaiting human approval" in text and "**Jira activity: Thu 22 Oct**" in text


def test_the_scheduled_report_uses_the_projects_own_working_days_and_hours_for_effort(db):
    cfg = config(expected_hours_per_day=7, working_days=["Mon", "Tue", "Wed", "Thu"])
    result = activity_job.run_activity_weekly(cfg, StubReader(), FRI, publisher=RecordingPublisher(), db_path=db, now=NOW)
    content = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", ProposalStore(db).get(result.proposal_id).payload["content"])  # the wording, without the links
    assert "## Effort logged in Jira, against the day" in content
    assert "Expected: 7h a day for 4 working days (28h)." in content  # Friday is not one of this project's working days
    assert "- **Vijai**: 0m logged of 28h expected (28h short). Active in RSA" in content


SATURDAY_MORNING = datetime(2026, 10, 24, 4, 0, tzinfo=timezone.utc)  # Friday has started by now


def _effort_header(db, cfg):
    result = activity_job.run_activity_weekly(cfg, StubReader(), FRI, publisher=RecordingPublisher(), db_path=db, now=SATURDAY_MORNING)
    return ProposalStore(db).get(result.proposal_id).payload["content"]


def test_the_default_working_week_counts_friday_once_it_has_started(db):
    assert "Expected: 8h a day for 5 working days (40h)." in _effort_header(db, config())


def test_a_day_that_is_not_one_of_the_projects_working_days_is_not_expected_even_when_it_has_started(db):
    assert "Expected: 8h a day for 4 working days (32h)." in _effort_header(db, config(working_days=["Mon", "Tue", "Wed", "Thu"]))


def test_a_listed_holiday_is_not_an_expected_day(db):
    cfg = config(non_working_dates=["2026-10-20"])  # the Tuesday
    result = activity_job.run_activity_weekly(cfg, StubReader(), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert "Expected: 8h a day for 3 working days (24h)." in ProposalStore(db).get(result.proposal_id).payload["content"]
