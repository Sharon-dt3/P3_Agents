from __future__ import annotations

from pathlib import Path

import pytest

from worklog.config import ConfigError, load_project_config, parse_project_config
from worklog.testing import project_data

SAMPLE = Path(__file__).resolve().parents[2] / "config" / "projects" / "sample-project.yaml"


def test_the_sample_project_loads():
    config = load_project_config(SAMPLE)
    assert config.project_id == "sample-project"
    assert config.expected_minutes_per_day == 480
    assert config.auto_approve_after_first is False
    assert {p.person_id for p in config.people} == {"nimal", "kasun", "dilini", "ruwan", "sanduni"}


def test_defaults_are_an_eight_hour_weekday_project():
    config = parse_project_config(project_data())
    assert config.expected_minutes_per_day == 480
    assert config.full_day_tolerance_minutes == 0
    assert config.daily_report_time == "17:30"
    assert config.weekly_report_day == "Fri"
    assert config.auto_approve_after_first is False


def test_a_person_can_have_their_own_expected_day_and_leave():
    data = project_data()
    data["people"][0]["expected_hours_per_day"] = 4
    data["people"][0]["leave_dates"] = ["2026-10-14"]
    config = parse_project_config(data)
    ann = config.people[0]
    assert config.expected_for(ann) == 240
    assert len(ann.leave_dates) == 1


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"people": []}, "'people' must list"),
        ({"sources": []}, "'sources' must list"),
        ({"sources": ["sharepoint"]}, "unknown source"),
        ({"publish": {}}, "target_channel_id"),
        ({"timezone": ""}, "'timezone' is required"),
        ({"working_days": ["Mon", "Funday"]}, "working_days"),
        ({"expected_hours_per_day": 0}, "not a possible day"),
        ({"expected_hours_per_day": "eight"}, "number of hours"),
        ({"full_day_tolerance_minutes": -5}, "full_day_tolerance_minutes"),
        ({"schedule": {"daily_report_time": "5pm"}}, "not a time"),
        ({"schedule": {"weekly_report_day": "Someday"}}, "weekly_report_day"),
        ({"non_working_dates": ["12/10/2026"]}, "not a date"),
    ],
)
def test_a_bad_project_file_names_what_is_wrong(change, message):
    with pytest.raises(ConfigError, match=message):
        parse_project_config(project_data(**change))


def test_an_identity_cannot_belong_to_two_people():
    data = project_data()
    data["people"][1]["identities"]["jira"].append("ACC-ann")  # same account, different case
    with pytest.raises(ConfigError, match="already belongs to ann"):
        parse_project_config(data)


def test_a_person_without_an_identity_is_refused():
    data = project_data()
    data["people"][0]["identities"] = {}
    with pytest.raises(ConfigError, match="needs at least one identity"):
        parse_project_config(data)


def test_a_person_listed_twice_is_refused():
    data = project_data()
    data["people"].append({"person_id": "ann", "identities": {"jira": ["other"]}})
    with pytest.raises(ConfigError, match="listed twice"):
        parse_project_config(data)


def test_an_unreadable_or_invalid_file_is_a_clear_error(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_project_config(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("project_id: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_project_config(bad)
