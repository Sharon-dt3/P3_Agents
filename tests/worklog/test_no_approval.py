from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest
import yaml
from spine.approval.proposals import APPLIED, PENDING, ProposalStore

from p1.storage.db import init_db
from worklog import activity_job, job
from worklog.audit import read_audit
from worklog.cli import main
from worklog.config import ConfigError, parse_project_config
from worklog.jira_activity import ActivitySummary
from worklog.models import SourceProblem
from worklog.runner import ProjectRuntime, RunLedger, Worker
from worklog.secrets import EnvSecretProvider
from worklog.sources import SourceResult
from worklog.testing import RecordingPublisher, make_entry, project_data

COLOMBO = ZoneInfo("Asia/Colombo")
NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)
THU, FRI = date(2026, 10, 22), date(2026, 10, 23)
AUTO = "system:auto-approve"


def activity_config(**publish):
    return parse_project_config(
        {
            "project_id": "jira-activity",
            "report": "jira_activity",
            "timezone": "Asia/Colombo",
            "jira": {"base_url": "https://dt3.example.invalid"},
            "publish": {"target_channel_id": "activity-channel", **publish},
        }
    )


class Reader:
    def read(self, first_day, last_day, *, now, only=()):
        return ActivitySummary(first_day, last_day, THU, now, "dt3.example.invalid", "Asia/Colombo", [], [], None)


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


def actions(db, pid):
    return [(r["actor"], r["action"]) for r in read_audit(db, pid)]


# ---- the setting


def test_approval_is_required_unless_the_file_says_otherwise():
    assert activity_config().require_approval is True
    assert activity_config(require_approval=True).require_approval is True
    assert activity_config(require_approval=False).require_approval is False


@pytest.mark.parametrize("value", ["no", "false", 0, 1, None, []])
def test_require_approval_must_be_true_or_false(value):
    with pytest.raises(ConfigError, match="'require_approval' must be true or false"):
        activity_config(require_approval=value)


# ---- publishing without a person


def test_without_approval_the_first_report_is_posted_at_once_and_the_trail_says_it_was_automatic(db):
    posts = RecordingPublisher()
    result = activity_job.run_activity_daily(activity_config(require_approval=False), Reader(), THU, publisher=posts, db_path=db, now=NOW)
    assert result.status == job.PUBLISHED
    assert [c for c, _ in posts.posts] == ["activity-channel"]
    assert ProposalStore(db).get(result.proposal_id).status == APPLIED
    assert actions(db, result.proposal_id) == [("agent", "proposal.created"), (AUTO, "proposal.approved"), ("agent", "proposal.sent")]


def test_the_weekly_report_is_posted_without_approval_too(db):
    posts = RecordingPublisher()
    result = activity_job.run_activity_weekly(activity_config(require_approval=False), Reader(), FRI, publisher=posts, db_path=db, now=NOW)
    assert result.status == job.PUBLISHED and len(posts.posts) == 1


def test_by_default_nothing_is_posted_without_a_person(db):
    posts = RecordingPublisher()
    result = activity_job.run_activity_daily(activity_config(), Reader(), THU, publisher=posts, db_path=db, now=NOW)
    assert result.status == job.AWAITING_APPROVAL and posts.posts == []


def test_running_again_does_not_post_a_second_time(db):
    posts = RecordingPublisher()
    cfg = activity_config(require_approval=False)
    activity_job.run_activity_daily(cfg, Reader(), THU, publisher=posts, db_path=db, now=NOW)
    again = activity_job.run_activity_daily(cfg, Reader(), THU, publisher=posts, db_path=db, now=NOW)
    assert again.status == job.ALREADY_PUBLISHED and len(posts.posts) == 1


def test_a_report_made_up_more_than_six_hours_late_still_waits_for_a_person(db):
    posts = RecordingPublisher()
    result = activity_job.run_activity_daily(activity_config(require_approval=False), Reader(), THU, publisher=posts, db_path=db, now=NOW, allow_auto_approve=False)
    assert result.status == job.AWAITING_APPROVAL and posts.posts == []
    assert ProposalStore(db).get(result.proposal_id).status == PENDING


def test_the_worker_holds_a_late_make_up_even_when_no_approval_is_needed(db):
    cfg = activity_config(require_approval=False)
    armed = datetime(2026, 10, 19, 0, 0, tzinfo=COLOMBO)
    now = datetime(2026, 10, 21, 8, 0, tzinfo=COLOMBO)  # Tuesday's 17:30 report is 14.5 hours overdue
    posts = RecordingPublisher()
    worker = Worker([ProjectRuntime(cfg, Reader(), None)], publisher=posts, db_path=db, ledger=RunLedger(db, now=armed), now_fn=lambda: now)
    done = worker.catch_up()
    assert [(m.kind, m.day.isoformat(), r.status) for m, r in done] == [("daily", "2026-10-20", job.AWAITING_APPROVAL)]
    assert posts.posts == []


def test_a_work_record_report_with_unreadable_records_waits_even_when_no_approval_is_needed(db):
    class Source:
        name = "mock"

        def read(self, project_id, first_day, last_day):
            return SourceResult([make_entry("acc-ann", date(2026, 10, 12), 480)], [SourceProblem("excel", "x.xlsx, row 4", "the date has no year")])

    cfg = parse_project_config(project_data(publish={"target_channel_id": "c", "require_approval": False}))
    posts = RecordingPublisher()
    result = job.run_daily_report(cfg, Source(), date(2026, 10, 12), publisher=posts, db_path=db)
    assert result.status == job.AWAITING_APPROVAL and result.incomplete and posts.posts == []


def test_a_complete_work_record_report_is_posted_without_approval_when_the_file_says_so(db):
    class Source:
        name = "mock"

        def fetch(self, project_id, first_day, last_day):
            return [make_entry("acc-ann", date(2026, 10, 12), 480)]

    cfg = parse_project_config(project_data(publish={"target_channel_id": "c", "require_approval": False}))
    posts = RecordingPublisher()
    result = job.run_daily_report(cfg, Source(), date(2026, 10, 12), publisher=posts, db_path=db)
    assert result.status == job.PUBLISHED and len(posts.posts) == 1


# ---- saying it out loud


def test_check_says_that_no_approval_is_needed():
    text = "\n".join(Worker.describe_runtimes([ProjectRuntime(activity_config(require_approval=False), Reader(), None)]))
    assert "NO APPROVAL NEEDED: reports are posted as soon as they are made (one that is more than 6 hours late still waits for a person)" in text
    assert "NO APPROVAL" not in "\n".join(Worker.describe_runtimes([ProjectRuntime(activity_config(), Reader(), None)]))


def run_cli(tmp_path, monkeypatch, *args, require_approval):
    folder = tmp_path / "config" / "projects"
    folder.mkdir(parents=True, exist_ok=True)
    data = {
        "project_id": "jira-activity",
        "report": "jira_activity",
        "timezone": "Asia/Colombo",
        "jira": {"base_url": "https://dt3.example.invalid"},
        "publish": {"target_channel_id": "activity-channel", "require_approval": require_approval},
    }
    (folder / "a.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    from worklog import cli

    class Quiet:
        def post_channel_message(self, channel_id, content):
            return "ok"

    monkeypatch.setattr(cli, "try_build_sources", lambda config, secrets, base_dir: (Reader(), None))
    monkeypatch.setattr(cli, "build_publisher", lambda kind, shadow_path: Quiet())
    out: list[str] = []
    code = main(list(args), secrets=EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: NOW, block=False, print_fn=out.append)
    return code, "\n".join(out)


def test_starting_for_teams_warns_which_reports_post_without_approval(tmp_path, monkeypatch):
    code, text = run_cli(tmp_path, monkeypatch, "--publisher", "teams", require_approval=False)
    assert code == 0 and "WARNING: no person approves reports for jira-activity; they are posted to Teams as soon as they are made." in text


def test_starting_in_shadow_mode_or_with_approval_gives_no_such_warning(tmp_path, monkeypatch):
    assert "WARNING: no person approves" not in run_cli(tmp_path, monkeypatch, require_approval=False)[1]
    assert "WARNING: no person approves" not in run_cli(tmp_path, monkeypatch, "--publisher", "teams", require_approval=True)[1]
