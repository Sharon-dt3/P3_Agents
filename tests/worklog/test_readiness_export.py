"""The Azure DevOps readiness export (PL-15): what is written for DEB's panel is what Azure DevOps holds, a missing value stays missing, and a read that fails
leaves the last file where it was. A simulated Azure DevOps only; nothing real is read."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from tests.worklog.test_azure_devops_activity import (
    ANN,
    BOB,
    COMPLETED,
    ORG,
    FakeOrg,
    update,
    work_item,
)
from worklog.azure_devops_activity import AzureDevOpsActivityReader
from worklog.http import HttpClient
from worklog.readiness_export import (
    CLOSED_DATE,
    ORIGINAL_ESTIMATE,
    REMAINING_WORK,
    AzureDevOpsReadinessReader,
    ReadinessData,
    write_readiness_database,
)
from worklog.sources import AzureDevOpsSettings, SourceError

SETTINGS = AzureDevOpsSettings(organization_url=ORG, project="", timezone="Asia/Colombo")
NOW = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)  # 13:30 Thursday in Colombo


def item(*, estimate=None, remaining=None, **fields):
    made = work_item(**fields)
    made["fields"][ORIGINAL_ESTIMATE] = estimate
    made["fields"][REMAINING_WORK] = remaining
    return made


def reader(fake: FakeOrg) -> AzureDevOpsReadinessReader:
    client = HttpClient(ORG, auth=("", "pat"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return AzureDevOpsReadinessReader(client, SETTINGS)


def read(fake: FakeOrg, **kw):
    return reader(fake).read_readiness(now=NOW, window_days=kw.pop("window_days", 14), **kw)


ORG_ITEMS = {
    "Alpha": {
        1: item(title="Plan", state="Doing", assigned=ANN, estimate=8, remaining=3, changed="2026-12-09T05:00:00Z"),
        2: item(title="Ship", state="Done", assigned=BOB, estimate=0, closed="2026-12-02T10:00:00Z", changed="2026-12-02T10:00:00Z"),
        3: item(title="Nobody's", state="To Do", changed="2026-11-01T05:00:00Z"),
        4: item(title="Dropped", state="Removed", assigned=ANN),
    }
}


def test_each_work_item_is_written_as_azure_devops_holds_it() -> None:
    data = read(FakeOrg(ORG_ITEMS))
    by_id = {i.item_id: i for i in data.items}

    assert sorted(by_id) == ["1", "2", "3"]  # the removed one is not part of the work
    one, two, three = by_id["1"], by_id["2"], by_id["3"]
    assert (one.owner, one.estimate_hours, one.remaining_hours, one.done, one.kind, one.state) == ("Ann Lee", 8.0, 3.0, False, "Task", "Doing")
    assert one.updated_on == date(2026, 12, 9)
    assert (two.done, two.closed_on, two.estimate_hours, two.remaining_hours) == (True, date(2026, 12, 2), 0.0, None)  # a zero estimate is a value
    assert (three.owner, three.estimate_hours, three.closed_on) == (None, None, None)
    assert one.url == f"{ORG}/Alpha/_workitems/edit/1"


def test_a_missing_value_stays_missing_and_is_not_filled_from_another_date() -> None:
    gap = item(title="Closed with no date", state="Done", assigned=ANN, changed="2026-12-03T05:00:00Z")
    gap["fields"]["Microsoft.VSTS.Common.ResolvedDate"] = "2026-12-03T05:00:00Z"
    gap["fields"]["Microsoft.VSTS.Common.StateChangeDate"] = "2026-12-03T05:00:00Z"

    [made] = read(FakeOrg({"Alpha": {9: gap}})).items

    assert made.done is True
    assert made.closed_on is None  # the activity report would say 3 Dec here; the panel must not


def test_dates_are_the_projects_calendar_days() -> None:
    late = item(title="Late", assigned=ANN, changed="2026-12-09T20:00:00Z")  # 01:30 on the 10th in Colombo

    [made] = read(FakeOrg({"Alpha": {9: late}})).items

    assert made.updated_on == date(2026, 12, 10)
    assert CLOSED_DATE in work_item()["fields"]


def test_only_the_asked_for_kinds_are_exported() -> None:
    mixed = {"Alpha": {1: item(title="A task", kind="Task"), 2: item(title="A bug", kind="Bug", state="Active")}}

    assert [i.kind for i in read(FakeOrg(mixed), kinds=("bug",)).items] == ["Bug"]


def test_time_is_written_for_each_person_and_day_and_marked_by_the_edit() -> None:
    worked = item(
        title="Plan",
        state="Doing",
        assigned=ANN,
        updates=[
            update(1, ANN, "2026-12-01T04:00:00Z", **{COMPLETED: 2}),
            update(2, ANN, "2026-12-01T09:00:00Z", **{COMPLETED: {"oldValue": 2, "newValue": 3}}),
            update(3, BOB, "2026-12-03T04:00:00Z", **{COMPLETED: {"oldValue": 3, "newValue": 4.5}}),
        ],
        changed="2026-12-03T04:00:00Z",
    )

    data = read(FakeOrg({"Alpha": {1: worked}}))

    assert [(e.project, e.person, e.day, e.minutes) for e in data.effort] == [
        ("Alpha", "Ann Lee", date(2026, 12, 1), 180),
        ("Alpha", "Bob Roy", date(2026, 12, 3), 90),
    ]


def test_time_is_counted_over_exactly_the_window_ending_today() -> None:
    edges = item(
        title="Edges",
        state="Doing",
        assigned=ANN,
        updates=[
            update(1, ANN, "2026-11-26T04:00:00Z", **{COMPLETED: 1}),  # the day before a 14-day window ending 10 Dec
            update(2, ANN, "2026-11-27T04:00:00Z", **{COMPLETED: {"oldValue": 1, "newValue": 2}}),  # its first day
            update(3, ANN, "2026-12-10T04:00:00Z", **{COMPLETED: {"oldValue": 2, "newValue": 3}}),  # its last day
        ],
        changed="2026-12-10T04:00:00Z",
    )

    days = [e.day for e in read(FakeOrg({"Alpha": {1: edges}})).effort]

    assert days == [date(2026, 11, 27), date(2026, 12, 10)]


def test_a_project_the_token_cannot_open_is_listed_and_the_others_are_still_exported() -> None:
    fake = FakeOrg({"Alpha": ORG_ITEMS["Alpha"], "Secret": {}}, fail={"/Secret/_apis/wit/workitemtypes": 403, "/Secret/_apis/wit/wiql": 403})

    data = read(fake)

    assert {i.project for i in data.items} == {"Alpha"}
    assert any("Secret" in problem for problem in data.problems)


def test_when_nothing_can_be_read_it_is_an_error_and_nothing_is_written(tmp_path: Path) -> None:
    fake = FakeOrg({"Alpha": ORG_ITEMS["Alpha"]}, fail={"/_apis/projects": 401})
    out = tmp_path / "readiness.db"

    with pytest.raises(SourceError, match="401"):
        read(fake)

    assert not out.exists()


def test_the_file_has_the_standard_tables_and_replaces_the_old_one_whole(tmp_path: Path) -> None:
    out = tmp_path / "data" / "readiness.db"
    write_readiness_database(out, read(FakeOrg(ORG_ITEMS)))
    write_readiness_database(out, read(FakeOrg({"Alpha": {1: ORG_ITEMS["Alpha"][1]}})))

    with sqlite3.connect(out) as db:
        columns = {t: [c[1] for c in db.execute(f"PRAGMA table_info({t})")] for t in ("readiness_meta", "readiness_items", "readiness_effort", "readiness_known", "readiness_capacity")}
        items = db.execute("SELECT item_id, owner, estimate_hours, done FROM readiness_items").fetchall()
        meta = dict(db.execute("SELECT key, value FROM readiness_meta"))
    assert columns == {
        "readiness_meta": ["key", "value"],
        "readiness_items": ["project", "item_id", "title", "kind", "state", "done", "owner", "estimate_hours", "remaining_hours", "closed_on", "updated_on", "url", "start_on", "end_on", "actual_hours", "sprint"],
        "readiness_effort": ["project", "person", "day", "minutes"],
        "readiness_known": ["project", "kind", "name"],
        "readiness_capacity": ["project", "person", "hours"],
    }
    assert items == [("1", "Ann Lee", 8.0, 0)]  # the second write replaced the first
    assert meta == {"exported_at": "2026-12-10T08:00:00+00:00", "version": "2"}
    assert [p.name for p in out.parent.iterdir()] == ["readiness.db"]  # no half-written file left beside it


def test_the_exporter_only_reads(tmp_path: Path) -> None:
    fake = FakeOrg(ORG_ITEMS)
    read(fake)

    assert {r.method for r in fake.requests} <= {"GET", "POST"}
    assert all("/wit/wiql" in r.url.path or "/wit/workitemsbatch" in r.url.path for r in fake.requests if r.method == "POST")


def test_it_is_a_reader_of_the_same_organisation_as_the_activity_report() -> None:
    assert issubclass(AzureDevOpsReadinessReader, AzureDevOpsActivityReader)


# ---- the command that writes the file

CONFIG = """
project_id: azure-devops-activity
display_name: Azure DevOps activity
report: azure_devops_activity
timezone: Asia/Colombo
working_days: [Mon, Tue, Wed, Thu, Fri]
azure_devops:
  organization_url: https://dev.azure.com/dt3
  projects: [Alpha]
publish:
  target_channel_id: "19:abc@thread.tacv2"
  approvers: [someone@example.invalid]
"""


def run_script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake: FakeOrg, *args: str) -> tuple[int, Path]:
    import importlib.util

    spec = importlib.util.spec_from_file_location("export_readiness", Path(__file__).resolve().parents[2] / "scripts" / "export_readiness.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    config = tmp_path / "project.yaml"
    config.write_text(CONFIG)
    out = tmp_path / "out" / "readiness.db"
    monkeypatch.setenv("AZURE_DEVOPS_PAT", "pat")
    monkeypatch.setattr(script, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(script, "HttpClient", lambda url, auth: HttpClient(url, auth=auth, transport=httpx.MockTransport(fake), sleep=lambda s: None))
    return script.main(["--config", str(config), "--out", str(out), *args]), out


def test_the_command_writes_the_file_and_prints_counts_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_script(monkeypatch, tmp_path, FakeOrg(ORG_ITEMS))

    printed = capsys.readouterr().out
    assert code == 0
    assert "Wrote 3 work items (Task, Bug) in 1 project(s)" in printed
    assert "Ann Lee" not in printed and "Plan" not in printed  # no name and no title
    with sqlite3.connect(out) as db:
        assert db.execute("SELECT COUNT(*) FROM readiness_items").fetchone() == (3,)


def test_the_command_that_cannot_read_leaves_the_last_file_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_script(monkeypatch, tmp_path, FakeOrg(ORG_ITEMS))
    assert code == 0
    before = out.read_bytes()

    code, _ = run_script(monkeypatch, tmp_path, FakeOrg(ORG_ITEMS, fail={"/Alpha/_apis/wit/workitemtypes": 401, "/Alpha/_apis/wit/wiql": 401}))

    assert code == 1
    assert "nothing written" in capsys.readouterr().out
    assert out.read_bytes() == before


MIXED = {"Alpha": {1: item(title="A task", kind="Task", assigned=ANN, estimate=2), 2: item(title="A bug", kind="Bug", state="Active", assigned=ANN, estimate=1),
                   3: item(title="A story", kind="User Story", state="Active"), 4: item(title="An epic", kind="Epic", state="Active")}}


def kinds_written(out: Path) -> list[str]:
    with sqlite3.connect(out) as db:
        return sorted(row[0] for row in db.execute("SELECT DISTINCT kind FROM readiness_items"))


def test_by_default_only_tasks_and_bugs_are_exported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_script(monkeypatch, tmp_path, FakeOrg(MIXED))

    assert code == 0
    assert kinds_written(out) == ["Bug", "Task"]  # a story or an epic carries no estimate or owner in Azure DevOps
    assert "(Task, Bug)" in capsys.readouterr().out


def test_every_type_can_still_be_exported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out = run_script(monkeypatch, tmp_path, FakeOrg(MIXED), "--all-kinds")

    assert code == 0
    assert kinds_written(out) == ["Bug", "Epic", "Task", "User Story"]


def test_a_chosen_type_replaces_the_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out = run_script(monkeypatch, tmp_path, FakeOrg(MIXED), "--kind", "User Story")

    assert code == 0
    assert kinds_written(out) == ["User Story"]


def test_all_kinds_and_a_chosen_kind_together_are_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_script(monkeypatch, tmp_path, FakeOrg(MIXED), "--all-kinds", "--kind", "Task")

    assert code == 2
    assert not out.exists()
    assert "cannot be used together" in capsys.readouterr().out


EMPTY = ReadinessData(NOW, [], [])


# ---- two writers at once (the worker's daily job, and a refresh from DEB)


def test_each_writer_uses_a_temporary_file_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    moved: list[Path] = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda src, dst: (moved.append(Path(src)), real(src, dst))[1])

    write_readiness_database(tmp_path / "readiness.db", EMPTY)

    assert moved and str(os.getpid()) in moved[0].name  # a second process names its own, so neither writes into the other's


def test_a_temporary_file_a_stopped_writer_left_is_cleared_when_it_is_old_and_not_otherwise(tmp_path: Path) -> None:
    old, recent = tmp_path / "readiness.db.111.writing", tmp_path / "readiness.db.222.writing"
    old.write_bytes(b"x")
    recent.write_bytes(b"x")
    long_ago = datetime.now(timezone.utc).timestamp() - 2 * 3600
    os.utime(old, (long_ago, long_ago))

    write_readiness_database(tmp_path / "readiness.db", EMPTY)

    assert not old.exists() and recent.exists()  # one under an hour old may belong to a run still going
