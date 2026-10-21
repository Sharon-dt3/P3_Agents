from __future__ import annotations

from datetime import date

import pytest
from spine.approval.proposals import APPLIED, PENDING, REJECTED, ProposalStore

from p1.storage.db import init_db
from worklog import job
from worklog.config import parse_project_config
from worklog.sources import SourceError
from worklog.testing import (
    FRI,
    MON,
    SAT,
    TUE,
    RecordingPublisher,
    make_entry,
    project_data,
)


class FixedSource:
    name = "mock"

    def __init__(self, entries):
        self.entries = entries

    def fetch(self, project_id, first_day, last_day):
        return [e for e in self.entries if first_day <= e.work_date <= last_day]


class BrokenSource:
    name = "jira"

    def fetch(self, project_id, first_day, last_day):
        raise SourceError("401 unauthorized")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


@pytest.fixture
def publisher():
    return RecordingPublisher()


def run_daily(config, source, publisher, db, day=MON):
    return job.run_daily_report(config, source, day, publisher=publisher, db_path=db)


def approve(db, proposal_id, who="lead@example.invalid"):
    ProposalStore(db).approve(proposal_id, approver_id=who)


def test_a_report_is_proposed_and_not_sent_until_a_person_approves(config, publisher, db):
    result = run_daily(config, FixedSource([make_entry()]), publisher, db)
    assert result.status == job.AWAITING_APPROVAL
    assert publisher.posts == []
    stored = ProposalStore(db).get(result.proposal_id)
    assert stored.status == PENDING
    assert stored.type == job.DAILY_TYPE
    assert stored.payload["target_channel"] == "summary-channel"
    assert "Project P: time recorded" in stored.payload["content"]


def test_after_approval_the_next_run_sends_it_exactly_once(config, publisher, db):
    source = FixedSource([make_entry()])
    first = run_daily(config, source, publisher, db)
    approve(db, first.proposal_id)
    sent = run_daily(config, source, publisher, db)
    assert sent.status == job.PUBLISHED
    assert len(publisher.posts) == 1
    assert publisher.posts[0][0] == "summary-channel"
    again = run_daily(config, source, publisher, db)
    assert again.status == job.ALREADY_PUBLISHED
    assert len(publisher.posts) == 1
    assert ProposalStore(db).get(first.proposal_id).status == APPLIED


def test_a_rejected_report_is_never_sent(config, publisher, db):
    first = run_daily(config, FixedSource([make_entry()]), publisher, db)
    ProposalStore(db).reject(first.proposal_id, approver_id="lead@example.invalid")
    again = run_daily(config, FixedSource([make_entry()]), publisher, db)
    assert again.status == job.REJECTED_STATUS
    assert publisher.posts == []
    assert ProposalStore(db).get(first.proposal_id).status == REJECTED


def test_a_pending_report_is_refreshed_with_late_records(config, publisher, db):
    first = run_daily(config, FixedSource([make_entry("acc-ann", MON, 240)]), publisher, db)
    second = run_daily(config, FixedSource([make_entry("acc-ann", MON, 240), make_entry("acc-ann", MON, 240, description="PROJ-2 Late")]), publisher, db)
    assert second.proposal_id == first.proposal_id
    content = ProposalStore(db).get(first.proposal_id).payload["content"]
    assert "- **Ann**: 8h of 8h" in content
    assert "PROJ-2 Late" in content


def test_the_proposal_cites_the_records_it_shows(config, publisher, db):
    result = run_daily(config, FixedSource([make_entry(entry_id="e1"), make_entry("acc-stranger", entry_id="e2")]), publisher, db)
    assert list(ProposalStore(db).get(result.proposal_id).source_refs) == ["jira:e1", "jira:e2"]


def test_a_non_working_day_makes_no_report(config, publisher, db):
    result = run_daily(config, FixedSource([make_entry(day=SAT)]), publisher, db, day=SAT)
    assert result.status == job.SKIPPED_NON_WORKING_DAY
    assert result.proposal_id is None
    assert ProposalStore(db).list_by_status(PENDING) == []


def test_an_unreadable_source_posts_nothing_and_does_not_say_nobody_recorded(config, publisher, db):
    result = run_daily(config, BrokenSource(), publisher, db)
    assert result.status == job.FAILED
    assert "401 unauthorized" in result.detail
    assert "nothing was posted" in result.detail
    assert publisher.posts == []
    assert ProposalStore(db).list_by_status(PENDING) == []


def test_a_failure_on_a_later_run_does_not_disturb_an_existing_proposal(config, publisher, db):
    first = run_daily(config, FixedSource([make_entry()]), publisher, db)
    failed = run_daily(config, BrokenSource(), publisher, db)
    assert failed.status == job.FAILED
    assert ProposalStore(db).get(first.proposal_id).status == PENDING


def test_every_report_needs_a_person_by_default(config, publisher, db):
    day_one = run_daily(config, FixedSource([make_entry()]), publisher, db, day=MON)
    approve(db, day_one.proposal_id)
    run_daily(config, FixedSource([make_entry()]), publisher, db, day=MON)
    day_two = run_daily(config, FixedSource([make_entry(day=TUE)]), publisher, db, day=TUE)
    assert day_two.status == job.AWAITING_APPROVAL
    assert len(publisher.posts) == 1


def test_auto_approval_after_the_first_report_only_when_the_project_turns_it_on(publisher, db):
    config = parse_project_config(project_data(publish={"target_channel_id": "summary-channel", "auto_approve_after_first": True}))
    day_one = run_daily(config, FixedSource([make_entry()]), publisher, db, day=MON)
    assert day_one.status == job.AWAITING_APPROVAL  # the very first report always waits for a person
    approve(db, day_one.proposal_id)
    run_daily(config, FixedSource([make_entry()]), publisher, db, day=MON)
    day_two = run_daily(config, FixedSource([make_entry(day=TUE)]), publisher, db, day=TUE)
    assert day_two.status == job.PUBLISHED
    assert ProposalStore(db).get(day_two.proposal_id).approver_id == job.AUTO_APPROVE_APPROVER_ID
    assert len(publisher.posts) == 2


def test_the_weekly_report_covers_monday_to_the_given_day_under_its_own_key(config, publisher, db):
    source = FixedSource([make_entry("acc-ann", MON, 480), make_entry("acc-ann", FRI, 480)])
    result = job.run_weekly_report(config, source, FRI, publisher=publisher, db_path=db)
    assert result.status == job.AWAITING_APPROVAL
    assert result.day == MON.isoformat()
    stored = ProposalStore(db).get(result.proposal_id)
    assert stored.type == job.WEEKLY_TYPE
    assert stored.idempotency_key == "p:2026-10-12:worklog_weekly_publish"
    assert "time recorded, Mon 12 Oct to Fri 16 Oct" in stored.payload["content"]
    daily = run_daily(config, source, publisher, db, day=FRI)
    assert daily.proposal_id != result.proposal_id


def test_the_weekly_report_also_stops_on_a_failed_source(config, publisher, db):
    result = job.run_weekly_report(config, BrokenSource(), FRI, publisher=publisher, db_path=db)
    assert result.status == job.FAILED
    assert publisher.posts == []


def test_the_same_week_run_twice_is_one_proposal(config, publisher, db):
    source = FixedSource([make_entry()])
    a = job.run_weekly_report(config, source, FRI, publisher=publisher, db_path=db)
    b = job.run_weekly_report(config, source, date(2026, 10, 16), publisher=publisher, db_path=db)
    assert a.proposal_id == b.proposal_id
    assert len(ProposalStore(db).list_by_status(PENDING)) == 1
