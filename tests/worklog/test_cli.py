from __future__ import annotations

import json
from datetime import datetime, timezone

import yaml
from spine.approval.proposals import ProposalStore

from worklog.cli import main
from worklog.secrets import EnvSecretProvider
from worklog.testing import project_data

NOW = datetime(2026, 10, 13, 12, 30, tzinfo=timezone.utc)  # Tuesday 18:00 in Colombo


def entries_file(base, name="entries.json", project="p"):
    rows = [
        {"entry_id": "1", "source": "jira", "identity": "acc-ann", "work_date": "2026-10-13", "minutes": 480, "description": "PROJ-1 Login", "ref": "https://example.invalid/1"},
        {"entry_id": "2", "source": "jira", "identity": "acc-bob", "work_date": "2026-10-13", "minutes": 300, "description": "PROJ-2 Export", "ref": "https://example.invalid/2"},
    ]
    (base / name).write_text(json.dumps({"project_id": project, "entries": rows}), encoding="utf-8")


def project_file(base, name, **overrides):
    folder = base / "config" / "projects"
    folder.mkdir(parents=True, exist_ok=True)
    data = project_data(**overrides)
    (folder / name).write_text(yaml.safe_dump(data), encoding="utf-8")


def base_with_one_project(tmp_path, **overrides):
    entries_file(tmp_path)
    project_file(tmp_path, "p.yaml", project_id="p", sources=["mock"], mock={"entries": "entries.json"}, **overrides)
    return tmp_path


def run(tmp_path, *args, secrets=None, block=False):
    out: list[str] = []
    code = main(list(args), secrets=secrets or EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: NOW, block=block, print_fn=out.append)
    return code, "\n".join(out)


def test_check_lists_each_project_and_exits_clean_when_all_can_start(tmp_path):
    base_with_one_project(tmp_path)
    code, text = run(tmp_path, "--check")
    assert code == 0
    assert "p (Asia/Colombo): sources ready" in text
    assert "daily at 17:30" in text and "weekly on Fri at 17:45" in text


def test_check_exits_with_an_error_and_names_a_project_that_cannot_start(tmp_path):
    base_with_one_project(tmp_path)
    project_file(tmp_path, "q.yaml", project_id="q", sources=["jira"], jira={"base_url": "https://j.example.invalid", "project_keys": ["Q"]})
    code, text = run(tmp_path, "--check")
    assert code == 1
    assert "p (Asia/Colombo): sources ready" in text
    assert "q (Asia/Colombo): CANNOT START" in text
    assert "JIRA_API_TOKEN" in text


def test_check_reports_a_bad_project_file_and_still_lists_the_good_one(tmp_path):
    base_with_one_project(tmp_path)
    (tmp_path / "config" / "projects" / "bad.yaml").write_text("project_id: x\n", encoding="utf-8")
    code, text = run(tmp_path, "--check")
    assert code == 1
    assert "SKIPPED bad.yaml" in text
    assert "p (Asia/Colombo): sources ready" in text


def test_no_usable_project_files_is_an_error(tmp_path):
    code, text = run(tmp_path, "--check")
    assert code == 2
    assert "nothing to run" in text


def test_once_runs_one_job_prints_the_report_and_posts_nothing_in_shadow_mode(tmp_path):
    base_with_one_project(tmp_path)
    code, text = run(tmp_path, "--once", "--project", "p", "--kind", "daily", "--date", "2026-10-13")
    assert code == 0
    assert "awaiting_approval" in text
    assert "- **Ann**: 8h of 8h" in text
    assert "- **Bob**: 5h of 8h (3h short)" in text
    assert not (tmp_path / "data" / "logs" / "worklog_shadow.log").exists()


def test_after_a_person_approves_the_next_run_writes_the_report_to_the_shadow_file(tmp_path):
    base_with_one_project(tmp_path)
    run(tmp_path, "--once", "--project", "p", "--kind", "daily", "--date", "2026-10-13")
    store = ProposalStore(tmp_path / "data" / "worklog.db")
    (pending,) = store.list_by_status("pending")
    store.approve(pending.id, approver_id="lead@example.invalid")
    code, text = run(tmp_path, "--once", "--project", "p", "--kind", "daily", "--date", "2026-10-13")
    assert code == 0 and text.startswith("published")
    shadow = (tmp_path / "data" / "logs" / "worklog_shadow.log").read_text(encoding="utf-8")
    assert "would post to summary-channel" in shadow
    assert "- **Ann**: 8h of 8h" in shadow


def test_once_needs_its_arguments_and_names_the_choices(tmp_path):
    base_with_one_project(tmp_path)
    assert run(tmp_path, "--once")[0] == 2
    code, text = run(tmp_path, "--once", "--project", "nope", "--kind", "daily", "--date", "2026-10-13")
    assert code == 2 and "No project 'nope'; the projects are p" in text
    code, text = run(tmp_path, "--once", "--project", "p", "--kind", "daily", "--date", "13 Oct")
    assert code == 2 and "--date must look like" in text


def test_once_for_a_project_that_cannot_start_fails_with_the_reason(tmp_path):
    project_file(tmp_path, "q.yaml", project_id="q", sources=["jira"], jira={"base_url": "https://j.example.invalid", "project_keys": ["Q"]})
    code, text = run(tmp_path, "--once", "--project", "q", "--kind", "daily", "--date", "2026-10-13")
    assert code == 1
    assert "failed: cannot run, nothing was posted" in text
    assert "JIRA_API_TOKEN" in text


def test_running_arms_the_catch_up_the_first_time_and_reports_nothing_missed_the_next(tmp_path):
    base_with_one_project(tmp_path)
    code, text = run(tmp_path)
    assert code == 0
    assert "Catch-up: armed now" in text
    assert "Publisher: shadow  (reports are written to a file, nothing is posted)" in text
    assert "Worker running" in text
    code, text = run(tmp_path)
    assert "Catch-up: nothing was missed." in text


def test_a_missed_run_is_made_up_and_named_when_the_worker_starts_again(tmp_path):
    base_with_one_project(tmp_path)
    run(tmp_path)  # arms the ledger at NOW (Tuesday 18:00 Colombo)
    later = datetime(2026, 10, 14, 19, 0, tzinfo=timezone.utc)  # Thursday 00:30 in Colombo: Wednesday's 17:30 run was missed
    out: list[str] = []
    main([], secrets=EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: later, block=False, print_fn=out.append)
    text = "\n".join(out)
    assert "Catch-up: p daily for 2026-10-14" in text


def test_no_catch_up_skips_the_make_up(tmp_path):
    base_with_one_project(tmp_path)
    run(tmp_path)
    later = datetime(2026, 10, 14, 19, 0, tzinfo=timezone.utc)
    out: list[str] = []
    main(["--no-catch-up"], secrets=EnvSecretProvider({}), base_dir=tmp_path, now_fn=lambda: later, block=False, print_fn=out.append)
    assert "Catch-up" not in "\n".join(out)


def test_the_publisher_defaults_to_shadow_and_teams_must_be_asked_for(tmp_path):
    base_with_one_project(tmp_path)
    _, text = run(tmp_path)
    assert "Publisher: shadow" in text


def test_only_limits_the_worker_to_the_named_projects(tmp_path):
    base_with_one_project(tmp_path)
    entries_file(tmp_path, "entries2.json", project="q")
    project_file(tmp_path, "q.yaml", project_id="q", sources=["mock"], mock={"entries": "entries2.json"})
    code, text = run(tmp_path, "--check", "--only", "q")
    assert code == 0
    assert "q (Asia/Colombo): sources ready" in text
    assert "p (Asia/Colombo)" not in text
    code, text = run(tmp_path, "--check", "--only", "p", "--only", "q")
    assert "p (Asia/Colombo)" in text and "q (Asia/Colombo)" in text


def test_only_with_an_unknown_project_names_the_choices_and_runs_nothing(tmp_path):
    base_with_one_project(tmp_path)
    code, text = run(tmp_path, "--only", "nope")
    assert code == 2 and "No project 'nope'; the projects are p." in text
    assert "Worker running" not in text


def test_a_project_left_out_by_only_gets_no_scheduled_jobs(tmp_path):
    base_with_one_project(tmp_path)
    entries_file(tmp_path, "entries2.json", project="q")
    project_file(tmp_path, "q.yaml", project_id="q", sources=["mock"], mock={"entries": "entries2.json"})
    _, text = run(tmp_path, "--only", "q")
    assert "q (Asia/Colombo)" in text and "p (Asia/Colombo)" not in text
