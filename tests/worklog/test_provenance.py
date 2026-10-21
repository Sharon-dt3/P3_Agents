from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from spine.approval.proposals import ProposalStore

from p1.storage.db import init_db
from worklog import job
from worklog.config import parse_project_config
from worklog.hours import breakdown_for_day, breakdown_for_week, is_late
from worklog.models import DERIVED, LOGGED, SourceProblem, WorkEntry
from worklog.report import render_daily, render_weekly
from worklog.sources import CompositeSource, SourceResult, read_source
from worklog.testing import FRI, MON, RecordingPublisher, make_entry, project_data

COLOMBO = timezone(timedelta(hours=5, minutes=30))


def entry(**kw) -> WorkEntry:
    base = {"entry_id": "e", "source": "jira", "identity": "acc-ann", "work_date": MON, "minutes": 480, "description": "d", "ref": "r"}
    base.update(kw)
    return WorkEntry(**base)


def test_an_entry_is_logged_by_default_and_a_bad_kind_is_refused():
    assert entry().kind == LOGGED
    with pytest.raises(ValueError, match="kind must be"):
        entry(kind="guessed")


def test_a_recorded_time_without_a_timezone_is_refused():
    with pytest.raises(ValueError, match="needs a timezone"):
        entry(recorded_at=datetime(2026, 10, 12, 18, 0))  # noqa: DTZ001 -- a naive time on purpose: it must be refused


def test_late_means_after_the_report_time_in_the_projects_own_timezone(config):
    at_report = datetime(2026, 10, 12, 17, 30, tzinfo=COLOMBO)
    assert not is_late(config, entry(recorded_at=at_report))
    assert is_late(config, entry(recorded_at=at_report + timedelta(minutes=1)))
    assert not is_late(config, entry(recorded_at=at_report - timedelta(minutes=1)))


def test_the_same_instant_in_another_timezone_gives_the_same_answer(config):
    after_report_utc = datetime(2026, 10, 12, 12, 1, tzinfo=timezone.utc)  # 17:31 in Colombo
    assert is_late(config, entry(recorded_at=after_report_utc))
    before_report_utc = datetime(2026, 10, 12, 11, 59, tzinfo=timezone.utc)  # 17:29 in Colombo
    assert not is_late(config, entry(recorded_at=before_report_utc))


def test_an_entry_that_does_not_say_when_it_was_recorded_is_never_late(config):
    assert not is_late(config, entry())


def test_an_entry_recorded_a_day_later_is_late(config):
    assert is_late(config, entry(recorded_at=datetime(2026, 10, 13, 9, 0, tzinfo=COLOMBO)))


def test_derived_time_is_marked_on_its_line_and_counted_apart(config):
    entries = [make_entry("acc-ann", MON, 240), entry(entry_id="d", minutes=240, kind=DERIVED, description="Task 5 edits", source="jira")]
    text = render_daily(config, breakdown_for_day(config, entries, MON))
    assert "- **Ann**: 8h of 8h (4h derived)" in text
    assert "Task 5 edits (jira r) · derived" in text
    assert "Derived: this time is worked out from changes" in text


def test_a_report_with_no_derived_time_has_no_derived_note(config):
    text = render_daily(config, breakdown_for_day(config, [make_entry()], MON))
    assert "Derived:" not in text
    assert "derived" not in text.lower().replace("not derived", "")


def test_a_late_entry_is_flagged_on_its_line(config):
    late = make_entry("acc-ann", MON, 480)
    late = WorkEntry(**{**late.__dict__, "recorded_at": datetime(2026, 10, 12, 19, 0, tzinfo=COLOMBO)})
    text = render_daily(config, breakdown_for_day(config, [late], MON))
    assert "added after the 17:30 report" in text


def test_the_weekly_report_lists_late_entries_with_their_person(config):
    late = entry(entry_id="late1", minutes=120, description="PROJ-9 Fix", recorded_at=datetime(2026, 10, 14, 9, 0, tzinfo=COLOMBO))
    on_time = entry(entry_id="ok1", minutes=360, recorded_at=datetime(2026, 10, 12, 16, 0, tzinfo=COLOMBO))
    text = render_weekly(config, breakdown_for_week(config, [late, on_time], FRI))
    assert "## Added after the daily report (1)" in text
    assert "- Ann, Mon 12 Oct: 2h · PROJ-9 Fix" in text


def test_a_week_with_no_late_entries_says_none(config):
    text = render_weekly(config, breakdown_for_week(config, [make_entry()], FRI))
    assert "## Added after the daily report (0)\n- none" in text


PROBLEM = SourceProblem("excel", "Customer-X.xlsx, sheet Timesheet, row 14", "the date '13/10' has no year")


def test_unreadable_records_make_the_report_say_it_is_incomplete(config):
    text = render_daily(config, breakdown_for_day(config, [], MON), [PROBLEM])
    assert "**Incomplete:** 1 record(s) could not be read" in text
    assert "## Records that could not be read (1)" in text
    assert "- excel, Customer-X.xlsx, sheet Timesheet, row 14: the date '13/10' has no year" in text


def test_a_clean_report_does_not_claim_to_be_incomplete(config):
    text = render_daily(config, breakdown_for_day(config, [], MON))
    assert "Incomplete" not in text
    assert "## Records that could not be read (0)\n- none" in text


def test_the_weekly_report_lists_unreadable_records_too(config):
    text = render_weekly(config, breakdown_for_week(config, [], FRI), [PROBLEM])
    assert "**Incomplete:**" in text
    assert "row 14" in text


class LegacySource:
    name = "legacy"

    def fetch(self, project_id, first_day, last_day):
        return [make_entry()]


class RichSource:
    name = "rich"

    def read(self, project_id, first_day, last_day):
        return SourceResult([make_entry()], [PROBLEM])


class Broken:
    name = "jira"

    def fetch(self, project_id, first_day, last_day):
        from worklog.sources import SourceError

        raise SourceError("down")


def test_read_source_uses_a_sources_own_read_or_wraps_its_fetch():
    assert read_source(LegacySource(), "p", MON, MON).problems == []
    assert read_source(RichSource(), "p", MON, MON).problems == [PROBLEM]


def test_the_composite_merges_entries_and_problems_and_still_fails_whole():
    merged = CompositeSource([LegacySource(), RichSource()]).read("p", MON, MON)
    assert len(merged.entries) == 2
    assert merged.problems == [PROBLEM]
    from worklog.sources import SourceError

    with pytest.raises(SourceError, match="jira: down"):
        CompositeSource([RichSource(), Broken()]).read("p", MON, MON)


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "w.db")
    init_db(path)
    return path


def run(config, source, publisher, db, day):
    return job.run_daily_report(config, source, day, publisher=publisher, db_path=db)


def test_a_report_with_unreadable_records_is_flagged_and_never_auto_approved(db):
    config = parse_project_config(project_data(publish={"target_channel_id": "c", "auto_approve_after_first": True}))
    publisher = RecordingPublisher()
    first = run(config, LegacySource(), publisher, db, MON)
    ProposalStore(db).approve(first.proposal_id, approver_id="lead@example.invalid")
    run(config, LegacySource(), publisher, db, MON)  # sent

    tue = MON + timedelta(days=1)
    second = run(config, RichSource(), publisher, db, tue)
    assert second.incomplete is True
    assert second.status == job.AWAITING_APPROVAL
    assert ProposalStore(db).get(second.proposal_id).payload["incomplete"] is True
    assert len(publisher.posts) == 1

    wed = MON + timedelta(days=2)
    clean = run(config, LegacySource(), publisher, db, wed)
    assert clean.status == job.PUBLISHED
    assert clean.incomplete is False
