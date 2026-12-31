from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from spine.approval.proposals import APPLIED, PENDING, ProposalStore

from p1.storage.db import init_db
from worklog import approval, job, timesheet_job
from worklog.cli import main
from worklog.config import ConfigError, parse_project_config
from worklog.graph_testing import timesheet_bytes
from worklog.refresh import make_activity_refresher
from worklog.runner import DAILY, WEEKLY, ProjectRuntime, RunLedger, Worker
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.sources import SourceError
from worklog.testing import RecordingPublisher
from worklog.timesheet_activity import (
    FoundFile,
    GraphLibrary,
    JiraIssueLookup,
    LibraryResult,
    LocalLibrary,
    TimesheetReader,
)
from worklog.wiring import build_sources, try_build_sources

LAYOUT = "config/timesheets/monthly-employee-timesheet.yaml"
REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)  # Thursday 17:30 in Colombo
THU, FRI = date(2026, 10, 22), date(2026, 10, 23)
BOSS = "boss@example.invalid"


def data(**overrides):
    base = {
        "project_id": "timesheets",
        "display_name": "Timesheet activity",
        "report": "timesheet_activity",
        "timezone": "Asia/Colombo",
        "timesheets": {"template": LAYOUT, "folder": "data/samples"},
        "publish": {"target_channel_id": "ts-channel", "approvers": [BOSS]},
    }
    base.update(overrides)
    return base


def config(**overrides):
    return parse_project_config(data(**overrides))


def row(day, hours, said, pbi=None):
    return [f"{day:02d}/10/2026", "Thursday", hours, said, pbi]


class Library:
    label = "OneDrive"

    def __init__(self, files, missing=()):
        self._files, self._missing = files, list(missing)
        self.reads = 0

    def find(self):
        self.reads += 1
        if self._files is None:
            raise SourceError("Microsoft refused access (HTTP 403)")
        return LibraryResult(list(self._files), self._missing, [])


def found(person, rows):
    return FoundFile(f"{person}@x.invalid", f"{person}/T.xlsx", "T.xlsx", None, timesheet_bytes(person, rows))


def reader(files, missing=()):
    from worklog.sources import load_template

    return TimesheetReader(Library(files, missing), load_template(REPO / LAYOUT), timezone="Asia/Colombo")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


# ---- the project file


def test_a_timesheet_report_needs_no_people_and_reads_excel_only():
    c = config()
    assert (c.report, c.sources, c.people, c.jira) == ("timesheet_activity", ("excel",), (), None)
    assert c.timesheets.local_folder == "data/samples" and c.timesheets.graph is None and c.timesheets.jira_lookup is True


def test_the_graph_section_lists_whose_onedrive_to_read_with_names_optional():
    c = config(timesheets={"template": LAYOUT, "graph": {"people": ["ann@x.invalid", {"email": "bob@x.invalid", "name": "Bob B"}], "folder": "Timesheets"}})
    people = c.timesheets.graph.people
    assert [(p.email, p.name) for p in people] == [("ann@x.invalid", None), ("bob@x.invalid", "Bob B")]
    assert c.timesheets.graph.folder == "Timesheets" and c.timesheets.graph.client_secret_secret == "GRAPH_APP_CLIENT_SECRET"


def test_the_secret_names_can_be_changed():
    graph = {"people": ["a@x.invalid"], "tenant_id_secret": "MY_TENANT", "client_id_secret": "MY_ID", "client_secret_secret": "MY_SECRET"}
    g = config(timesheets={"template": LAYOUT, "graph": graph}).timesheets.graph
    assert (g.tenant_id_secret, g.client_id_secret, g.client_secret_secret) == ("MY_TENANT", "MY_ID", "MY_SECRET")


def test_a_jira_section_may_list_projects_or_none_for_the_lookup_of_pbis():
    assert config(jira={"base_url": "https://j.example.invalid"}).jira.project_keys == ()


@pytest.mark.parametrize(
    ("timesheets", "message"),
    [
        ({"folder": "x"}, "'template' is required"),
        ({"template": LAYOUT}, "exactly one of 'folder'"),
        ({"template": LAYOUT, "folder": "x", "graph": {"people": ["a@x.invalid"]}}, "exactly one of 'folder'"),
        ({"template": LAYOUT, "folder": "x", "colour": "red"}, "unknown setting 'colour'"),
        ({"template": LAYOUT, "folder": "x", "name_pattern": "(unclosed"}, "'name_pattern' is not a valid pattern"),
        ({"template": LAYOUT, "folder": "x", "jira_lookup": "yes"}, "'jira_lookup' must be true or false"),
        ({"template": LAYOUT, "folder": "x", "jira_lookup": True}, "needs a 'jira' section"),
        ({"template": LAYOUT, "graph": {"people": []}}, "'people' must list the sign-in names"),
        ({"template": LAYOUT, "graph": {"folder": "T"}}, "'people' must list the sign-in names"),
        ({"template": LAYOUT, "graph": {"people": ["not-an-email"]}}, "is not a sign-in name"),
        ({"template": LAYOUT, "graph": {"people": [5]}}, "is not a sign-in name"),
        ({"template": LAYOUT, "graph": {"people": ["a@x.invalid", "A@X.invalid"]}}, "listed twice"),
        ({"template": LAYOUT, "graph": {"people": ["a@x.invalid"], "colour": "red"}}, "unknown setting 'colour'"),
    ],
)
def test_a_bad_timesheets_section_is_refused_with_the_reason(timesheets, message):
    with pytest.raises(ConfigError, match=message):
        config(timesheets=timesheets)


def test_a_timesheet_report_without_a_timesheets_section_is_refused():
    d = data()
    del d["timesheets"]
    with pytest.raises(ConfigError, match="'template' is required"):
        parse_project_config(d)


def test_a_timesheet_report_reads_excel_only():
    with pytest.raises(ConfigError, match=r"reads Excel timesheets only"):
        config(sources=["jira"])


def test_a_work_record_file_is_unchanged_and_ignores_a_timesheets_section():
    from worklog.testing import project_data

    c = parse_project_config(project_data(timesheets={"template": "x"}))
    assert c.report == "work_records" and c.timesheets is None


# ---- the report job


def test_the_daily_timesheet_report_is_proposed_for_that_day_and_waits_for_approval(db):
    posts = RecordingPublisher()
    result = timesheet_job.run_timesheet_daily(config(), reader([found("Ann Perera", [row(22, 8, "Work", "RSA-42")])]), THU, publisher=posts, db_path=db, now=NOW)
    assert (result.status, result.day) == (job.AWAITING_APPROVAL, "2026-10-22")
    assert posts.posts == []
    proposal = ProposalStore(db).get(result.proposal_id)
    assert proposal.type == job.TIMESHEET_DAILY_TYPE and proposal.payload["target_channel"] == "ts-channel"
    assert proposal.payload["content"].startswith("**Timesheet activity: Thu 22 Oct**") and proposal.payload["incomplete"] is False
    assert list(proposal.source_refs) == ["excel:Ann Perera/T.xlsx:October 26:12"]


def test_the_weekly_timesheet_report_covers_monday_through_that_day(db):
    result = timesheet_job.run_timesheet_weekly(config(), reader([found("Ann Perera", [row(22, 8, "Work")])]), FRI, publisher=RecordingPublisher(), db_path=db, now=NOW)
    proposal = ProposalStore(db).get(result.proposal_id)
    assert (result.day, proposal.type, proposal.payload["last_day"]) == ("2026-10-19", job.TIMESHEET_WEEKLY_TYPE, "2026-10-23")
    assert proposal.payload["content"].startswith("**Timesheet activity: Mon 19 Oct to Fri 23 Oct**")


def test_a_weekend_is_skipped_for_the_daily_report_but_not_the_weekly(db):
    sat = date(2026, 10, 24)
    assert timesheet_job.run_timesheet_daily(config(), reader([found("Ann", [])]), sat, publisher=RecordingPublisher(), db_path=db, now=NOW).status == job.SKIPPED_NON_WORKING_DAY
    assert timesheet_job.run_timesheet_weekly(config(), reader([found("Ann", [])]), sat, publisher=RecordingPublisher(), db_path=db, now=NOW).status == job.AWAITING_APPROVAL


def test_timesheets_that_cannot_be_found_at_all_post_nothing_and_propose_nothing(db):
    posts = RecordingPublisher()
    result = timesheet_job.run_timesheet_daily(config(), reader(None), THU, publisher=posts, db_path=db, now=NOW)
    assert result.status == job.FAILED and "could not read the timesheets, nothing was posted: Microsoft refused access" in result.detail
    assert posts.posts == [] and ProposalStore(db).list_by_status(PENDING) == []


def test_a_report_with_an_unreadable_file_is_incomplete_and_is_posted_when_no_approval_is_needed(db):
    posts = RecordingPublisher()
    files = [found("Ann Perera", [row(22, 8, "Work", "RSA-42")]), FoundFile("bad@x.invalid", "bad/T.xlsx", "T.xlsx", None, b"junk")]
    result = timesheet_job.run_timesheet_daily(config(publish={"target_channel_id": "c", "require_approval": False}), reader(files), THU, publisher=posts, db_path=db, now=NOW)
    assert result.status == job.PUBLISHED and result.incomplete and [c for c, _ in posts.posts] == ["c"]
    assert ProposalStore(db).get(result.proposal_id).payload["incomplete"] is True


def test_a_complete_report_is_posted_without_approval_when_the_file_says_so(db):
    posts = RecordingPublisher()
    result = timesheet_job.run_timesheet_daily(
        config(publish={"target_channel_id": "c", "require_approval": False}), reader([found("Ann Perera", [row(22, 8, "Work", "RSA-42")])]), THU, publisher=posts, db_path=db, now=NOW
    )
    assert result.status == job.PUBLISHED and [c for c, _ in posts.posts] == ["c"]
    assert ProposalStore(db).get(result.proposal_id).status == APPLIED


def test_a_report_made_up_late_waits_even_without_approval(db):
    posts = RecordingPublisher()
    result = timesheet_job.run_timesheet_daily(
        config(publish={"target_channel_id": "c", "require_approval": False}), reader([found("Ann", [row(22, 8, "Work")])]), THU, publisher=posts, db_path=db, now=NOW, allow_auto_approve=False
    )
    assert result.status == job.AWAITING_APPROVAL and posts.posts == []


def test_running_again_refreshes_the_waiting_report_not_a_second_one(db):
    first = timesheet_job.run_timesheet_daily(config(), reader([found("Ann", [row(22, 4, "Work")])]), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    second = timesheet_job.run_timesheet_daily(config(), reader([found("Ann", [row(22, 8, "Work")])]), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert first.proposal_id == second.proposal_id
    assert "8h logged" in ProposalStore(db).get(first.proposal_id).payload["content"]


def test_the_approval_list_shows_timesheet_reports_as_daily_and_weekly(db):
    timesheet_job.run_timesheet_daily(config(), reader([found("Ann", [row(22, 8, "Work")])]), THU, publisher=RecordingPublisher(), db_path=db, now=NOW)
    timesheet_job.run_timesheet_weekly(config(), reader([found("Ann", [row(22, 8, "Work")])]), FRI, publisher=RecordingPublisher(), db_path=db, now=NOW)
    assert sorted((r.project_id, r.kind) for r in approval.list_reports(db)) == [("timesheets", "daily"), ("timesheets", "weekly")]


# ---- approving re-reads the timesheets


@pytest.fixture
def projects(tmp_path):
    folder = tmp_path / "projects"
    folder.mkdir()
    (folder / "t.yaml").write_text(yaml.safe_dump(data()), encoding="utf-8")
    return folder


def refresher(projects, files, *, missing=()):
    rd = reader(files, missing)
    return make_activity_refresher(projects, EnvSecretProvider({}), now_fn=lambda: NOW + timedelta(minutes=30), reader_factory=lambda cfg, secrets: rd)


def test_approving_re_reads_the_timesheets_and_sends_the_fresh_report_when_nothing_changed(db, projects):
    files = [found("Ann Perera", [row(22, 8, "Work", "RSA-42")])]
    pid = timesheet_job.run_timesheet_daily(config(), reader(files), THU, publisher=RecordingPublisher(), db_path=db, now=NOW).proposal_id
    posts = RecordingPublisher()
    result = approval.approve_and_send(pid, approver_id=BOSS, publisher=posts, db_path=db, allowed_approvers=(BOSS,), refresher=refresher(projects, files))
    assert result.outcome == approval.SENT and "at 18:00" in posts.posts[0][1]


def test_when_a_timesheet_changed_it_is_not_sent_the_report_is_updated_and_the_flag_follows(db, projects):
    pid = timesheet_job.run_timesheet_daily(config(), reader([found("Ann Perera", [row(22, 4, "Work", "RSA-42")])]), THU, publisher=RecordingPublisher(), db_path=db, now=NOW).proposal_id
    changed = [found("Ann Perera", [row(22, 8, "Work", "RSA-42")]), FoundFile("bad@x.invalid", "bad/T.xlsx", "T.xlsx", None, b"junk")]
    posts = RecordingPublisher()
    result = approval.approve_and_send(pid, approver_id=BOSS, publisher=posts, db_path=db, allowed_approvers=(BOSS,), refresher=refresher(projects, changed))
    assert result.outcome == approval.REFRESHED and posts.posts == []
    proposal = ProposalStore(db).get(pid)
    assert proposal.status == PENDING and "8h logged" in proposal.payload["content"] and proposal.payload["incomplete"] is True


def test_a_weekly_timesheet_report_is_re_read_for_the_week_it_was_prepared_for(db, projects):
    files = [found("Ann Perera", [row(22, 8, "Work", "RSA-42")])]
    pid = timesheet_job.run_timesheet_weekly(config(), reader(files), THU, publisher=RecordingPublisher(), db_path=db, now=NOW).proposal_id
    rd = reader(files)
    seen = []
    original = rd.read
    rd.read = lambda first, last, now: (seen.append((first, last)), original(first, last, now=now))[1]
    refresh = make_activity_refresher(projects, EnvSecretProvider({}), now_fn=lambda: datetime(2026, 10, 24, 5, tzinfo=timezone.utc), reader_factory=lambda cfg, secrets: rd)
    approval.approve_and_send(pid, approver_id=BOSS, publisher=RecordingPublisher(), db_path=db, allowed_approvers=(BOSS,), refresher=refresh)
    assert seen == [(date(2026, 10, 19), THU)]


# ---- the worker


def worker(db, rd, *, now=NOW):
    cfg = config()
    clock = {"now": now}
    w = Worker([ProjectRuntime(cfg, rd, None)], publisher=RecordingPublisher(), db_path=db, ledger=RunLedger(db, now=now - timedelta(days=30)), now_fn=lambda: clock["now"])
    return w, cfg


def test_the_worker_runs_the_timesheet_daily_and_weekly_jobs_and_records_them(db):
    w, cfg = worker(db, reader([found("Ann", [row(22, 8, "Work")])]))
    assert (w.execute("timesheets", DAILY, THU).status, w.execute("timesheets", WEEKLY, FRI).status) == (job.AWAITING_APPROVAL, job.AWAITING_APPROVAL)
    assert w._ledger.has_run("worklog_daily:timesheets", Worker.scheduled_for(cfg, DAILY, THU))


def test_a_failing_timesheet_read_is_a_failed_run_with_the_reason(db):
    w, cfg = worker(db, reader(None))
    result = w.execute("timesheets", DAILY, THU)
    assert result.status == job.FAILED and "Microsoft refused access" in result.detail
    assert w._alert_store.failure_for("worklog_daily:timesheets", Worker.scheduled_for(cfg, DAILY, THU)) is not None


def test_the_scheduler_has_both_jobs_for_the_timesheet_report(db):
    w, _ = worker(db, reader([]))
    assert {"worklog_daily:timesheets", "worklog_weekly:timesheets"} <= {j.id for j in w.scheduler().get_jobs()}


def test_check_says_where_the_timesheets_come_from():
    folder = "\n".join(Worker.describe_runtimes([ProjectRuntime(config(), None, None)]))
    assert "Timesheet activity report from the folder data/samples: daily at 17:30 on Mon, Tue, Wed, Thu, Fri; weekly on Fri at 17:45" in folder
    graph_cfg = config(timesheets={"template": LAYOUT, "graph": {"people": ["a@x.invalid", "b@x.invalid"]}})
    assert "Timesheet activity report from the OneDrive of 2 people:" in "\n".join(Worker.describe_runtimes([ProjectRuntime(graph_cfg, None, None)]))


# ---- building the reader


def test_a_folder_source_reads_from_the_folder_under_the_base_directory(tmp_path):
    (tmp_path / "config" / "timesheets").mkdir(parents=True)
    (tmp_path / "config" / "timesheets" / "monthly-employee-timesheet.yaml").write_text((REPO / LAYOUT).read_text(), encoding="utf-8")
    (tmp_path / "sheets").mkdir()
    (tmp_path / "sheets" / "Timesheet - Ann.xlsx").write_bytes(timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]))
    rd = build_sources(config(timesheets={"template": LAYOUT, "folder": "sheets"}), EnvSecretProvider({}), base_dir=tmp_path)
    assert isinstance(rd, TimesheetReader) and isinstance(rd._library, LocalLibrary)
    assert [e.identity_display for e in rd.read(THU, THU, now=NOW).entries] == ["Ann Perera"]


def graph_config(**extra):
    return config(timesheets={"template": LAYOUT, "graph": {"people": ["a@x.invalid"]}}, **extra)


def test_a_onedrive_source_signs_in_as_the_app_with_the_three_secrets():
    secrets = EnvSecretProvider({"GRAPH_APP_TENANT_ID": "t", "GRAPH_APP_CLIENT_ID": "c", "GRAPH_APP_CLIENT_SECRET": "s"})
    rd = build_sources(graph_config(), secrets, base_dir=REPO)
    assert isinstance(rd._library, GraphLibrary) and rd._issues is None


def test_the_tenant_falls_back_to_the_one_p1_already_has():
    rd = build_sources(graph_config(), EnvSecretProvider({"AZURE_TENANT_ID": "t", "GRAPH_APP_CLIENT_ID": "c", "GRAPH_APP_CLIENT_SECRET": "s"}), base_dir=REPO)
    assert isinstance(rd._library, GraphLibrary)


@pytest.mark.parametrize(
    ("present", "missing"),
    [({"GRAPH_APP_TENANT_ID": "t", "GRAPH_APP_CLIENT_SECRET": "s"}, "GRAPH_APP_CLIENT_ID"), ({"GRAPH_APP_TENANT_ID": "t", "GRAPH_APP_CLIENT_ID": "c"}, "GRAPH_APP_CLIENT_SECRET"), ({"GRAPH_APP_CLIENT_ID": "c", "GRAPH_APP_CLIENT_SECRET": "s"}, "AZURE_TENANT_ID")],
)
def test_a_missing_app_secret_is_named_so_the_project_cannot_start_and_says_why(present, missing):
    source, problem = try_build_sources(graph_config(), EnvSecretProvider(present), base_dir=REPO)
    assert source is None and missing in problem


def test_pbis_are_looked_up_in_jira_when_the_file_has_a_jira_section_and_not_when_switched_off():
    secrets = EnvSecretProvider({"JIRA_EMAIL": "e@x.invalid", "JIRA_API_TOKEN": "t"})
    on = build_sources(config(jira={"base_url": "https://j.example.invalid"}), secrets, base_dir=REPO)
    assert isinstance(on._issues, JiraIssueLookup)
    off = build_sources(config(jira={"base_url": "https://j.example.invalid"}, timesheets={"template": LAYOUT, "folder": "x", "jira_lookup": False}), secrets, base_dir=REPO)
    assert off._issues is None


def test_a_missing_layout_file_stops_that_project_with_a_reason(tmp_path):
    source, problem = try_build_sources(config(), EnvSecretProvider({}), base_dir=tmp_path)
    assert source is None and "cannot read" in problem


def test_missing_secret_error_is_a_value_the_project_loader_understands():
    assert issubclass(MissingSecretError, Exception)


# ---- the command


def cli(tmp_path, monkeypatch, *args):
    folder = tmp_path / "config" / "projects"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "t.yaml").write_text(yaml.safe_dump(data()), encoding="utf-8")
    from worklog import cli as cli_module

    rd = reader([found("Ann Perera", [row(22, 8, "Work", "RSA-42")])])
    monkeypatch.setattr(cli_module, "try_build_sources", lambda config, secrets, base_dir: (rd, None))
    out: list[str] = []
    code = main(list(args), secrets=EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: NOW, block=False, print_fn=out.append)
    return code, "\n".join(out)


def test_check_lists_the_timesheet_report(tmp_path, monkeypatch):
    code, text = cli(tmp_path, monkeypatch, "--check")
    assert code == 0 and "timesheets (Asia/Colombo): sources ready" in text and "Timesheet activity report from the folder data/samples" in text


def test_once_makes_the_timesheet_report_and_prints_it_without_posting(tmp_path, monkeypatch):
    code, text = cli(tmp_path, monkeypatch, "--once", "--project", "timesheets", "--kind", "daily", "--date", "2026-10-22")
    assert code == 0 and "awaiting_approval: awaiting human approval" in text and "**Timesheet activity: Thu 22 Oct**" in text and "Ann Perera" in text
