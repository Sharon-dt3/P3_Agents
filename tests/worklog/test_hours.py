from __future__ import annotations

from datetime import date

from worklog.config import parse_project_config
from worklog.hours import breakdown_for_day, breakdown_for_week, dedupe
from worklog.models import FULL, NONE, NOT_EXPECTED, SHORT, WorkEntry
from worklog.testing import FRI, MON, SAT, THU, TUE, WED, make_entry, project_data


def status_of(breakdown, person_id):
    return next(p for p in breakdown.people if p.person_id == person_id)


def test_full_short_and_none(config):
    entries = [make_entry("acc-ann", MON, 480), make_entry("acc-bob", MON, 450)]
    day = breakdown_for_day(config, entries, MON)
    assert status_of(day, "ann").status == FULL
    assert status_of(day, "bob").status == SHORT
    assert status_of(day, "bob").shortfall_minutes == 30
    none_day = breakdown_for_day(config, [], MON)
    assert all(p.status == NONE for p in none_day.people)


def test_several_entries_add_up_across_sources(config):
    entries = [
        make_entry("acc-bob", MON, 240, source="jira", description="PROJ-1 A"),
        make_entry("Bob B", MON, 240, source="excel", description="Customer row"),
    ]
    bob = status_of(breakdown_for_day(config, entries, MON), "bob")
    assert bob.status == FULL
    assert bob.recorded_minutes == 480
    assert {e.source for e in bob.entries} == {"jira", "excel"}


def test_more_than_a_full_day_is_still_full_and_shows_the_real_total(config):
    ann = status_of(breakdown_for_day(config, [make_entry("acc-ann", MON, 600)], MON), "ann")
    assert ann.status == FULL
    assert ann.recorded_minutes == 600
    assert ann.shortfall_minutes == 0


def test_the_tolerance_lets_a_nearly_full_day_count():
    config = parse_project_config(project_data(full_day_tolerance_minutes=15))
    entries = [make_entry("acc-ann", MON, 470), make_entry("acc-bob", MON, 464)]
    day = breakdown_for_day(config, entries, MON)
    assert status_of(day, "ann").status == FULL
    assert status_of(day, "bob").status == SHORT


def test_a_per_person_expected_day_is_used():
    data = project_data()
    data["people"][0]["expected_hours_per_day"] = 4
    config = parse_project_config(data)
    day = breakdown_for_day(config, [make_entry("acc-ann", MON, 240)], MON)
    assert status_of(day, "ann").status == FULL


def test_the_same_record_read_twice_counts_once(config):
    one = make_entry("acc-ann", MON, 240, entry_id="same")
    day = breakdown_for_day(config, [one, one], MON)
    assert status_of(day, "ann").recorded_minutes == 240
    assert len(dedupe([one, one])) == 1


def test_the_same_id_in_two_sources_is_two_records(config):
    a = make_entry("acc-bob", MON, 60, source="jira", entry_id="7")
    b = make_entry("Bob B", MON, 60, source="excel", entry_id="7")
    assert status_of(breakdown_for_day(config, [a, b], MON), "bob").recorded_minutes == 120


def test_identity_matching_ignores_case_and_extra_spaces(config):
    entry = WorkEntry("1", "excel", "  bob   b ", MON, 480, "x", "ref")
    assert status_of(breakdown_for_day(config, [entry], MON), "bob").status == FULL


def test_a_record_that_matches_nobody_is_kept_and_counts_for_nobody(config):
    stranger = make_entry("acc-stranger", MON, 120)
    day = breakdown_for_day(config, [stranger], MON)
    assert day.unmatched == (stranger,)
    assert all(p.recorded_minutes == 0 for p in day.people)


def test_the_same_account_name_in_another_source_does_not_match(config):
    entry = WorkEntry("1", "excel", "acc-ann", MON, 480, "x", "ref")  # acc-ann is a Jira identity only
    day = breakdown_for_day(config, [entry], MON)
    assert day.unmatched == (entry,)


def test_leave_means_nothing_is_expected_but_records_still_show():
    data = project_data()
    data["people"][0]["leave_dates"] = ["2026-10-13"]
    config = parse_project_config(data)
    ann = status_of(breakdown_for_day(config, [make_entry("acc-ann", TUE, 120)], TUE), "ann")
    assert ann.status == NOT_EXPECTED
    assert ann.not_expected_reason == "on leave"
    assert ann.recorded_minutes == 120
    assert ann.shortfall_minutes == 0
    assert status_of(breakdown_for_day(config, [], TUE), "ann").status == NOT_EXPECTED


def test_a_non_working_day_expects_nothing(config):
    sat = breakdown_for_day(config, [make_entry("acc-ann", SAT, 120)], SAT)
    ann = status_of(sat, "ann")
    assert ann.status == NOT_EXPECTED
    assert ann.not_expected_reason == "non-working day"
    assert ann.recorded_minutes == 120
    assert status_of(sat, "bob").shortfall_minutes == 0


def test_a_one_off_holiday_is_not_expected():
    config = parse_project_config(project_data(non_working_dates=["2026-10-14"]))
    assert status_of(breakdown_for_day(config, [], WED), "ann").status == NOT_EXPECTED


def test_only_the_asked_day_is_counted(config):
    entries = [make_entry("acc-ann", MON, 480), make_entry("acc-ann", TUE, 480)]
    assert status_of(breakdown_for_day(config, entries, MON), "ann").recorded_minutes == 480


def test_a_zero_minute_record_does_not_count_as_recorded(config):
    ann = status_of(breakdown_for_day(config, [make_entry("acc-ann", MON, 0)], MON), "ann")
    assert ann.status == NONE


def test_people_come_out_in_name_order(config):
    assert [p.display_name for p in breakdown_for_day(config, [], MON).people] == ["Ann", "Bob"]


def test_a_week_adds_up_and_extra_time_never_covers_another_day(config):
    entries = [
        make_entry("acc-ann", MON, 600),  # 2h over
        make_entry("acc-ann", TUE, 360),  # 2h short: Monday's extra time does not cover it
        make_entry("acc-ann", WED, 480),
        make_entry("acc-ann", THU, 480),
        make_entry("acc-ann", FRI, 480),
    ]
    week = breakdown_for_week(config, entries, FRI)
    ann = next(p for p in week.people if p.person_id == "ann")
    assert week.first_day == MON
    assert ann.expected_minutes == 5 * 480
    assert ann.recorded_minutes == 600 + 360 + 480 * 3
    assert ann.shortfall_minutes == 120
    bob = next(p for p in week.people if p.person_id == "bob")
    assert bob.recorded_minutes == 0
    assert bob.shortfall_minutes == 5 * 480


def test_a_week_groups_time_by_what_it_was_spent_on(config):
    entries = [
        make_entry("acc-ann", MON, 120, description="PROJ-1 Login"),
        make_entry("acc-ann", TUE, 240, description="PROJ-1 Login"),
        make_entry("acc-ann", WED, 60, description="PROJ-2 Export"),
    ]
    ann = next(p for p in breakdown_for_week(config, entries, FRI).people if p.person_id == "ann")
    assert ann.task_minutes == (("PROJ-1 Login", 360), ("PROJ-2 Export", 60))


def test_a_mid_week_report_stops_at_its_last_day(config):
    entries = [make_entry("acc-ann", THU, 480)]
    week = breakdown_for_week(config, entries, WED)
    assert week.last_day == WED
    assert len(week.days) == 3
    assert next(p for p in week.people if p.person_id == "ann").recorded_minutes == 0


def test_a_week_that_starts_before_a_month_end_still_starts_on_monday(config):
    week = breakdown_for_week(config, [], date(2026, 11, 1))  # a Sunday: the week began Monday 26 Oct
    assert week.first_day == date(2026, 10, 26)
    assert len(week.days) == 7


def test_unmatched_records_are_listed_once_for_the_week(config):
    stranger = make_entry("acc-stranger", MON, 60, entry_id="s1")
    week = breakdown_for_week(config, [stranger, stranger], FRI)
    assert week.unmatched == (stranger,)
