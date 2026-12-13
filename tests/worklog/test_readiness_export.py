"""The Jira readiness export (PL-15): what is written for DEB's panel is what Jira holds, a missing value stays missing, time is the time logged, and a read that
fails leaves the last file where it was. A simulated Jira only; nothing real is read."""

from __future__ import annotations

import importlib.util
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from p1.storage.db import init_db
from tests.worklog.test_jira_activity import (
    BASE,
    NOW,
    SETTINGS,
    FakeJira,
    issue,
    stamp,
    worklog_for,
)
from worklog import cli
from worklog.http import HttpClient
from worklog.jira_activity import JiraActivityReader
from worklog.readiness_export import (
    JiraReadinessReader,
    ReadinessData,
    ReadinessExporter,
    write_readiness_database,
)
from worklog.runner import RunLedger, Worker
from worklog.sources import SourceError
from worklog.testing import RecordingPublisher


class FakeJiraWithFacts(FakeJira):
    """The simulated Jira with the fields the export reads: issue type, estimates (seconds) and last update."""

    def _raw(self, i, with_history):
        raw = super()._raw(i, with_history)
        extra = i.get("extra", {})
        raw["fields"].update(
            {"issuetype": {"name": extra.get("kind", "Task")}, "timeoriginalestimate": extra.get("estimate"), "timeestimate": extra.get("remaining"), "updated": extra.get("updated", i["created"])}
        )
        return raw


def ticket(key, *, kind="Task", estimate=None, remaining=None, updated=None, **fields):
    made = issue(key, **fields)
    made["extra"] = {"kind": kind, "estimate": estimate, "remaining": remaining, "updated": updated or made["created"]}
    return made


def reader(fake: FakeJira) -> JiraReadinessReader:
    client = HttpClient(BASE, auth=("e", "t"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return JiraReadinessReader(client, SETTINGS)


def read(fake: FakeJira, **kw):
    return reader(fake).read_readiness(now=NOW, window_days=kw.pop("window_days", 14), **kw)


HOUR = 3600
ISSUES = [
    ticket("RSA-1", title="Plan", category="indeterminate", assignee="Ann Lee", estimate=8 * HOUR, remaining=3 * HOUR, updated=stamp(21), created=stamp(1)),
    ticket("RSA-2", title="Ship", category="done", assignee="Bob Roy", estimate=0, remaining=None, resolved=stamp(2), updated=stamp(2), created=stamp(1)),
    ticket("RSA-3", title="Nobody's", category="new", updated=stamp(1), created=stamp(1)),
    ticket("CNP-1", title="A story", kind="Story", category="indeterminate", assignee="Ann Lee", estimate=2 * HOUR, remaining=2 * HOUR, project="CNP", updated=stamp(20)),
    ticket("CNP-2", title="A bug", kind="Bug", category="done", assignee="Ann Lee", project="CNP", updated=stamp(5)),
]
PROJECTS = {"RSA": "Rural Support", "CNP": "Care Network"}


def jira(extra_worklogs=()) -> FakeJiraWithFacts:
    return FakeJiraWithFacts(ISSUES, projects=PROJECTS, worklogs=list(extra_worklogs))


def test_each_issue_is_written_as_jira_holds_it() -> None:
    data = read(jira())
    by_key = {i.item_id: i for i in data.items}

    assert sorted(by_key) == ["CNP-1", "CNP-2", "RSA-1", "RSA-2", "RSA-3"]
    one, two, three = by_key["RSA-1"], by_key["RSA-2"], by_key["RSA-3"]
    assert (one.project, one.owner, one.estimate_hours, one.remaining_hours, one.done, one.kind, one.state) == ("Rural Support", "Ann Lee", 8.0, 3.0, False, "Task", "In Progress")
    assert one.updated_on == date(2026, 10, 21)
    assert (two.done, two.closed_on, two.estimate_hours, two.remaining_hours) == (True, date(2026, 10, 2), 0.0, None)  # a zero estimate is a value
    assert (three.owner, three.estimate_hours, three.remaining_hours, three.closed_on) == (None, None, None, None)
    assert one.url == f"{BASE}/browse/RSA-1"


def test_a_done_issue_with_no_resolution_date_is_written_without_one() -> None:
    unresolved = ticket("RSA-9", category="done", assignee="Ann Lee", updated=stamp(20))  # moved to Done without a resolution

    data = read(FakeJiraWithFacts([unresolved], projects=PROJECTS))

    assert data.items[0].done and data.items[0].closed_on is None  # not its last update, not its creation


def test_a_date_is_the_projects_calendar_day() -> None:
    late = ticket("RSA-8", category="done", resolved="2026-10-21T23:00:00.000+0000", updated="2026-10-21T23:30:00.000+0000")  # 04:30 on the 22nd in Colombo

    item = read(FakeJiraWithFacts([late], projects=PROJECTS)).items[0]

    assert (item.closed_on, item.updated_on) == (date(2026, 10, 22), date(2026, 10, 22))


def test_issue_types_can_be_chosen_whatever_their_case() -> None:
    data = read(jira(), kinds=("bug", "STORY"))

    assert sorted(i.item_id for i in data.items) == ["CNP-1", "CNP-2"]


def test_time_is_the_time_logged_by_person_and_day() -> None:
    plan = ISSUES[0]
    logs = [
        worklog_for(plan, wid=1, account="a", name="Ann Lee", day=20, seconds=2 * HOUR),
        worklog_for(plan, wid=2, account="a", name="Ann Lee", day=20, seconds=HOUR),  # the same person and day add up
        worklog_for(ISSUES[3], wid=3, account="b", name="Bob Roy", day=21, seconds=4 * HOUR),
    ]

    effort = read(jira(logs)).effort

    assert [(e.project, e.person, e.day, e.minutes) for e in effort] == [
        ("Rural Support", "Ann Lee", date(2026, 10, 20), 180),
        ("Care Network", "Bob Roy", date(2026, 10, 21), 240),
    ]


def test_time_is_counted_over_exactly_the_window_ending_today() -> None:
    plan = ISSUES[0]  # a 14-day window ending 22 Oct starts on 9 Oct
    logs = [worklog_for(plan, wid=1, day=8), worklog_for(plan, wid=2, day=9), worklog_for(plan, wid=3, day=22), worklog_for(plan, wid=4, day=23)]

    days = [e.day for e in read(jira(logs)).effort]

    assert days == [date(2026, 10, 9), date(2026, 10, 22)]


def test_no_time_logged_is_no_rows_and_not_zero_rows() -> None:
    assert read(jira()).effort == []


def test_a_jira_that_cannot_be_read_is_a_source_error() -> None:
    with pytest.raises(SourceError, match="refused access"):
        read(FakeJiraWithFacts(ISSUES, projects=PROJECTS, fail={"/search/jql": 403}))


def test_an_account_that_can_browse_no_project_is_a_source_error() -> None:
    with pytest.raises(SourceError, match="no projects"):
        read(FakeJiraWithFacts([], projects={}))


def test_the_file_has_the_standard_tables_and_is_replaced_whole(tmp_path: Path) -> None:
    path = tmp_path / "data" / "readiness.db"
    write_readiness_database(path, read(jira()))
    write_readiness_database(path, read(jira()))

    with sqlite3.connect(path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        meta = dict(db.execute("SELECT key, value FROM readiness_meta"))
        count = db.execute("SELECT COUNT(*) FROM readiness_items").fetchone()[0]
    assert tables == {"readiness_meta", "readiness_items", "readiness_effort", "readiness_known", "readiness_capacity", "readiness_sprints"}
    assert meta["version"] == "2" and meta["exported_at"].startswith("2026-10-22T08:00")
    assert count == 5
    assert sorted(p.name for p in path.parent.iterdir()) == ["readiness.db"]  # no half-written file left behind


def test_every_request_is_a_read() -> None:
    fake = jira([worklog_for(ISSUES[0])])
    read(fake)

    assert {r.method for r in fake.requests if "worklog/list" not in r.url.path} == {"GET"}
    assert all(r.method == "POST" for r in fake.requests if "worklog/list" in r.url.path)  # Jira's way of asking for worklogs by id; it changes nothing


# ---- the daily export inside the worker


def activity_reader(fake: FakeJira) -> JiraActivityReader:
    client = HttpClient(BASE, auth=("e", "t"), transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return JiraActivityReader(client, SETTINGS)


def exporter(tmp_path: Path, fake: FakeJira, **kw) -> ReadinessExporter:
    made = ReadinessExporter.from_sources([activity_reader(fake)], tmp_path / "data" / "readiness.db", now_fn=lambda: NOW, **kw)
    assert made is not None
    return made


def rows(path: Path, table: str = "readiness_items") -> int:
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_an_export_writes_the_file_from_the_workers_own_jira_reader(tmp_path: Path) -> None:
    made = exporter(tmp_path, jira())

    line = made.export()

    assert "5 issues" in line and "Plan" not in line  # counts only
    assert rows(made.path) == 5


def test_a_failed_read_is_a_line_not_an_error_and_leaves_the_last_file(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    made = exporter(tmp_path, jira())
    made.export()
    before = made.path.read_bytes()
    broken = ReadinessExporter([JiraReadinessReader.of(activity_reader(FakeJiraWithFacts(ISSUES, projects=PROJECTS, fail={"/search/jql": 401})))], made.path, now_fn=lambda: NOW)

    with caplog.at_level("WARNING"):
        line = broken.export()

    assert "failed, the last file is unchanged" in line
    assert made.path.read_bytes() == before
    assert "last file is unchanged" in caplog.text


def test_an_unexpected_error_never_escapes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = exporter(tmp_path, jira())
    monkeypatch.setattr(made, "_read", lambda: 1 / 0)

    assert "failed, the last file is unchanged" in made.export()


def test_a_second_export_while_one_runs_does_nothing(tmp_path: Path) -> None:
    made = exporter(tmp_path, jira())
    assert made._running.acquire(blocking=False)

    assert made.export() == "an export is already running"
    assert not made.path.exists()


def test_a_project_two_readers_both_cover_is_written_once(tmp_path: Path) -> None:
    both = ReadinessExporter.from_sources([activity_reader(jira()), activity_reader(jira())], tmp_path / "r.db", now_fn=lambda: NOW)
    assert both is not None

    both.export()  # a duplicate would break the file's key and raise

    assert rows(both.path) == 5


def test_no_jira_source_means_no_exporter(tmp_path: Path) -> None:
    assert ReadinessExporter.from_sources([object(), None], tmp_path / "r.db") is None


def test_a_file_is_stale_when_missing_or_older_than_twenty_hours(tmp_path: Path) -> None:
    made = exporter(tmp_path, jira())
    assert made.is_stale(NOW)
    made.export()
    stamp_now = NOW.timestamp()
    os.utime(made.path, (stamp_now, stamp_now))

    assert not made.is_stale(NOW + timedelta(hours=19))
    assert made.is_stale(NOW + timedelta(hours=21))


def make_worker(tmp_path: Path, now: datetime = NOW) -> Worker:
    db = tmp_path / "w.db"
    return Worker([], publisher=RecordingPublisher(), db_path=db, ledger=RunLedger(db, now=now), now_fn=lambda: now)


def test_the_export_is_one_daily_job_of_its_own_in_jiras_timezone(tmp_path: Path) -> None:
    jobs = {j.id: j for j in make_worker(tmp_path).scheduler(readiness=exporter(tmp_path, jira())).get_jobs()}

    assert "worklog_readiness" in jobs
    trigger = jobs["worklog_readiness"].trigger
    assert "hour='6'" in str(trigger) and "minute='0'" in str(trigger)
    assert str(trigger.timezone) == "Asia/Colombo"
    assert jobs["worklog_readiness"].max_instances == 1
    assert jobs["worklog_readiness"].misfire_grace_time == 18 * 3600  # asleep at 06:00: it runs when the machine wakes


def test_a_start_with_no_recent_file_exports_soon_and_one_with_a_recent_file_does_not(tmp_path: Path) -> None:
    made = exporter(tmp_path, jira())
    stale = {j.id for j in make_worker(tmp_path).scheduler(readiness=made).get_jobs()}
    made.export()
    stamp_now = NOW.timestamp()
    os.utime(made.path, (stamp_now, stamp_now))
    fresh = {j.id for j in make_worker(tmp_path).scheduler(readiness=made).get_jobs()}

    assert "worklog_readiness_start" in stale
    assert "worklog_readiness_start" not in fresh and "worklog_readiness" in fresh


def test_without_an_exporter_the_scheduler_is_what_it_was(tmp_path: Path) -> None:
    assert sorted(j.id for j in make_worker(tmp_path).scheduler(retry_missed=False).get_jobs()) == ["worklog_health"]


def test_the_export_touches_no_proposal_and_posts_nothing(tmp_path: Path) -> None:
    from spine.approval.proposals import ProposalStore

    worker = make_worker(tmp_path)
    init_db(tmp_path / "w.db")

    exporter(tmp_path, jira()).export()

    assert worker._publisher.posts == []
    assert ProposalStore(tmp_path / "w.db").list_by_status("pending") == []


# ---- the commands

CONFIG = """
project_id: jira-activity
display_name: Jira activity
report: jira_activity
timezone: Asia/Colombo
working_days: [Mon, Tue, Wed, Thu, Fri]
jira:
  base_url: https://dt3.example.invalid
publish:
  target_channel_id: "19:abc@thread.tacv2"
  approvers: [someone@example.invalid]
"""


def load_script():
    spec = importlib.util.spec_from_file_location("export_readiness", Path(__file__).resolve().parents[2] / "scripts" / "export_readiness.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def run_script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake: FakeJira, *args: str) -> tuple[int, Path]:
    script = load_script()
    config = tmp_path / "project.yaml"
    config.write_text(CONFIG)
    out = tmp_path / "out" / "readiness.db"
    monkeypatch.setattr(script, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(script, "build_activity_reader", lambda settings, secrets: activity_reader(fake))
    return script.main(["--config", str(config), "--out", str(out), *args]), out


def test_the_command_writes_the_file_and_prints_counts_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_script(monkeypatch, tmp_path, jira())

    printed = capsys.readouterr().out
    assert code == 0
    assert "Wrote 5 issues (every type) in 2 project(s)" in printed
    assert "Ann Lee" not in printed and "Plan" not in printed
    assert rows(out) == 5


def test_the_command_can_choose_issue_types_and_refuses_a_contradiction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_script(monkeypatch, tmp_path, jira(), "--kind", "Bug")
    assert code == 0 and rows(out) == 1

    (tmp_path / "again").mkdir()
    code, _ = run_script(monkeypatch, tmp_path / "again", jira(), "--all-kinds", "--kind", "Bug")
    assert code == 2 and "cannot be used together" in capsys.readouterr().out


def test_the_command_that_cannot_read_leaves_the_last_file_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_script(monkeypatch, tmp_path, jira())
    assert code == 0
    before = out.read_bytes()

    code, _ = run_script(monkeypatch, tmp_path, FakeJiraWithFacts(ISSUES, projects=PROJECTS, fail={"/search/jql": 401}))

    assert code == 1 and "nothing written" in capsys.readouterr().out
    assert out.read_bytes() == before


def test_the_worker_command_says_when_it_exports_and_can_be_told_not_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    projects = tmp_path / "config" / "projects"
    projects.mkdir(parents=True)
    (projects / "jira.yaml").write_text(CONFIG)
    monkeypatch.setenv("JIRA_EMAIL", "e@example.invalid")
    monkeypatch.setenv("JIRA_API_TOKEN", "t")

    def run(*extra: str) -> list[str]:
        lines: list[str] = []
        cli.main(list(extra), base_dir=tmp_path, block=False, print_fn=lines.append)
        return lines

    on = run()
    off = run("--no-readiness-export")

    assert any(line.startswith("Readiness export: every type of issues to data/readiness.db daily at 06:00 (Asia/Colombo)") for line in on)
    assert not any(line.startswith("Readiness export") for line in off)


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
