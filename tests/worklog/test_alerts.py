from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from spine.approval.proposals import APPLIED, APPROVED, ProposalStore

from p1.storage.db import init_db
from worklog import alerts as alerting
from worklog import approval
from worklog.config import ConfigError, parse_project_config
from worklog.runner import DAILY, WEEKLY, ProjectRuntime, RunLedger, Worker
from worklog.sources import SourceError
from worklog.testing import FRI, WED, RecordingPublisher, make_entry, project_data

COLOMBO = ZoneInfo("Asia/Colombo")


def at(year, month, day, hour=0, minute=0, tz=COLOMBO) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=tz)


class FixedSource:
    name = "mock"

    def fetch(self, project_id, first_day, last_day):
        return [make_entry("acc-ann", WED, 480), make_entry("acc-bob", WED, 300, source="excel", description="Bob's secret task")]


class BrokenSource:
    name = "jira"

    def __init__(self, message="401 unauthorized"):
        self.message = message

    def fetch(self, project_id, first_day, last_day):
        raise SourceError(self.message)


class FailingPublisher:
    def __init__(self):
        self.calls = 0

    def post_channel_message(self, channel_id, content):
        self.calls += 1
        raise RuntimeError("the flow said no: https://prod.example.invalid/workflows/abc?sig=SECRET")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


@pytest.fixture
def log_path(tmp_path):
    return tmp_path / "alerts.log"


def runtime(project_id="a", source=None, **overrides) -> ProjectRuntime:
    cfg = parse_project_config(project_data(project_id=project_id, **overrides))
    return ProjectRuntime(cfg, source if source is not None else FixedSource(), None)


def build(db, log_path, runtimes, *, now, armed=None, publisher=None):
    clock = {"now": now}
    delivery = alerting.AlertDelivery(alerting.AlertStore(db), log_path, publisher)
    w = Worker(
        runtimes,
        publisher=RecordingPublisher(),
        db_path=db,
        ledger=RunLedger(db, now=armed or at(2026, 10, 1)),
        now_fn=lambda: clock["now"],
        alert_delivery=delivery,
    )
    return w, clock


def stamp_created(db, proposal_id, when: datetime) -> None:
    """The proposal store stamps a report with the real clock, not the test's, so a test sets it to when the report was 'made'."""
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE proposals SET created_at = ? WHERE id = ?", (when.isoformat(), proposal_id))
        conn.commit()


def kinds(w) -> list[str]:
    return sorted(a.kind for a in w.health_alerts())


# ---- a run that failed


def test_a_failed_run_is_announced_at_once_with_its_reason(db, log_path):
    posts = RecordingPublisher()
    w, clock = build(db, log_path, [runtime(source=BrokenSource(), alerts={"channel": "ops-channel"})], now=at(2026, 10, 14, 9), publisher=posts)
    clock["now"] = at(2026, 10, 14, 17, 30)
    result = w.fire("a", DAILY)
    assert result.status == "failed"
    assert len(posts.posts) == 1
    channel, text = posts.posts[0]
    assert channel == "ops-channel"
    assert "the daily report for a did not run" in text
    assert "401 unauthorized" in text
    assert "Nothing was posted" in text
    assert "--once --project a --kind daily --date 2026-10-14" in text
    assert "2026-10-14 17:30 (Asia/Colombo)" in text
    assert "did not run" in log_path.read_text(encoding="utf-8")


def test_a_problem_is_announced_once_however_often_it_is_checked(db, log_path):
    posts = RecordingPublisher()
    w, clock = build(db, log_path, [runtime(source=BrokenSource(), alerts={"channel": "ops-channel"})], now=at(2026, 10, 14, 9), publisher=posts)
    clock["now"] = at(2026, 10, 14, 17, 30)
    w.fire("a", DAILY)
    for minutes in (10, 20, 600):
        clock["now"] = at(2026, 10, 14, 17, 30) + timedelta(minutes=minutes)
        assert w.check_health() == []
    assert len(posts.posts) == 1
    assert log_path.read_text(encoding="utf-8").count("ALERT run_failed") == 1


def test_a_failure_that_is_fixed_stops_being_a_problem(db, log_path):
    rt = runtime(source=BrokenSource())
    w, clock = build(db, log_path, [rt], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    w.fire("a", DAILY)
    assert kinds(w) == ["run_failed"]
    rt.source = FixedSource()
    w.execute("a", DAILY, WED)
    assert w.health_alerts() == []


def test_a_project_that_cannot_start_is_a_failed_run_with_its_reason(db, log_path):
    cfg = parse_project_config(project_data(project_id="a"))
    w, clock = build(db, log_path, [ProjectRuntime(cfg, None, "the Jira token JIRA_API_TOKEN is not set")], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    w.fire("a", DAILY)
    [alert] = [a for a in w.health_alerts() if a.kind == "run_failed"]
    assert "JIRA_API_TOKEN is not set" in alert.text


def test_a_failure_for_one_project_does_not_hide_the_others(db, log_path):
    w, clock = build(db, log_path, [runtime("bad", source=BrokenSource()), runtime("good")], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    w.fire("bad", DAILY)
    w.fire("good", DAILY)
    assert [(a.kind, a.project_id) for a in w.health_alerts()] == [("run_failed", "bad")]


# ---- a run that never happened


def test_a_run_is_not_reported_missed_until_the_grace_period_has_passed(db, log_path):
    w, clock = build(db, log_path, [runtime()], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30) + timedelta(minutes=119)
    assert w.health_alerts() == []
    clock["now"] = at(2026, 10, 14, 17, 30) + timedelta(minutes=120)
    [alert] = w.health_alerts()
    assert alert.kind == "run_missed"
    assert "the daily report for a has not run" in alert.text
    assert "2h 00m later" in alert.text
    assert "--kind daily --date 2026-10-14" in alert.text


def test_the_grace_period_is_the_projects_own_setting(db, log_path):
    w, clock = build(db, log_path, [runtime(alerts={"missed_after_minutes": 30})], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30) + timedelta(minutes=30)
    assert kinds(w) == ["run_missed"]


def test_a_run_that_happened_is_not_missed_even_if_it_is_waiting_for_approval(db, log_path):
    w, clock = build(db, log_path, [runtime()], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    assert w.fire("a", DAILY).status == "awaiting_approval"
    clock["now"] = at(2026, 10, 14, 22)
    assert w.health_alerts() == []


def test_a_project_added_after_a_run_was_due_is_not_late_for_it(db, log_path):
    w, clock = build(db, log_path, [runtime()], now=at(2026, 10, 14, 18))
    clock["now"] = at(2026, 10, 14, 21)
    assert w.health_alerts() == []


def test_nothing_is_reported_for_runs_due_before_the_worker_was_first_started(db, log_path):
    w, clock = build(db, log_path, [runtime()], now=at(2026, 10, 14, 9), armed=at(2026, 10, 14, 18))
    clock["now"] = at(2026, 10, 14, 21)
    assert w.health_alerts() == []


def test_the_weekly_report_is_reported_missed_with_the_right_command(db, log_path):
    w, clock = build(db, log_path, [runtime()], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 16, 17, 30)
    w.fire("a", DAILY)
    clock["now"] = at(2026, 10, 16, 20)
    [alert] = w.health_alerts()
    assert alert.kind == "run_missed"
    assert "the weekly report for a has not run" in alert.text
    assert f"--kind weekly --date {FRI.isoformat()}" in alert.text


def test_a_report_made_the_next_day_is_missed_by_the_next_days_clock(db, log_path):
    rt = runtime(schedule={"report_for": "previous_day", "daily_report_time": "10:00"})
    w, clock = build(db, log_path, [rt], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 23)  # Wednesday's report is due on Thursday, not yet
    assert [a for a in w.health_alerts() if "daily" in a.text] == []
    clock["now"] = at(2026, 10, 15, 12, 30)
    [alert] = [a for a in w.health_alerts() if "daily" in a.text]
    assert "--kind daily --date 2026-10-14" in alert.text
    assert "2026-10-15 10:00 (Asia/Colombo)" in alert.text


def test_a_weekend_is_not_a_missed_run(db, log_path):
    w, clock = build(db, log_path, [runtime()], now=at(2026, 10, 14, 9))
    for day in (WED, date(2026, 10, 15), FRI):
        clock["now"] = at(day.year, day.month, day.day, 17, 30)
        w.fire("a", DAILY)
    clock["now"] = at(2026, 10, 16, 17, 45)
    w.fire("a", WEEKLY)
    clock["now"] = at(2026, 10, 18, 12)  # Sunday
    assert w.health_alerts() == []


# ---- a report nobody decided on


def pending_report(db, log_path, hours_after, **overrides):
    w, clock = build(db, log_path, [runtime(**overrides)], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    result = w.fire("a", DAILY)
    stamp_created(db, result.proposal_id, clock["now"])
    clock["now"] = at(2026, 10, 14, 17, 30) + timedelta(hours=hours_after)
    return w, clock, result.proposal_id


def test_a_report_waiting_less_than_a_day_is_not_reported(db, log_path):
    w, _, _ = pending_report(db, log_path, 23)
    assert w.health_alerts() == []


def test_a_report_waiting_a_day_for_a_decision_is_reported(db, log_path):
    w, _, proposal_id = pending_report(db, log_path, 25)
    [alert] = w.health_alerts()
    assert alert.kind == "waiting_for_approval"
    assert "is waiting for approval" in alert.text
    assert "2026-10-14" in alert.text
    assert proposal_id[:8] in alert.text


def test_the_wait_before_a_report_is_reported_is_the_projects_own_setting(db, log_path):
    w, _, _ = pending_report(db, log_path, 25, alerts={"approval_overdue_hours": 48})
    assert w.health_alerts() == []


def test_a_decision_ends_the_wait(db, log_path):
    w, _, proposal_id = pending_report(db, log_path, 25)
    assert kinds(w) == ["waiting_for_approval"]
    approval.approve_and_send(proposal_id, approver_id="sharon", publisher=RecordingPublisher(), db_path=db, allowed_approvers=())
    assert ProposalStore(db).get(proposal_id).status == APPLIED
    assert w.health_alerts() == []


def test_a_rejection_ends_the_wait_too(db, log_path):
    w, _, proposal_id = pending_report(db, log_path, 25)
    approval.reject(proposal_id, approver_id="sharon", db_path=db, reason="not now", allowed_approvers=())
    assert w.health_alerts() == []


def test_an_approved_report_whose_send_failed_is_reported_as_not_sent(db, log_path):
    w, _, proposal_id = pending_report(db, log_path, 25)
    result = approval.approve_and_send(proposal_id, approver_id="sharon", publisher=FailingPublisher(), db_path=db, allowed_approvers=())
    assert result.outcome == approval.SEND_FAILED
    assert ProposalStore(db).get(proposal_id).status == APPROVED
    [alert] = w.health_alerts()
    assert alert.kind == "approved_not_sent"
    assert "was not sent" in alert.text


# ---- what an alert may say


def test_an_alert_never_carries_a_name_an_hour_count_a_task_or_a_web_address(db, log_path):
    message = "could not reach https://jira.example.invalid/rest/api/3/worklog?since=1 and then 'https://x.example.invalid/y?sig=SECRET' too"
    rts = [runtime("a", source=BrokenSource(message)), runtime("b", alerts={"approval_overdue_hours": 1}), runtime("c")]
    w, clock = build(db, log_path, rts, now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    w.fire("a", DAILY)  # fails, with a reason that carries web addresses
    report = w.fire("b", DAILY)  # a real report: it names Ann and Bob and their hours
    stamp_created(db, report.proposal_id, clock["now"])
    clock["now"] = at(2026, 10, 14, 20, 0)  # b's report has waited over an hour, and c (never fired) is over its grace
    found = w.health_alerts()
    assert {a.kind for a in found} == {"run_failed", "run_missed", "waiting_for_approval"}
    everything = "\n".join(a.text for a in found)
    for forbidden in ("Ann", "Bob", "secret task", "8h", "5h", "480", "300", "https://", "jira.example.invalid", "SECRET"):
        assert forbidden not in everything
    assert "<address removed>" in everything


def test_the_stored_reason_has_no_web_address_either(db, log_path):
    w, clock = build(db, log_path, [runtime(source=BrokenSource("down: https://secret.example.invalid/x?sig=ABC"))], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    w.fire("a", DAILY)
    import sqlite3

    rows = sqlite3.connect(db).execute("SELECT detail FROM worklog_run_errors").fetchall()
    assert rows and all("secret.example.invalid" not in r[0] and "ABC" not in r[0] for r in rows)


# ---- delivery


def one_alert():
    cfg = parse_project_config(project_data(project_id="a"))
    return alerting.failed_alert(cfg, "daily", "2026-10-14", at(2026, 10, 14, 17, 30), "boom")


def test_without_teams_an_alert_is_only_written_to_the_alert_file(db, log_path):
    delivery = alerting.AlertDelivery(alerting.AlertStore(db), log_path, None)
    [outcome] = delivery.deliver([one_alert()], {"a": "ops-channel"}, at(2026, 10, 14, 18))
    assert outcome.logged and outcome.posted is None
    assert "did not run" in log_path.read_text(encoding="utf-8")
    assert delivery.posts_to_teams is False


def test_in_teams_mode_a_project_with_no_alerts_channel_is_logged_and_the_gap_is_named(db, log_path):
    posts = RecordingPublisher()
    delivery = alerting.AlertDelivery(alerting.AlertStore(db), log_path, posts)
    [outcome] = delivery.deliver([one_alert()], {"a": None}, at(2026, 10, 14, 18))
    assert posts.posts == []
    assert outcome.posted is None and "no alerts channel" in outcome.note
    assert "did not run" in log_path.read_text(encoding="utf-8")


def test_a_post_that_fails_is_retried_and_given_up_after_six_tries_with_one_line_in_the_file(db, log_path):
    failing = FailingPublisher()
    delivery = alerting.AlertDelivery(alerting.AlertStore(db), log_path, failing)
    for i in range(10):
        delivery.deliver([one_alert()], {"a": "ops-channel"}, at(2026, 10, 14, 18) + timedelta(minutes=10 * i))
    assert failing.calls == alerting.MAX_POST_ATTEMPTS == 6
    assert log_path.read_text(encoding="utf-8").count("ALERT run_failed") == 1
    row = alerting.AlertStore(db).history()[0]
    assert row["post_attempts"] == 6 and row["posted_at"] is None
    assert "sig=SECRET" not in (row["last_error"] or "") and "prod.example.invalid" not in (row["last_error"] or "")


def test_a_post_that_works_on_a_retry_is_not_posted_again(db, log_path):
    class Flaky:
        def __init__(self):
            self.calls, self.posted = 0, []

        def post_channel_message(self, channel_id, content):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporarily down")
            self.posted.append(content)

    flaky = Flaky()
    delivery = alerting.AlertDelivery(alerting.AlertStore(db), log_path, flaky)
    first = delivery.deliver([one_alert()], {"a": "ops"}, at(2026, 10, 14, 18))
    second = delivery.deliver([one_alert()], {"a": "ops"}, at(2026, 10, 14, 18, 10))
    third = delivery.deliver([one_alert()], {"a": "ops"}, at(2026, 10, 14, 18, 20))
    assert [o.posted for o in first] == [False]
    assert [o.posted for o in second] == [True]
    assert third == []
    assert len(flaky.posted) == 1


def test_a_broken_alert_system_never_stops_the_worker(db, tmp_path):
    folder = tmp_path / "a-folder-not-a-file"
    folder.mkdir()
    w, clock = build(db, folder, [runtime(source=BrokenSource())], now=at(2026, 10, 14, 9))
    clock["now"] = at(2026, 10, 14, 17, 30)
    assert w.fire("a", DAILY).status == "failed"  # the alert could not be written, and the run still returned its result
    assert w.check_health() == []


def test_a_worker_with_no_alert_delivery_still_finds_the_problems(db):
    w = Worker([runtime(source=BrokenSource())], publisher=RecordingPublisher(), db_path=db, ledger=RunLedger(db, now=at(2026, 10, 1)), now_fn=lambda: at(2026, 10, 14, 17, 30))
    w.fire("a", DAILY)
    assert kinds(w) == ["run_failed"]
    assert w.check_health() == []


def test_the_health_job_runs_every_ten_minutes_and_never_overlaps(db, log_path):
    w, _ = build(db, log_path, [runtime()], now=at(2026, 10, 14, 9))
    job = w.scheduler().get_job("worklog_health")
    assert job is not None
    assert job.trigger.interval == timedelta(minutes=10)
    assert job.max_instances == 1


def test_the_health_job_actually_runs_the_health_check(db, log_path):
    w, _ = build(db, log_path, [runtime()], now=at(2026, 10, 14, 9))
    assert w.scheduler().get_job("worklog_health").func == w.check_health


def test_the_same_kind_of_problem_on_another_day_is_announced_again(db, log_path):
    posts = RecordingPublisher()
    w, clock = build(db, log_path, [runtime(alerts={"channel": "ops"})], now=at(2026, 10, 14, 9), publisher=posts)
    clock["now"] = at(2026, 10, 14, 20)
    assert [o.alert.kind for o in w.check_health()] == ["run_missed"]
    clock["now"] = at(2026, 10, 15, 20)  # Thursday's run is now late as well
    assert [o.alert.kind for o in w.check_health()] == ["run_missed"]
    assert len(posts.posts) == 2
    assert "2026-10-14" in posts.posts[0][1] and "2026-10-15" in posts.posts[1][1]


def test_a_failure_on_another_day_is_announced_again(db, log_path):
    posts = RecordingPublisher()
    w, clock = build(db, log_path, [runtime(source=BrokenSource(), alerts={"channel": "ops"})], now=at(2026, 10, 14, 9), publisher=posts)
    for day in (14, 15):
        clock["now"] = at(2026, 10, day, 17, 30)
        w.fire("a", DAILY)
    assert len(posts.posts) == 2


def test_a_failed_alert_hides_a_web_address_even_when_given_one_directly():
    cfg = parse_project_config(project_data(project_id="a"))
    alert = alerting.failed_alert(cfg, "daily", "2026-10-14", at(2026, 10, 14, 17, 30), "see https://secret.example.invalid/x?sig=ABC for more")
    assert "secret.example.invalid" not in alert.text and "ABC" not in alert.text
    assert "<address removed>" in alert.text


def test_a_report_time_with_no_timezone_is_read_as_utc():
    report = approval.ReportSummary("id", "a", "daily", "2026-10-14", "pending", False, "2026-10-14T12:00:00")
    assert alerting._created(report) == datetime(2026, 10, 14, 12, tzinfo=ZoneInfo("UTC"))


def test_describe_says_where_alerts_go_and_when(db, log_path):
    plain = runtime("plain")
    routed = runtime("routed", alerts={"channel": "ops-channel", "missed_after_minutes": 45, "approval_overdue_hours": 12})
    text = "\n".join(Worker.describe_runtimes([plain, routed]))
    assert "alerts go to the alert file only; a missed run is reported after 120 minutes, a report nobody decides on after 24 hours" in text
    assert "alert file and Teams channel ops-channel" in text
    assert "after 45 minutes, a report nobody decides on after 12 hours" in text


# ---- the project file


def test_the_alerts_section_is_optional_and_has_defaults():
    cfg = parse_project_config(project_data())
    assert (cfg.alert_channel_id, cfg.alert_after_minutes, cfg.approval_overdue_hours) == (None, 120, 24)


def test_the_alerts_section_sets_the_channel_and_both_waits():
    cfg = parse_project_config(project_data(alerts={"channel": "ops-channel", "missed_after_minutes": 30, "approval_overdue_hours": 6}))
    assert (cfg.alert_channel_id, cfg.alert_after_minutes, cfg.approval_overdue_hours) == ("ops-channel", 30, 6)


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ({"chanel": "x"}, "unknown setting 'chanel'"),
        ({"missed_after_minutes": 5}, "'missed_after_minutes' must be a whole number between 15 and 1440"),
        ({"missed_after_minutes": 2000}, "between 15 and 1440"),
        ({"missed_after_minutes": "soon"}, "whole number"),
        ({"approval_overdue_hours": 0}, "'approval_overdue_hours' must be a whole number between 1 and 720"),
        ({"channel": ""}, "'channel' must be text"),
        ({"channel": True}, "'channel' must be text"),
        (["ops"], "must be a mapping"),
    ],
)
def test_a_bad_alerts_section_is_refused_with_the_reason(section, message):
    with pytest.raises(ConfigError, match=message):
        parse_project_config(project_data(alerts=section))
