"""The daily readiness export inside the worker (PL-15, step 163): it is its own job, it reads and writes one file, it can never stop or delay a report, and it
can be switched off. A simulated Azure DevOps only."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from spine.approval.proposals import ProposalStore

from p1.storage.db import init_db
from tests.worklog.test_azure_devops_activity import ORG, FakeOrg
from tests.worklog.test_readiness_export import MIXED, NOW, ORG_ITEMS, SETTINGS
from worklog import cli
from worklog.azure_devops_activity import AzureDevOpsActivityReader
from worklog.http import HttpClient
from worklog.readiness_export import AzureDevOpsReadinessReader, ReadinessExporter
from worklog.runner import RunLedger, Worker
from worklog.testing import RecordingPublisher


def activity_reader(fake: FakeOrg) -> AzureDevOpsActivityReader:
    client = HttpClient(ORG, auth=("", "pat"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return AzureDevOpsActivityReader(client, SETTINGS)


def exporter(tmp_path: Path, fake: FakeOrg, **kw) -> ReadinessExporter:
    made = ReadinessExporter.from_sources([activity_reader(fake)], tmp_path / "data" / "readiness.db", now_fn=lambda: NOW, **kw)
    assert made is not None
    return made


def rows(path: Path, table: str = "readiness_items") -> int:
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_an_export_writes_the_file_from_the_workers_own_azure_devops_reader(tmp_path: Path) -> None:
    made = exporter(tmp_path, FakeOrg(MIXED))

    line = made.export()

    assert "2 work items" in line  # Task and Bug by default
    assert rows(made.path) == 2
    assert "Plan" not in line  # counts only


def test_a_failed_read_is_a_line_not_an_error_and_leaves_the_last_file(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    made = exporter(tmp_path, FakeOrg(ORG_ITEMS))
    made.export()
    before = made.path.read_bytes()
    broken = ReadinessExporter([AzureDevOpsReadinessReader.of(activity_reader(FakeOrg(ORG_ITEMS, fail={"/Alpha/_apis/wit/workitemtypes": 401, "/Alpha/_apis/wit/wiql": 401})))], made.path, now_fn=lambda: NOW)

    with caplog.at_level("WARNING"):
        line = broken.export()

    assert "failed, the last file is unchanged" in line
    assert made.path.read_bytes() == before
    assert "last file is unchanged" in caplog.text


def test_an_unexpected_error_never_escapes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = exporter(tmp_path, FakeOrg(ORG_ITEMS))
    monkeypatch.setattr(made, "_read", lambda: 1 / 0)

    assert "failed, the last file is unchanged" in made.export()


def test_a_second_export_while_one_runs_does_nothing(tmp_path: Path) -> None:
    made = exporter(tmp_path, FakeOrg(ORG_ITEMS))
    assert made._running.acquire(blocking=False)

    assert made.export() == "an export is already running"
    assert not made.path.exists()


def test_a_project_two_readers_both_cover_is_written_once(tmp_path: Path) -> None:
    both = ReadinessExporter.from_sources([activity_reader(FakeOrg(ORG_ITEMS)), activity_reader(FakeOrg(ORG_ITEMS))], tmp_path / "r.db", now_fn=lambda: NOW)
    assert both is not None

    both.export()  # a duplicate would break the file's key and raise

    assert rows(both.path) == 3  # Alpha's three work items that are not removed, once


def test_no_azure_devops_source_means_no_exporter(tmp_path: Path) -> None:
    assert ReadinessExporter.from_sources([object(), None], tmp_path / "r.db") is None


def test_a_file_is_stale_when_missing_or_older_than_twenty_hours(tmp_path: Path) -> None:
    made = exporter(tmp_path, FakeOrg(ORG_ITEMS))
    assert made.is_stale(NOW)
    made.export()
    stamp = NOW.timestamp()
    os.utime(made.path, (stamp, stamp))

    assert not made.is_stale(NOW + timedelta(hours=19))
    assert made.is_stale(NOW + timedelta(hours=21))


def make_worker(tmp_path: Path, now: datetime = NOW) -> Worker:
    db = tmp_path / "w.db"
    return Worker([], publisher=RecordingPublisher(), db_path=db, ledger=RunLedger(db, now=now), now_fn=lambda: now)


def test_the_export_is_one_daily_job_of_its_own_in_the_projects_timezone(tmp_path: Path) -> None:
    jobs = {j.id: j for j in make_worker(tmp_path).scheduler(readiness=exporter(tmp_path, FakeOrg(ORG_ITEMS))).get_jobs()}

    assert "worklog_readiness" in jobs
    trigger = jobs["worklog_readiness"].trigger
    assert "hour='6'" in str(trigger) and "minute='0'" in str(trigger)
    assert str(trigger.timezone) == "Asia/Colombo"
    assert jobs["worklog_readiness"].max_instances == 1
    assert jobs["worklog_readiness"].misfire_grace_time == 18 * 3600  # asleep at 06:00: it runs when the machine wakes


def test_a_start_with_no_recent_file_exports_soon_and_one_with_a_recent_file_does_not(tmp_path: Path) -> None:
    made = exporter(tmp_path, FakeOrg(ORG_ITEMS))
    stale = {j.id for j in make_worker(tmp_path).scheduler(readiness=made).get_jobs()}
    made.export()
    stamp = NOW.timestamp()
    os.utime(made.path, (stamp, stamp))
    fresh = {j.id for j in make_worker(tmp_path).scheduler(readiness=made).get_jobs()}

    assert "worklog_readiness_start" in stale
    assert "worklog_readiness_start" not in fresh and "worklog_readiness" in fresh


def test_without_an_exporter_the_scheduler_is_what_it_was(tmp_path: Path) -> None:
    assert sorted(j.id for j in make_worker(tmp_path).scheduler().get_jobs()) == ["worklog_health", "worklog_retry"]


def test_the_export_touches_no_proposal_and_posts_nothing(tmp_path: Path) -> None:
    worker = make_worker(tmp_path)
    publisher = worker._publisher
    init_db(tmp_path / "w.db")
    made = exporter(tmp_path, FakeOrg(MIXED))

    made.export()

    assert publisher.posts == []
    assert ProposalStore(tmp_path / "w.db").list_by_status("pending") == []


# ---- the command that runs the worker

def test_the_worker_command_says_when_it_exports_and_can_be_told_not_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    projects = tmp_path / "config" / "projects"
    projects.mkdir(parents=True)
    from tests.worklog.test_readiness_export import CONFIG

    (projects / "ado.yaml").write_text(CONFIG)
    monkeypatch.setenv("AZURE_DEVOPS_PAT", "pat")

    def run(*extra: str) -> list[str]:
        lines: list[str] = []
        cli.main(["--no-catch-up", *extra], base_dir=tmp_path, block=False, print_fn=lines.append)
        return lines

    on = run()
    off = run("--no-readiness-export")

    assert any(line.startswith("Readiness export: Task and Bug work items to data/readiness.db daily at 06:00 (Asia/Colombo)") for line in on)
    assert not any(line.startswith("Readiness export") for line in off)
