"""
DEB's kill switch (PL-04, ADR-020) in the Jira worklog agent: while the flag file is there no report and no alert
is posted, nothing is marked done or failed (so the report is made up when it is released, and nothing is lost),
and a person approving on the page approves nothing. Stand-in files in a temporary folder; the real flag is never read.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from spine.approval.kill_switch import KILL_SWITCH_VARIABLE
from spine.approval.proposals import APPLIED, APPROVED, PENDING, ProposalStore

from p1.storage.db import init_db
from worklog import alerts as alerting
from worklog import approval, job
from worklog.config import parse_project_config
from worklog.runner import DONE_STATUSES
from worklog.testing import MON, RecordingPublisher, make_entry, project_data


class FixedSource:
    name = "mock"

    def fetch(self, project_id, first_day, last_day):
        return [e for e in [make_entry()] if first_day <= e.work_date <= last_day]


@pytest.fixture(autouse=True)
def _not_inherited(monkeypatch):
    monkeypatch.delenv(KILL_SWITCH_VARIABLE, raising=False)


@pytest.fixture
def flag(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "kill_switch.json"
    monkeypatch.setenv(KILL_SWITCH_VARIABLE, str(path))
    return path


def press(flag: Path) -> None:
    flag.write_text(json.dumps({"by": "someone"}), encoding="utf-8")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


@pytest.fixture
def publisher():
    return RecordingPublisher()


def test_a_held_report_is_not_counted_as_done_so_it_is_made_up_later():
    assert job.HELD_BY_KILL_SWITCH not in DONE_STATUSES


def test_an_approved_report_is_held_while_pressed_and_sent_once_when_released(flag, config, publisher, db):
    first = job.run_daily_report(config, FixedSource(), MON, publisher=publisher, db_path=db)
    ProposalStore(db).approve(first.proposal_id, approver_id="lead@example.invalid")
    press(flag)

    held = job.run_daily_report(config, FixedSource(), MON, publisher=publisher, db_path=db)

    assert held.status == job.HELD_BY_KILL_SWITCH
    assert publisher.posts == []
    assert ProposalStore(db).get(first.proposal_id).status == APPROVED
    flag.unlink()

    sent = job.run_daily_report(config, FixedSource(), MON, publisher=publisher, db_path=db)

    assert sent.status == job.PUBLISHED
    assert len(publisher.posts) == 1
    assert ProposalStore(db).get(first.proposal_id).status == APPLIED


def test_a_report_waiting_for_approval_is_held_not_made_to_wait_while_pressed(flag, config, publisher, db):
    press(flag)

    result = job.run_daily_report(config, FixedSource(), MON, publisher=publisher, db_path=db)

    assert result.status == job.HELD_BY_KILL_SWITCH
    assert publisher.posts == []


def test_a_person_approving_on_the_page_while_pressed_approves_nothing(flag, config, publisher, db):
    first = job.run_daily_report(config, FixedSource(), MON, publisher=publisher, db_path=db)
    assert first.status == job.AWAITING_APPROVAL
    press(flag)

    result = approval.approve_and_send(
        first.proposal_id, approver_id="sharon", publisher=publisher, db_path=db, allowed_approvers=()
    )

    assert result.outcome == approval.REFUSED
    assert "kill switch" in result.detail.lower()
    assert publisher.posts == []
    assert ProposalStore(db).get(first.proposal_id).status == PENDING


def test_an_alert_is_written_to_the_file_but_not_posted_and_no_attempt_is_counted(flag, tmp_path, db):
    now = datetime(2026, 10, 14, 9, 0, tzinfo=ZoneInfo("Asia/Colombo"))
    project = parse_project_config(project_data(alerts={"channel": "ops-channel"}))
    alert = alerting.failed_alert(project, "daily", "2026-10-13", now - timedelta(hours=1), "401 unauthorized")
    posts = RecordingPublisher()
    delivery = alerting.AlertDelivery(alerting.AlertStore(db), tmp_path / "alerts.log", posts)
    press(flag)

    [outcome] = delivery.deliver([alert], {alert.project_id: "ops-channel"}, now)

    assert posts.posts == []
    assert outcome.logged is True and outcome.posted is None
    assert "kill switch" in outcome.note.lower()
    assert alerting.AlertStore(db).history()[0]["post_attempts"] == 0
    flag.unlink()

    [again] = delivery.deliver([alert], {alert.project_id: "ops-channel"}, now)

    assert again.posted is True
    assert len(posts.posts) == 1
