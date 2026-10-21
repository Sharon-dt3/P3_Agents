from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from p1.storage.db import init_db
from worklog import job
from worklog.cli import main as worker_main
from worklog.config import ConfigError, parse_project_config
from worklog.hours import breakdown_for_day, is_late
from worklog.models import FULL, NONE
from worklog.report import TIMEZONE_NOTE, render_daily, render_weekly
from worklog.runner import DAILY, WEEKLY, ProjectRuntime, RunLedger, Worker
from worklog.secrets import EnvSecretProvider
from worklog.testing import MON, RecordingPublisher, make_entry, project_data

COLOMBO = ZoneInfo("Asia/Colombo")
NEW_YORK = ZoneInfo("America/New_York")
TUE = date(2026, 10, 13)


def person(pid, name, account, tz=None):
    data = {"person_id": pid, "display_name": name, "identities": {"jira": [account]}}
    if tz:
        data["timezone"] = tz
    return data


def team(report_for="previous_day", report_time="13:30", **extra):
    return parse_project_config(
        project_data(
            people=[
                person("sri", "Sri", "acc-sri"),
                person("nina", "Nina", "acc-nina", "America/New_York"),
                person("indra", "Indra", "acc-indra", "Asia/Kolkata"),
                person("leo", "Leo", "acc-leo", "America/Los_Angeles"),
            ],
            schedule={"report_for": report_for, "daily_report_time": report_time, "weekly_report_day": "Sat", "weekly_report_time": "14:00"},
            **extra,
        )
    )


def moment(day, hour, minute, tz):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)


def jira(identity, started, minutes=240):
    """A Jira-style record: dated to the project's day (Colombo) and carrying the exact moment."""
    return make_entry(identity, started.astimezone(COLOMBO).date(), minutes, entry_id=f"{identity}-{started.isoformat()}", started_at=started)


# ---------------- the settings

def test_a_person_can_have_their_own_timezone_and_it_is_checked():
    config = team()
    assert config.timezone_for(config.people[0]) == "Asia/Colombo"
    assert {p.person_id: p.timezone for p in config.people} == {"sri": None, "nina": "America/New_York", "indra": "Asia/Kolkata", "leo": "America/Los_Angeles"}
    with pytest.raises(ConfigError, match="did you mean Asia/Colombo"):
        parse_project_config(project_data(people=[person("a", "A", "acc-a", "Colombo")]))


def test_a_same_day_report_refuses_someone_whose_day_has_not_happened_yet():
    with pytest.raises(ConfigError, match="person nina: works in America/New_York.*report_for: previous_day"):
        parse_project_config(project_data(people=[person("nina", "Nina", "acc-nina", "America/New_York")]))


def test_a_same_day_report_accepts_a_timezone_with_the_same_clock_such_as_india_and_sri_lanka():
    config = parse_project_config(project_data(people=[person("indra", "Indra", "acc-indra", "Asia/Kolkata")]))
    assert config.report_for == "same_day" and config.day_offset == 0


@pytest.mark.parametrize(
    ("zone", "earliest", "too_early"),
    [("America/New_York", "10:30", "10:29"), ("America/Los_Angeles", "13:30", "13:29")],
)
def test_a_next_day_report_must_come_after_the_slowest_persons_day_ends_and_says_what_time_works(zone, earliest, too_early):
    people = [person("p", "P", "acc-p", zone)]
    config = parse_project_config(project_data(people=people, schedule={"report_for": "previous_day", "daily_report_time": earliest}))
    assert config.report_for == "previous_day" and config.day_offset == 1
    with pytest.raises(ConfigError, match=f"Set schedule.daily_report_time to {earliest} or later"):
        parse_project_config(project_data(people=people, schedule={"report_for": "previous_day", "daily_report_time": too_early}))


def test_the_report_for_setting_is_checked():
    with pytest.raises(ConfigError, match="report_for must be one of same_day, previous_day"):
        parse_project_config(project_data(schedule={"report_for": "whenever"}))


def test_a_team_in_one_timezone_needs_no_new_settings():
    config = parse_project_config(project_data())
    assert config.report_for == "same_day" and config.day_offset == 0


# ---------------- whose day a record belongs to

def test_a_new_york_persons_nine_to_five_is_one_full_day_not_two_short_ones():
    config = team()
    morning = jira("acc-nina", moment(MON, 9, 0, NEW_YORK), 240)  # 18:30 Monday in Colombo
    afternoon = jira("acc-nina", moment(MON, 15, 0, NEW_YORK), 240)  # 00:30 TUESDAY in Colombo
    assert morning.work_date == MON and afternoon.work_date == TUE  # the project's clock splits the day
    monday = breakdown_for_day(config, [morning, afternoon], MON)
    nina = next(p for p in monday.people if p.person_id == "nina")
    assert (nina.status, nina.recorded_minutes) == (FULL, 480)
    tuesday = breakdown_for_day(config, [morning, afternoon], TUE)
    assert next(p for p in tuesday.people if p.person_id == "nina").status == NONE


def test_the_same_records_for_a_person_on_the_projects_clock_do_split_across_its_days():
    config = team()
    first = jira("acc-sri", moment(MON, 9, 0, COLOMBO), 240)
    second = jira("acc-sri", moment(TUE, 0, 30, COLOMBO), 240)
    assert next(p for p in breakdown_for_day(config, [first, second], MON).people if p.person_id == "sri").recorded_minutes == 240


def test_a_plain_date_record_such_as_an_excel_row_is_already_the_persons_own_day():
    config = team()
    row = make_entry("acc-nina", MON, 480, source="jira")  # no exact moment: the date the person wrote
    nina = next(p for p in breakdown_for_day(config, [row], MON).people if p.person_id == "nina")
    assert nina.recorded_minutes == 480


def test_a_record_is_redated_for_the_person_and_nothing_else_about_it_changes():
    config = team()
    afternoon = jira("acc-nina", moment(MON, 15, 0, NEW_YORK), 240)
    (shown,) = next(p for p in breakdown_for_day(config, [afternoon], MON).people if p.person_id == "nina").entries
    assert shown.work_date == MON and shown.entry_id == afternoon.entry_id and shown.minutes == 240 and shown.ref == afternoon.ref


def test_a_los_angeles_person_and_a_india_person_each_get_their_own_day():
    config = team()
    leo = jira("acc-leo", moment(MON, 16, 0, ZoneInfo("America/Los_Angeles")), 480)  # 04:30 Tuesday in Colombo
    indra = jira("acc-indra", moment(MON, 9, 0, ZoneInfo("Asia/Kolkata")), 480)
    day = {p.person_id: p.recorded_minutes for p in breakdown_for_day(config, [leo, indra], MON).people}
    assert day["leo"] == 480 and day["indra"] == 480


def test_a_record_nobody_owns_still_uses_the_projects_day():
    config = team()
    stranger = jira("acc-stranger", moment(MON, 15, 0, NEW_YORK), 60)  # 00:30 Tuesday in Colombo
    assert breakdown_for_day(config, [stranger], MON).unmatched == ()
    assert breakdown_for_day(config, [stranger], TUE).unmatched == (stranger,)


def test_the_day_follows_daylight_saving_in_the_persons_own_timezone():
    config = team()
    sunday_after_the_clocks_change = date(2026, 11, 1)  # US clocks go back at 02:00 that morning
    late_evening = moment(sunday_after_the_clocks_change, 23, 30, NEW_YORK)  # 23:30 EST = 04:30 UTC Monday = 10:00 Monday in Colombo
    entry = jira("acc-nina", late_evening, 60)
    nina = next(p for p in breakdown_for_day(config, [entry], sunday_after_the_clocks_change).people if p.person_id == "nina")
    assert nina.recorded_minutes == 60


# ---------------- what the report says

def test_the_report_names_each_persons_timezone_only_when_it_differs_and_says_why():
    config = team()
    entries = [jira("acc-sri", moment(MON, 9, 0, COLOMBO), 480), jira("acc-nina", moment(MON, 9, 0, NEW_YORK), 480)]
    text = render_daily(config, breakdown_for_day(config, entries, MON))
    assert TIMEZONE_NOTE in text
    assert "- **Nina (America/New_York)**: 8h of 8h" in text
    assert "- **Sri**: 8h of 8h" in text and "Sri (Asia" not in text
    assert "- Indra (Asia/Kolkata)" in text and "- Leo (America/Los_Angeles)" in text


def test_a_team_in_one_timezone_gets_no_timezone_note(config):
    text = render_daily(config, breakdown_for_day(config, [], MON))
    assert TIMEZONE_NOTE not in text and "(Asia" not in text


def test_the_weekly_report_labels_people_in_other_timezones_too():
    from worklog.hours import breakdown_for_week

    config = team()
    text = render_weekly(config, breakdown_for_week(config, [], date(2026, 10, 16)))
    assert TIMEZONE_NOTE in text and "- **Nina (America/New_York)**:" in text


# ---------------- reading, lateness and scheduling

def test_the_job_reads_a_day_either_side_so_a_persons_own_day_is_never_cut_off():
    seen = []

    class Spy:
        name = "mock"

        def fetch(self, project_id, first_day, last_day):
            seen.append((first_day, last_day))
            return []

    config = team()
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "w.db"
        init_db(path)
        job.run_daily_report(config, Spy(), MON, publisher=RecordingPublisher(), db_path=path)
        job.run_weekly_report(config, Spy(), date(2026, 10, 16), publisher=RecordingPublisher(), db_path=path)
    assert seen == [(date(2026, 10, 11), date(2026, 10, 13)), (date(2026, 10, 11), date(2026, 10, 17))]


def test_lateness_for_a_next_day_report_is_measured_from_when_that_report_is_made():
    config = team()
    entry = make_entry("acc-sri", MON, 480)

    def late_if_recorded(at):
        return is_late(config, WorkEntryWith(entry, at))

    assert not late_if_recorded(moment(MON, 20, 0, COLOMBO))  # the report for Monday is made on Tuesday
    assert not late_if_recorded(moment(TUE, 13, 29, COLOMBO))
    assert late_if_recorded(moment(TUE, 13, 31, COLOMBO))


def WorkEntryWith(entry, recorded_at):
    from dataclasses import replace

    return replace(entry, recorded_at=recorded_at)


def worker(tmp_path, config, *, armed, now):
    db = tmp_path / "w.db"
    init_db(db)
    runtime = ProjectRuntime(config, type("S", (), {"name": "mock", "fetch": lambda self, *a: []})())
    return Worker([runtime], publisher=RecordingPublisher(), db_path=db, ledger=RunLedger(db, now=armed), now_fn=lambda: now)


def test_a_next_day_report_is_made_the_day_after_and_is_about_the_day_before(tmp_path):
    config = team()
    w = worker(tmp_path, config, armed=moment(date(2026, 10, 1), 8, 0, COLOMBO), now=moment(TUE, 13, 45, COLOMBO))
    assert Worker.scheduled_for(config, DAILY, MON) == moment(TUE, 13, 30, COLOMBO)
    result = w.fire(config.project_id, DAILY)  # fired on Tuesday afternoon
    assert result.day == MON.isoformat()


def test_the_daily_job_fires_the_day_after_each_working_day_including_saturday_for_friday(tmp_path):
    config = team()
    w = worker(tmp_path, config, armed=moment(date(2026, 10, 1), 8, 0, COLOMBO), now=moment(TUE, 8, 0, COLOMBO))
    jobs = {j.id: j for j in w.scheduler().get_jobs()}
    assert "day_of_week='tue,wed,thu,fri,sat'" in str(jobs[f"worklog_daily:{config.project_id}"].trigger)
    assert "day_of_week='sat'" in str(jobs[f"worklog_weekly:{config.project_id}"].trigger)


def test_a_same_day_team_still_fires_on_its_working_days(tmp_path):
    config = parse_project_config(project_data())
    w = worker(tmp_path, config, armed=moment(date(2026, 10, 1), 8, 0, COLOMBO), now=moment(TUE, 8, 0, COLOMBO))
    jobs = {j.id: j for j in w.scheduler().get_jobs()}
    assert "day_of_week='mon,tue,wed,thu,fri'" in str(jobs[f"worklog_daily:{config.project_id}"].trigger)


def test_make_up_runs_for_a_next_day_team_cover_the_right_days(tmp_path):
    config = team()
    saturday_evening = moment(date(2026, 10, 17), 20, 0, COLOMBO)
    w = worker(tmp_path, config, armed=moment(date(2026, 10, 12), 8, 0, COLOMBO), now=saturday_evening)
    ups = {(m.kind, m.day) for m in w.make_ups()}
    assert ups == {(DAILY, date(2026, 10, 16)), (WEEKLY, date(2026, 10, 16))}  # Friday's day, made on Saturday


def test_a_make_up_is_not_due_before_the_next_day_report_time(tmp_path):
    config = team()
    w = worker(tmp_path, config, armed=moment(date(2026, 10, 12), 8, 0, COLOMBO), now=moment(TUE, 13, 0, COLOMBO))  # Monday's report is due at 13:30
    assert w.make_ups() == []


def test_the_check_command_explains_next_day_reports_and_names_the_other_timezones(tmp_path):
    import yaml

    folder = tmp_path / "config" / "projects"
    folder.mkdir(parents=True)
    data = project_data(
        project_id="mixed",
        sources=["mock"],
        mock={"entries": "e.json"},
        people=[person("sri", "Sri", "acc-sri"), person("nina", "Nina", "acc-nina", "America/New_York")],
        schedule={"report_for": "previous_day", "daily_report_time": "13:30", "weekly_report_day": "Sat", "weekly_report_time": "14:00"},
    )
    (folder / "m.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    out: list[str] = []
    code = worker_main(["--check"], secrets=EnvSecretProvider({}), base_dir=tmp_path, print_fn=out.append)
    text = "\n".join(out)
    assert code == 0
    assert "reports are made the day after" in text and "on Tue, Wed, Thu, Fri, Sat" in text
    assert "people also work in: America/New_York" in text


def test_the_mock_source_reads_the_exact_moment(tmp_path):
    import json

    from worklog.sources import MockWorkRecordSource

    row = {"entry_id": "1", "source": "jira", "identity": "acc-nina", "work_date": "2026-10-13", "minutes": 60, "description": "d", "ref": "r", "started_at": "2026-10-12T15:00:00-04:00"}
    path = tmp_path / "e.json"
    path.write_text(json.dumps({"project_id": "p", "entries": [row]}), encoding="utf-8")
    (entry,) = MockWorkRecordSource(path).fetch("p", date(2026, 10, 11), date(2026, 10, 14))
    assert entry.started_at == datetime(2026, 10, 12, 15, 0, tzinfo=timezone(timedelta(hours=-4)))


def test_an_exact_moment_without_a_timezone_is_refused():
    with pytest.raises(ValueError, match="started_at needs a timezone"):
        make_entry(started_at=datetime(2026, 10, 12, 15, 0))  # noqa: DTZ001 -- naive on purpose: it must be refused


def test_the_next_day_check_covers_the_southern_hemisphere_where_summer_time_is_in_january():
    # Santiago is UTC-3 in January and UTC-4 in July, so it is the July day end that matters: 04:00 UTC the next day, which is 09:30 in Colombo
    people = [person("p", "P", "acc-p", "America/Santiago")]
    ok = parse_project_config(project_data(people=people, schedule={"report_for": "previous_day", "daily_report_time": "09:30"}))
    assert ok.report_for == "previous_day"
    with pytest.raises(ConfigError, match="daily_report_time to 09:30 or later"):
        parse_project_config(project_data(people=people, schedule={"report_for": "previous_day", "daily_report_time": "09:00"}))


def test_the_weekly_report_names_a_timezone_only_for_people_who_are_not_on_the_projects_clock():
    from worklog.hours import breakdown_for_week

    text = render_weekly(team(), breakdown_for_week(team(), [], date(2026, 10, 16)))
    assert "- **Sri**:" in text
    assert "Sri (" not in text and "(Asia/Colombo)" not in text
    assert "- **Indra (Asia/Kolkata)**:" in text
