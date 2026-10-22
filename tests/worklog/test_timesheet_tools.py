from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import yaml

from worklog.graph_testing import CLIENT_ID, SECRET, TENANT, FakeTenant, timesheet_bytes
from worklog.secrets import EnvSecretProvider
from worklog.timesheet_tools import check, preview

REPO = Path(__file__).resolve().parents[2]
LAYOUT = "config/timesheets/monthly-employee-timesheet.yaml"
NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)  # Thursday 17:30 in Colombo
ANN, BOB, CY = "ann@dt3.example.invalid", "bob@dt3.example.invalid", "cy@dt3.example.invalid"
FILE = "data/live/projects/timesheet-activity.yaml"


def row(day, hours, said, pbi=None):
    return [f"{day:02d}/10/2026", "Thursday", hours, said, pbi]


def project(base: Path, timesheets: dict, **extra) -> None:
    (base / "config" / "timesheets").mkdir(parents=True, exist_ok=True)
    (base / "config" / "timesheets" / "monthly-employee-timesheet.yaml").write_text((REPO / LAYOUT).read_text(), encoding="utf-8")
    target = base / FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    body = {"project_id": "timesheets", "report": "timesheet_activity", "timezone": "Asia/Colombo", "timesheets": {"template": LAYOUT, **timesheets}, "publish": {"target_channel_id": "c"}, **extra}
    target.write_text(yaml.safe_dump(body), encoding="utf-8")


def run(fn, base, *args, secrets=None, transport=None):
    out: list[str] = []
    code = fn(list(args), secrets=secrets or EnvSecretProvider({}), base_dir=base, transport=transport, now_fn=lambda: NOW, print_fn=out.append)
    return code, "\n".join(out)


GRAPH = {"graph": {"people": [ANN, BOB, CY], "folder": "Timesheets"}}
SECRETS = {"GRAPH_APP_TENANT_ID": TENANT, "GRAPH_APP_CLIENT_ID": CLIENT_ID, "GRAPH_APP_CLIENT_SECRET": SECRET}


def tenant_with_people() -> FakeTenant:
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", timesheet_bytes("Ann Perera", [row(22, 8, "Secret task text", "RSA-42"), row(21, 6, "More text", "RSA-42")]), folder="Timesheets")
    tenant.add_file(CY, "Budget.xlsx", b"x", folder="Timesheets")  # the OneDrive opens, but nothing in it is a timesheet
    return tenant  # Bob has no OneDrive at all


# ---- the preview


def test_the_preview_prints_and_saves_the_report_for_a_folder_of_timesheets(tmp_path):
    (tmp_path / "sheets").mkdir()
    (tmp_path / "sheets" / "Timesheet - Ann.xlsx").write_bytes(timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]))
    project(tmp_path, {"folder": "sheets"})
    code, text = run(preview, tmp_path, "--today")
    assert code == 0
    assert "**Timesheet activity: Thu 22 Oct**" in text and "- **Ann Perera**: 8h logged of 8h expected" in text
    saved = tmp_path / "data" / "live" / "reports" / "timesheet_activity_2026-10-22.md"
    assert saved.read_text(encoding="utf-8").startswith("**Timesheet activity: Thu 22 Oct**") and f"(saved to {saved})" in text


def test_the_default_period_is_this_week_so_far_and_a_range_can_be_chosen(tmp_path):
    (tmp_path / "sheets").mkdir()
    (tmp_path / "sheets" / "Timesheet - Ann.xlsx").write_bytes(timesheet_bytes("Ann Perera", [row(22, 8, "Work", "RSA-42")]))
    project(tmp_path, {"folder": "sheets"})
    assert "**Timesheet activity: Mon 19 Oct to Thu 22 Oct**" in run(preview, tmp_path)[1]
    assert "**Timesheet activity: Wed 21 Oct to Thu 22 Oct**" in run(preview, tmp_path, "--from", "2026-10-21", "--to", "2026-10-22", "--out", str(tmp_path / "x.md"))[1]
    assert (tmp_path / "x.md").exists()


def test_the_preview_refuses_bad_dates_and_a_backwards_range(tmp_path):
    project(tmp_path, {"folder": "sheets"})
    assert run(preview, tmp_path, "--from", "19 Oct") == (2, "dates must look like 2026-10-19: Invalid isoformat string: '19 Oct'")
    assert run(preview, tmp_path, "--from", "2026-10-22", "--to", "2026-10-19") == (2, "--from is after --to")


def test_the_preview_refuses_a_file_that_is_not_a_timesheet_report_or_does_not_exist(tmp_path):
    (tmp_path / "data" / "live" / "projects").mkdir(parents=True)
    assert "cannot use" in run(preview, tmp_path)[1]
    (tmp_path / FILE).write_text(yaml.safe_dump({"project_id": "x", "report": "jira_activity", "timezone": "Asia/Colombo", "jira": {"base_url": "https://j.example.invalid"}, "publish": {"target_channel_id": "c"}}), encoding="utf-8")
    code, text = run(preview, tmp_path)
    assert code == 2 and "is not a timesheet_activity project file (its report is 'jira_activity')" in text


def test_a_folder_with_no_timesheets_is_a_failure_not_an_empty_report(tmp_path):
    (tmp_path / "sheets").mkdir()
    project(tmp_path, {"folder": "sheets"})
    code, text = run(preview, tmp_path, "--today")
    assert code == 1 and "FAILED, nothing summarised: no timesheet files matching" in text
    assert not (tmp_path / "data" / "live" / "reports").exists()


def test_missing_app_secrets_stop_the_preview_and_name_what_is_missing(tmp_path):
    project(tmp_path, GRAPH)
    code, text = run(preview, tmp_path, "--today", secrets=EnvSecretProvider({"GRAPH_APP_TENANT_ID": "t"}))
    assert code == 2 and "cannot start:" in text and "GRAPH_APP_CLIENT_ID" in text


def test_the_preview_reads_everyones_onedrive_when_the_app_is_allowed(tmp_path):
    project(tmp_path, GRAPH)
    code, text = run(preview, tmp_path, "--today", secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant_with_people()))
    assert code == 0 and "- **Ann Perera**: 8h logged of 8h expected" in text and "## Timesheets not found (2)" in text


def test_a_refused_permission_fails_the_preview_and_names_what_to_ask_for(tmp_path):
    project(tmp_path, GRAPH)
    tenant = tenant_with_people()
    tenant.fail["/children"] = 403
    code, text = run(preview, tmp_path, "--today", secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant))
    assert code == 1 and "FAILED, nothing summarised:" in text and "Files.Read.All" in text


# ---- the Graph check


def test_the_check_needs_a_onedrive_project_file(tmp_path):
    project(tmp_path, {"folder": "sheets"})
    assert run(check, tmp_path) == (2, "This project file reads a folder on this machine, not OneDrive: there is no Graph connection to check.")


def test_the_check_names_a_missing_secret_without_printing_any_value(tmp_path):
    project(tmp_path, GRAPH)
    code, text = run(check, tmp_path, secrets=EnvSecretProvider({"GRAPH_APP_TENANT_ID": "t", "GRAPH_APP_CLIENT_ID": "c"}))
    assert code == 2 and "MISSING:" in text and "GRAPH_APP_CLIENT_SECRET" in text


def test_a_wrong_secret_is_reported_as_a_refused_sign_in_and_never_printed(tmp_path):
    project(tmp_path, GRAPH)
    bad = {**SECRETS, "GRAPH_APP_CLIENT_SECRET": "a-wrong-secret"}
    code, text = run(check, tmp_path, secrets=EnvSecretProvider(bad), transport=httpx.MockTransport(FakeTenant()))
    assert code == 1 and "2. Sign-in as the app: REFUSED. Microsoft refused the app's sign-in (invalid_client, AADSTS7000215)" in text
    assert "a-wrong-secret" not in text and SECRET not in text


def test_the_check_walks_through_each_step_and_reports_each_person(tmp_path):
    project(tmp_path, GRAPH)
    code, text = run(check, tmp_path, secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant_with_people()))
    assert "1. Secrets: looking for GRAPH_APP_CLIENT_ID, GRAPH_APP_CLIENT_SECRET and GRAPH_APP_TENANT_ID (or AZURE_TENANT_ID)." in text
    assert "2. Sign-in as the app: OK (token valid for about 60 minutes)." in text
    assert "3. OneDrive of 3 of 3 people (folder: Timesheets); counting rows over the last 35 days." in text
    assert f"   1. {ANN}: 1 file(s); the newest is" in text and "2 row(s) and 14h in the period, 0 row(s) it could not read." in text
    assert f"   2. {BOB}: NOT FOUND (" in text
    assert f"   3. {CY}: the OneDrive opens, but no timesheet file matches" in text
    assert code == 1  # two of the three could not be read
    assert "Done. Anything marked NOT FOUND, PERMISSION REFUSED or FAILED needs fixing before the report can include that person." in text


def test_the_check_exits_clean_when_everyone_can_be_read(tmp_path):
    project(tmp_path, {"graph": {"people": [ANN], "folder": "Timesheets"}})
    code, text = run(check, tmp_path, secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant_with_people()))
    assert code == 0 and "NOT FOUND" not in text and "Done. Everyone checked can be read, so the report can include them." in text


def test_the_check_prints_counts_and_emails_but_never_a_name_or_task_text(tmp_path):
    project(tmp_path, GRAPH)
    _, text = run(check, tmp_path, secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant_with_people()))
    for private in ("Ann Perera", "Secret task text", "More text", "RSA-42"):
        assert private not in text


def test_a_refused_permission_stops_the_check_with_what_to_ask_for(tmp_path):
    project(tmp_path, GRAPH)
    tenant = tenant_with_people()
    tenant.fail["/children"] = 403
    code, text = run(check, tmp_path, secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant))
    assert code == 1 and "PERMISSION REFUSED." in text and "Files.Read.All" in text and f"3. {CY}" not in text  # it stops at the first refusal


def test_the_limit_chooses_how_many_people_are_tried(tmp_path):
    project(tmp_path, GRAPH)
    _, text = run(check, tmp_path, "--limit", "1", secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant_with_people()))
    assert "OneDrive of 1 of 3 people" in text and BOB not in text


def test_a_file_that_cannot_be_read_is_reported_for_that_person(tmp_path):
    project(tmp_path, {"graph": {"people": [ANN], "folder": "Timesheets"}})
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"this is not a workbook", folder="Timesheets")
    code, text = run(check, tmp_path, secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant))
    assert code == 1 and "the newest could not be read: Timesheet_2026.xlsx is not a readable .xlsx workbook" in text


# ---- the scripts


@pytest.mark.parametrize("name", ["timesheet_activity_report", "worklog_check_graph"])
def test_importing_a_script_never_reads_the_real_env_file(name):
    before = dict(os.environ)
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert dict(os.environ) == before



def test_a_person_who_is_not_found_alone_is_enough_to_make_the_check_fail(tmp_path):
    project(tmp_path, {"graph": {"people": [ANN, BOB], "folder": "Timesheets"}})
    code, text = run(check, tmp_path, secrets=EnvSecretProvider(SECRETS), transport=httpx.MockTransport(tenant_with_people()))
    assert code == 1 and f"2. {BOB}: NOT FOUND" not in text and f"   2. {BOB}: NOT FOUND (" in text
