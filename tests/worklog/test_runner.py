from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from spine.approval.proposals import PENDING, ProposalStore

from p1.storage.db import init_db
from worklog import job, runner
from worklog.config import parse_project_config
from worklog.runner import DAILY, WEEKLY, ProjectRuntime, RunLedger, Worker
from worklog.sources import SourceError
from worklog.testing import RecordingPublisher, make_entry, project_data

COLOMBO = ZoneInfo("Asia/Colombo")
NEW_YORK = ZoneInfo("America/New_York")


def at(year, month, day, hour=0, minute=0, tz=COLOMBO) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=tz)


class FixedSource:
    name = "mock"

    def __init__(self, entries=None):
        self.entries = entries if entries is not None else [make_entry(day=date(2026, 10, 14))]

    def fetch(self, project_id, first_day, last_day):
        return [e for e in self.entries if first_day <= e.work_date <= last_day]


class BrokenSource:
    name = "jira"

    def fetch(self, project_id, first_day, last_day):
        raise SourceError("401 unauthorized")


class ExplodingSource:
    name = "excel"

    def fetch(self, project_id, first_day, last_day):
        raise RuntimeError("a bug nobody expected")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


def runtime(project_id="a", source=None, problem=None, **overrides) -> ProjectRuntime:
    cfg = parse_project_config(project_data(project_id=project_id, **overrides))
    return ProjectRuntime(cfg, source if (source is not None or problem) else FixedSource(), problem)


def worker(db, runtimes, *, armed, now, publisher=None, catch_up_hours=72):
    clock = {"now": now}
    w = Worker(
        runtimes,
        publisher=publisher or RecordingPublisher(),
        db_path=db,
        ledger=RunLedger(db, now=armed),
        catch_up_hours=catch_up_hours,
        now_fn=lambda: clock["now"],
    )
    return w, clock


def test_the_ledger_arms_once_and_remembers_when(db):
    first = RunLedger(db, now=at(2026, 10, 14, 10))
    assert first.just_armed
    second = RunLedger(db, now=at(2026, 10, 20, 10))
    assert not second.just_armed
    assert second.armed_at == first.armed_at


def test_nothing_is_made_up_before_the_ledger_existed(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 15, 20), now=at(2026, 10, 15, 20))
    assert w.make_ups() == []


def test_only_the_latest_missed_run_of_each_job_is_made_up(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20))
    ups = {(m.kind, m.day) for m in w.make_ups()}
    assert ups == {(DAILY, date(2026, 10, 15))}  # Thursday's, not Wednesday's as well


def test_a_run_is_not_made_up_before_it_is_due(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 17, 0))
    assert {(m.kind, m.day) for m in w.make_ups()} == {(DAILY, date(2026, 10, 14))}


def test_the_weekly_report_is_made_up_on_the_weekend_with_the_friday_daily(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 12, 8), now=at(2026, 10, 17, 12))
    assert {(m.kind, m.day) for m in w.make_ups()} == {(DAILY, date(2026, 10, 16)), (WEEKLY, date(2026, 10, 16))}


def test_a_weekend_day_is_never_made_up(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 12, 8), now=at(2026, 10, 18, 12))  # Sunday
    assert all(m.day.weekday() < 5 for m in w.make_ups())


def test_a_run_older_than_the_lookback_is_not_made_up(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 12, 8), now=at(2026, 10, 22, 20))
    kinds = {m.kind for m in w.make_ups()}
    assert kinds == {DAILY}  # Friday 16th's weekly report is about 146h old; this week's is not yet due


def test_a_run_that_is_done_is_not_made_up_again(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20))
    (up,) = w.make_ups()
    w.execute(up.project_id, up.kind, up.day)
    assert w.make_ups() == []


def test_a_failed_run_is_tried_again_at_the_next_start(db):
    w, _ = worker(db, [runtime(source=BrokenSource())], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20))
    (up,) = w.make_ups()
    result = w.execute(up.project_id, up.kind, up.day)
    assert result.status == job.FAILED
    assert len(w.make_ups()) == 1


def test_a_run_more_than_six_hours_late_is_never_auto_approved(db, monkeypatch):
    seen = []

    def spy(config, source, day, **kwargs):
        seen.append((day, kwargs["allow_auto_approve"]))
        return job.JobResult(config.project_id, day.isoformat(), job.AWAITING_APPROVAL, "x")

    monkeypatch.setattr(runner.job, "run_daily_report", spy)
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20))  # 2.5h late
    w.catch_up()
    w2, _ = worker(db, [runtime(project_id="b")], armed=at(2026, 10, 14, 10), now=at(2026, 10, 16, 8))  # 14.5h late
    w2.catch_up()
    assert seen == [(date(2026, 10, 15), True), (date(2026, 10, 15), False)]


def test_a_late_make_up_waits_for_a_person_even_when_the_project_auto_approves(db):
    pub = RecordingPublisher()
    cfg = {"publish": {"target_channel_id": "c", "auto_approve_after_first": True}}
    rt = runtime(**cfg)
    w, clock = worker(db, [rt], armed=at(2026, 10, 12, 8), now=at(2026, 10, 13, 18), publisher=pub)
    first = w.execute("a", DAILY, date(2026, 10, 13))
    ProposalStore(db).approve(first.proposal_id, approver_id="lead@example.invalid")
    w.execute("a", DAILY, date(2026, 10, 13))  # sent, so auto-approval is now allowed
    assert len(pub.posts) == 1
    clock["now"] = at(2026, 10, 15, 8)  # Thursday morning: Wednesday's 17:30 run was missed, 14.5h late
    (result,) = [r for m, r in w.catch_up() if m.kind == DAILY]
    assert result.status == job.AWAITING_APPROVAL
    assert len(pub.posts) == 1


def test_a_project_that_cannot_start_reports_why_and_posts_nothing(db):
    pub = RecordingPublisher()
    broken = runtime(project_id="broken", problem="the secret JIRA_API_TOKEN is not set")
    w, _ = worker(db, [broken], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20), publisher=pub)
    result = w.execute("broken", DAILY, date(2026, 10, 15))
    assert result.status == job.FAILED
    assert "JIRA_API_TOKEN" in result.detail
    assert pub.posts == []


def test_an_unexpected_error_in_one_project_is_caught_logged_and_isolated(db, caplog):
    w, _ = worker(db, [runtime("bad", source=ExplodingSource()), runtime("good")], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20))
    with caplog.at_level(logging.ERROR):
        bad = w.execute("bad", DAILY, date(2026, 10, 15))
        good = w.execute("good", DAILY, date(2026, 10, 15))
    assert bad.status == job.FAILED
    assert "unexpected error" in bad.detail
    assert "project bad" in caplog.text
    assert good.status == job.AWAITING_APPROVAL


def test_one_projects_failing_source_does_not_stop_another_in_a_make_up(db):
    w, _ = worker(db, [runtime("down", source=BrokenSource()), runtime("up")], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20))
    results = {m.project_id: r.status for m, r in w.catch_up()}
    assert results == {"down": job.FAILED, "up": job.AWAITING_APPROVAL}


def test_fire_uses_today_in_the_projects_own_timezone(db):
    now = datetime(2026, 10, 12, 23, 30, tzinfo=timezone.utc)  # already Tuesday 13 Oct in Colombo
    w, _ = worker(db, [runtime(source=FixedSource([make_entry(day=date(2026, 10, 13))]))], armed=at(2026, 10, 1), now=now)
    result = w.fire("a", DAILY)
    assert result.day == "2026-10-13"
    assert "Tue 13 Oct" in ProposalStore(db).get(result.proposal_id).payload["content"]


def test_the_scheduler_has_a_daily_and_a_weekly_job_per_project_each_in_its_own_timezone(db):
    colombo = runtime("colombo")
    new_york = runtime("new-york", timezone="America/New_York", schedule={"daily_report_time": "16:00", "weekly_report_day": "Thu", "weekly_report_time": "16:30"})
    w, _ = worker(db, [colombo, new_york], armed=at(2026, 10, 1), now=at(2026, 10, 12, 8))
    jobs = {j.id: j for j in w.scheduler().get_jobs()}
    assert sorted(jobs) == ["worklog_daily:colombo", "worklog_daily:new-york", "worklog_health", "worklog_retry", "worklog_weekly:colombo", "worklog_weekly:new-york"]
    daily_ny = str(jobs["worklog_daily:new-york"].trigger)
    assert "hour='16'" in daily_ny and "minute='0'" in daily_ny
    assert str(jobs["worklog_daily:new-york"].trigger.timezone) == "America/New_York"
    assert str(jobs["worklog_daily:colombo"].trigger.timezone) == "Asia/Colombo"
    assert "day_of_week='thu'" in str(jobs["worklog_weekly:new-york"].trigger)
    assert "day_of_week='fri'" in str(jobs["worklog_weekly:colombo"].trigger)
    assert jobs["worklog_daily:colombo"].kwargs == {"project_id": "colombo", "kind": DAILY}
    assert jobs["worklog_weekly:colombo"].kwargs == {"project_id": "colombo", "kind": WEEKLY}


def test_a_late_scheduled_fire_is_still_tolerated_for_hours(db):
    w, _ = worker(db, [runtime()], armed=at(2026, 10, 1), now=at(2026, 10, 12, 8))
    assert all(j.misfire_grace_time == 6 * 3600 for j in w.scheduler().get_jobs() if j.id != "worklog_health")


def test_two_projects_in_different_timezones_each_make_up_by_their_own_clock(db):
    new_york = runtime("ny", timezone="America/New_York")
    colombo = runtime("co")
    now = datetime(2026, 10, 15, 14, 0, tzinfo=timezone.utc)  # 19:30 Colombo, 10:00 New York on Thursday
    w, _ = worker(db, [colombo, new_york], armed=datetime(2026, 10, 14, 0, 0, tzinfo=timezone.utc), now=now)
    by_project = {m.project_id: m.day for m in w.make_ups() if m.kind == DAILY}
    assert by_project == {"co": date(2026, 10, 15), "ny": date(2026, 10, 14)}  # New York's Thursday 16:00 is hours away


def test_the_description_names_a_project_that_cannot_start(db):
    lines = Worker.describe_runtimes([runtime("fine"), runtime("broken", problem="the secret X is not set")])
    assert any("fine" in line and "sources ready" in line for line in lines)
    assert any("broken" in line and "CANNOT START: the secret X is not set" in line for line in lines)


def test_a_clock_a_day_later_still_finds_the_same_project_runs_idempotent(db):
    pub = RecordingPublisher()
    w, clock = worker(db, [runtime()], armed=at(2026, 10, 14, 10), now=at(2026, 10, 15, 20), publisher=pub)
    w.catch_up()
    pending = ProposalStore(db).list_by_status(PENDING)
    w.catch_up()  # nothing new is due, so nothing new is made
    assert len(ProposalStore(db).list_by_status(PENDING)) == len(pending)
    assert pub.posts == []
    assert clock["now"] - at(2026, 10, 14, 10) < timedelta(days=3)


# --- retrying while the worker runs: a report that failed or was slept through is made without a restart -------------------------------------


class Recovering(FixedSource):
    """Cannot be reached until it is mended, like a laptop with no network."""

    def __init__(self):
        super().__init__()
        self.down = True

    def fetch(self, project_id, first_day, last_day):
        if self.down:
            raise SourceError("could not reach the server (ConnectError)")
        return super().fetch(project_id, first_day, last_day)


def automatic_worker(db, source, *, now):
    publisher = RecordingPublisher()
    w, clock = worker(db, [runtime(source=source, publish={"target_channel_id": "summary-channel", "require_approval": False})], armed=at(2026, 10, 14, 10), now=now, publisher=publisher)
    return w, clock, publisher


def test_a_failed_report_is_retried_and_posted_once_its_source_can_be_read_again(db):
    source = Recovering()
    w, clock, publisher = automatic_worker(db, source, now=at(2026, 10, 14, 17, 30))
    assert w.fire("a", DAILY).status == job.FAILED

    clock["now"] = at(2026, 10, 14, 17, 40)
    assert [r.status for _, r in w.retry_missed()] == [job.FAILED]  # still down: tried, and it will be tried again
    source.down = False
    clock["now"] = at(2026, 10, 14, 17, 50)
    assert [r.status for _, r in w.retry_missed()] == [job.PUBLISHED]
    clock["now"] = at(2026, 10, 14, 18, 0)
    assert w.retry_missed() == []  # done: never made twice
    assert len(publisher.posts) == 1


def test_a_report_the_machine_slept_through_is_made_by_the_retry(db):
    w, _, publisher = automatic_worker(db, FixedSource(), now=at(2026, 10, 14, 19, 0))

    assert [(m.kind, r.status) for m, r in w.retry_missed()] == [(DAILY, job.PUBLISHED)]
    assert len(publisher.posts) == 1


def test_a_report_only_just_due_is_left_to_its_scheduled_run(db):
    w, clock, publisher = automatic_worker(db, FixedSource(), now=at(2026, 10, 14, 17, 32))
    assert w.retry_missed() == [] and publisher.posts == []

    clock["now"] = at(2026, 10, 14, 17, 36)
    assert len(w.retry_missed()) == 1


def test_a_report_retried_more_than_six_hours_late_waits_for_a_person(db):
    w, _, publisher = automatic_worker(db, FixedSource(), now=at(2026, 10, 14, 23, 45))

    assert [r.status for _, r in w.retry_missed()] == [job.AWAITING_APPROVAL]
    assert publisher.posts == []


def test_a_retry_that_blows_up_does_not_stop_the_next_one(db, monkeypatch, caplog):
    w, _, _ = automatic_worker(db, FixedSource(), now=at(2026, 10, 14, 19, 0))
    monkeypatch.setattr(w, "make_ups", lambda now=None: (_ for _ in ()).throw(RuntimeError("the database is locked")))

    assert w.retry_missed() == []
    assert "looking for missed reports raised" in caplog.text


def test_the_retry_runs_on_a_timer_unless_catch_up_is_off(db):
    w, _, _ = automatic_worker(db, FixedSource(), now=at(2026, 10, 14, 12))

    retry = w.scheduler().get_job("worklog_retry")
    assert retry.func == w.retry_missed and retry.trigger.interval == timedelta(minutes=runner.RETRY_MINUTES)
    assert w.scheduler(retry_missed=False).get_job("worklog_retry") is None
