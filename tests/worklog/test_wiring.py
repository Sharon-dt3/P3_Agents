from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
import yaml
from openpyxl import Workbook

from worklog.config import ConfigError, parse_project_config
from worklog.secrets import EnvSecretProvider
from worklog.sources import CompositeSource, MockWorkRecordSource, SourceError
from worklog.sources.excel import ExcelTimesheetSource
from worklog.sources.jira import JiraSource
from worklog.testing import MON, project_data
from worklog.wiring import build_sources, load_projects, try_build_sources

ENV = EnvSecretProvider({"JIRA_EMAIL": "me@example.invalid", "JIRA_API_TOKEN": "tok", "AZURE_DEVOPS_PAT": "pat"})
JIRA = {"base_url": "https://dt3.example.invalid", "project_keys": ["PROJ"]}
ADO = {"organization_url": "https://dev.azure.com/dt3", "project": "Proj"}


def write_project(folder, name, **overrides):
    data = project_data(**overrides)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(yaml.safe_dump(data), encoding="utf-8")


def config_with(**overrides):
    return parse_project_config(project_data(**overrides))


def test_every_project_file_in_a_folder_is_loaded(tmp_path):
    write_project(tmp_path / "p", "a.yaml", project_id="a")
    write_project(tmp_path / "p", "b.yaml", project_id="b")
    loaded = load_projects(tmp_path / "p")
    assert [c.project_id for c in loaded.projects] == ["a", "b"]
    assert loaded.errors == []


def test_a_bad_file_is_reported_and_the_others_still_load(tmp_path):
    write_project(tmp_path / "p", "good.yaml", project_id="good")
    (tmp_path / "p" / "bad.yaml").write_text("project_id: broken\n", encoding="utf-8")
    loaded = load_projects(tmp_path / "p")
    assert [c.project_id for c in loaded.projects] == ["good"]
    assert len(loaded.errors) == 1
    assert loaded.errors[0].startswith("bad.yaml:")


def test_two_files_with_the_same_project_id_are_reported(tmp_path):
    write_project(tmp_path / "p", "a.yaml", project_id="same")
    write_project(tmp_path / "p", "b.yaml", project_id="same")
    loaded = load_projects(tmp_path / "p")
    assert len(loaded.projects) == 1
    assert "already used by a.yaml" in loaded.errors[0]


def test_a_missing_folder_is_an_error_line_not_an_exception(tmp_path):
    loaded = load_projects(tmp_path / "nope")
    assert loaded.projects == []
    assert "no such folder" in loaded.errors[0]


def test_a_mock_project_builds_a_mock_source(tmp_path):
    (tmp_path / "e.json").write_text(json.dumps({"project_id": "p", "entries": []}), encoding="utf-8")
    config = config_with(sources=["mock"], mock={"entries": "e.json"})
    assert isinstance(build_sources(config, ENV, base_dir=tmp_path), MockWorkRecordSource)


def test_a_source_listed_without_its_section_says_which_section_is_missing(tmp_path):
    for name, words in (("jira", "no 'jira' section"), ("azure_devops", "no 'azure_devops' section"), ("excel", "no 'excel' section"), ("mock", "no 'mock' section")):
        with pytest.raises(ConfigError, match=words):
            build_sources(config_with(sources=[name]), ENV, base_dir=tmp_path)


def test_jira_and_azure_devops_build_with_credentials_from_the_secret_provider(tmp_path):
    config = config_with(sources=["jira", "azure_devops"], jira=JIRA, azure_devops=ADO)
    source = build_sources(config, ENV, base_dir=tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    assert isinstance(source, CompositeSource)


def test_a_single_jira_source_is_not_wrapped(tmp_path):
    config = config_with(sources=["jira"], jira=JIRA)
    assert isinstance(build_sources(config, ENV, base_dir=tmp_path), JiraSource)


def test_a_missing_secret_stops_only_that_project_and_names_the_secret(tmp_path):
    config = config_with(sources=["jira"], jira=JIRA)
    source, problem = try_build_sources(config, EnvSecretProvider({}), base_dir=tmp_path)
    assert source is None
    assert "JIRA_API_TOKEN" in problem


def test_an_excel_project_builds_its_reader_with_paths_relative_to_the_base_folder(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "t.yaml").write_text(yaml.safe_dump({"template_id": "t", "header_row": 1, "columns": {"person": "Name", "date": "Date", "hours": "Hours"}}), encoding="utf-8")
    wb = Workbook()
    wb.active.append(["Name", "Date", "Hours"])
    wb.active.append(["Bob B", date(2026, 10, 12), 8])
    (tmp_path / "timesheets").mkdir()
    wb.save(tmp_path / "timesheets" / "x.xlsx")
    config = config_with(sources=["excel"], excel={"files": [{"path": "timesheets/x.xlsx", "template": "config/t.yaml"}]})
    source = build_sources(config, ENV, base_dir=tmp_path)
    assert isinstance(source, ExcelTimesheetSource)
    assert source.read("p", MON, MON).entries[0].identity == "Bob B"


def test_an_unreadable_template_is_a_reason_for_that_project_only(tmp_path):
    config = config_with(sources=["excel"], excel={"files": [{"path": "x.xlsx", "template": "missing.yaml"}]})
    source, problem = try_build_sources(config, ENV, base_dir=tmp_path)
    assert source is None
    assert "cannot read" in problem


def test_a_missing_workbook_is_found_when_it_is_read_not_when_it_is_built(tmp_path):
    (tmp_path / "t.yaml").write_text(yaml.safe_dump({"template_id": "t", "header_row": 1, "columns": {"person": "Name", "date": "Date", "hours": "Hours"}}), encoding="utf-8")
    config = config_with(sources=["excel"], excel={"files": [{"path": "gone.xlsx", "template": "t.yaml"}]})
    source = build_sources(config, ENV, base_dir=tmp_path)
    with pytest.raises(SourceError, match="cannot read gone.xlsx"):
        source.read("p", MON, MON)


# ---- the sections in a project file are checked when the file loads

@pytest.mark.parametrize(
    ("section", "change", "message"),
    [
        ("jira", {"project_keys": []}, "project_keys"),
        ("jira", {"base_url": "dt3.atlassian.net"}, "web address"),
        ("jira", {"auth_mode": "magic"}, "auth_mode"),
        ("jira", {"since_unit": "hours"}, "since_unit"),
        ("jira", {"lookback_days": -1}, "lookback_days"),
        ("jira", {"batch_size": 5000}, "batch_size"),
        ("azure_devops", {"project": ""}, "'project' is required"),
        ("azure_devops", {"organization_url": "dev.azure.com/x"}, "web address"),
        ("azure_devops", {"auth_mode": "password"}, "auth_mode"),
        ("azure_devops", {"max_hours_per_edit": 0}, "max_hours_per_edit"),
        ("azure_devops", {"max_work_items": 0}, "max_work_items"),
    ],
)
def test_a_bad_source_section_names_what_is_wrong(section, change, message):
    base = {"jira": JIRA, "azure_devops": ADO}[section]
    with pytest.raises(ConfigError, match=message):
        config_with(sources=[section], **{section: {**base, **change}})


def test_excel_and_mock_sections_need_their_paths():
    with pytest.raises(ConfigError, match="'files' must list"):
        config_with(sources=["excel"], excel={"files": []})
    with pytest.raises(ConfigError, match="'path' is required"):
        config_with(sources=["excel"], excel={"files": [{"template": "t.yaml"}]})
    with pytest.raises(ConfigError, match="'entries' is required"):
        config_with(sources=["mock"], mock={})


def test_a_section_that_is_not_a_mapping_is_refused():
    with pytest.raises(ConfigError, match="must be a mapping"):
        config_with(sources=["jira"], jira=["not", "a", "mapping"])


def test_the_sections_are_carried_into_the_parsed_settings():
    config = config_with(sources=["jira", "azure_devops"], jira={**JIRA, "lookback_days": 3, "since_unit": "s"}, azure_devops={**ADO, "area_path": "Proj\\Team", "max_hours_per_edit": 8})
    assert config.jira.project_keys == ("PROJ",)
    assert (config.jira.lookback_days, config.jira.since_unit, config.jira.timezone) == (3, "s", "Asia/Colombo")
    assert (config.azure_devops.area_path, config.azure_devops.max_hours_per_edit) == ("Proj\\Team", 8.0)


def test_a_timezone_that_does_not_exist_is_refused():
    with pytest.raises(ConfigError, match="not a timezone name"):
        config_with(timezone="Mars/Olympus")
