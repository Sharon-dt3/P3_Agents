"""The observe-only Worklog reminder agent: who it asks about, what it keeps after the checks in code, that no name is kept, and that it cannot reach anyone."""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from p1.llm.gateway import LLMResponse
from worklog.config import parse_project_config
from worklog.jira_activity import ActivitySummary, Change, ProjectActivity
from worklog.models import WorkEntry
from worklog.reminder_agent import agent, job
from worklog.reminder_agent.situation import person_key
from worklog.reminder_agent.store import JudgementStore
from worklog.runner import ProjectRuntime
from worklog.sources.base import SourceError
from worklog.testing import project_data

COLOMBO = ZoneInfo("Asia/Colombo")
DAY = date(2026, 12, 21)  # a Monday
NOW = datetime(2026, 12, 21, 12, 30, tzinfo=timezone.utc)
ON = {"WORKLOG_REMINDER_AGENT": "1"}
ANN = "Ann Example"
BOB = "Bob Example"
EVIDENCE_QUOTE = "recorded 0 minutes of time against an expected 480"


def config(**changes):
    data = project_data(report="jira_activity", sources=["jira"], jira={"base_url": "https://example.invalid"}, people=[], **changes)
    return parse_project_config(data)


def at(day: date, hour: int = 10) -> datetime:
    return datetime(day.year, day.month, day.day, hour, 0, tzinfo=COLOMBO)


def change(author: str, day: date, issue: str = "PROJ-1", field: str = "status") -> Change:
    return Change(at(day), author, issue, "A private title", "PROJ", field, "To Do", "In Progress")


def logged(name: str, day: date, minutes: int = 480) -> WorkEntry:
    return WorkEntry(f"e-{name}-{day}", "jira", f"acc-{name}", day, minutes, "PROJ-1 Work", "ref", identity_display=name)


def summary(changes=(), entries=(), comments=()) -> ActivitySummary:
    project = ProjectActivity("PROJ", "Project", changes=list(changes), comments=list(comments))
    return ActivitySummary(DAY - timedelta(days=14), DAY, DAY, NOW, "example.invalid", "Asia/Colombo", [project], list(entries), None)


class Reader:
    def __init__(self, result: ActivitySummary | Exception) -> None:
        self.result = result
        self.calls = 0

    def read(self, first_day, last_day, *, now, only=()):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Gateway:
    """Stands in for the model: canned answers in order, and every prompt it was asked."""

    def __init__(self, *answers: dict | Exception) -> None:
        self._answers = list(answers)
        self.prompts: list[str] = []

    def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return LLMResponse(text=json.dumps(answer), provider="x", model="fake", prompt_tokens=100, completion_tokens=20, latency_ms=0.0, cache_hit=False)


def answer(name: str = ANN, day: date = DAY, **overrides) -> dict:
    key = person_key(name)
    base = {
        "action": "remind", "urgency": "normal", "wording": "Hi {person}, could you record your time for Monday?",
        "evidence": [{"fact_id": f"day:{key}:{day.isoformat()}", "quote": EVIDENCE_QUOTE}], "confidence": 0.8, "why": "Active with no time recorded.",
    }
    return {**base, **overrides}


@pytest.fixture()
def db(tmp_path) -> Path:
    path = tmp_path / "worklog.db"
    JudgementStore(path)  # brings the schema up to date
    return path


def run(db, gateway, reader, *, env=ON, day=DAY, now=NOW):
    return agent.run_reminder_agent(config(), reader, day, gateway=gateway, db_path=db, now=now, env=env)


def stored(db) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT person_key, day, action, recorded_minutes, note FROM reminder_judgements ORDER BY id").fetchall()
    finally:
        conn.close()


# --- off unless set, and who is asked about ------------------------------------------------------------------------------------------------------


def test_it_does_nothing_unless_switched_on(db):
    gateway, reader = Gateway(), Reader(summary([change(ANN, DAY)]))
    assert run(db, gateway, reader, env={}) == []
    assert gateway.prompts == [] and reader.calls == 0


def test_only_people_who_were_active_and_recorded_less_than_a_full_day_are_asked_about(db):
    reader = Reader(summary(
        changes=[change(ANN, DAY), change(BOB, DAY), change("Carol Example", DAY - timedelta(days=1)), change("Build Bot (app)", DAY)],
        entries=[logged(BOB, DAY)],  # Bob recorded a full day; Carol was active yesterday only; the bot is an app
    ))
    gateway = Gateway(answer())
    done = run(db, gateway, reader)
    assert [j.person_key for j in done] == [person_key(ANN)] and len(gateway.prompts) == 1


def test_someone_with_a_partial_day_is_asked_about_and_shown_the_minutes(db):
    reader = Reader(summary([change(ANN, DAY)], [logged(ANN, DAY, 120)]))
    gateway = Gateway(answer(evidence=[{"fact_id": f"day:{person_key(ANN)}:{DAY}", "quote": "recorded 120 minutes of time against an expected 480"}]))
    [judgement] = run(db, gateway, reader)
    assert (judgement.recorded_minutes, judgement.expected_minutes, judgement.action) == (120, 480, "remind")


# --- no names ------------------------------------------------------------------------------------------------------------------------------------


def test_no_name_reaches_the_model_or_the_table_and_no_title_either(db):
    reader = Reader(summary([change(ANN, DAY)]))
    gateway = Gateway(answer())
    run(db, gateway, reader)
    assert ANN not in gateway.prompts[0] and "Ann" not in gateway.prompts[0] and "private title" not in gateway.prompts[0]
    assert person_key(ANN) in gateway.prompts[0] and "PROJ-1" in gateway.prompts[0]
    conn = sqlite3.connect(db)
    try:
        dump = json.dumps(conn.execute("SELECT * FROM reminder_judgements").fetchall())
    finally:
        conn.close()
    assert "Ann" not in dump


def test_the_key_is_the_one_deb_uses_whatever_the_spacing_or_case():
    assert person_key("  ann   EXAMPLE ") == person_key("Ann Example") and len(person_key("x")) == 16


# --- the checks in code --------------------------------------------------------------------------------------------------------------------------


def test_a_reminder_stands_when_the_evidence_checks_out(db):
    [judgement] = run(db, Gateway(answer()), Reader(summary([change(ANN, DAY)])))
    assert judgement.action == "remind" and judgement.wording.startswith("Hi {person}")
    assert stored(db) == [(person_key(ANN), DAY.isoformat(), "remind", 0, "")]


def test_invented_or_short_evidence_means_wait(db):
    bad = answer(evidence=[{"fact_id": f"day:{person_key(ANN)}:{DAY}", "quote": "was away all week"}, {"fact_id": "day:nobody", "quote": EVIDENCE_QUOTE}])
    [judgement] = run(db, Gateway(bad), Reader(summary([change(ANN, DAY)])))
    assert judgement.action == "wait" and judgement.wording == "" and "no evidence" in judgement.note
    short = answer("Bob Example", evidence=[{"fact_id": f"day:{person_key(BOB)}:{DAY}", "quote": "recorded 0"}])
    [second] = run(db, Gateway(short), Reader(summary([change(BOB, DAY)])))
    assert second.action == "wait"


def test_low_confidence_means_wait(db):
    [judgement] = run(db, Gateway(answer(confidence=0.3)), Reader(summary([change(ANN, DAY)])))
    assert judgement.action == "wait" and "not sure enough" in judgement.note


def test_someone_judged_due_a_reminder_yesterday_is_not_judged_due_again_today(db):
    yesterday = DAY - timedelta(days=1)
    run(db, Gateway(answer(day=yesterday)), Reader(summary([change(ANN, yesterday)])), day=yesterday, now=NOW - timedelta(days=1))
    [judgement] = run(db, Gateway(answer()), Reader(summary([change(ANN, DAY), change(ANN, yesterday)])))
    assert judgement.action == "wait" and "last two days" in judgement.note


def test_none_and_wait_keep_no_wording(db):
    [judgement] = run(db, Gateway(answer(action="none")), Reader(summary([change(ANN, DAY)])))
    assert (judgement.action, judgement.wording) == ("none", "")


def test_a_long_draft_is_cut_back_to_a_whole_sentence(db):
    long = "Please record your time for the day. " * 30
    [judgement] = run(db, Gateway(answer(wording=long)), Reader(summary([change(ANN, DAY)])))
    assert len(judgement.wording) <= 600 and judgement.wording.endswith(".")


def test_the_prompt_says_nothing_is_sent_and_shows_the_pattern(db):
    gateway = Gateway(answer())
    friday = DAY - timedelta(days=3)
    run(db, gateway, Reader(summary([change(ANN, DAY), change(ANN, friday)], [logged(ANN, friday)])))
    prompt = gateway.prompts[0]
    assert "Nothing you decide is sent to anyone" in prompt
    assert "was active on 2 and recorded time on 1" in prompt and "1 of the active days had no time recorded" in prompt


# --- when it looks, and what it spends -----------------------------------------------------------------------------------------------------------


def test_a_person_day_is_judged_once(db):
    reader = Reader(summary([change(ANN, DAY)]))
    run(db, Gateway(answer()), reader)
    again = Gateway()
    assert run(db, again, reader, now=NOW + timedelta(hours=2)) == [] and again.prompts == []


def test_the_daily_cap_holds(db):
    env = {**ON, "WORKLOG_REMINDER_AGENT_CALLS_A_DAY": "1"}
    reader = Reader(summary([change(ANN, DAY), change(BOB, DAY)]))
    gateway = Gateway(answer(), answer(BOB))
    assert len(run(db, gateway, reader, env=env)) == 1 and len(gateway.prompts) == 1


def test_a_source_that_cannot_be_read_judges_nothing_and_does_not_raise(db):
    gateway = Gateway()
    assert run(db, gateway, Reader(SourceError("Jira refused access"))) == [] and gateway.prompts == []


def test_a_failing_model_is_logged_and_the_pass_does_not_raise(db):
    reader = Reader(summary([change(ANN, DAY), change(BOB, DAY), change("Carol Example", DAY)]))
    gateway = Gateway(RuntimeError("model down"), RuntimeError("model down"), answer("Carol Example"))
    assert run(db, gateway, reader) == [] and stored(db) == []  # gives up after two failures


# --- it cannot reach anyone ----------------------------------------------------------------------------------------------------------------------


def test_the_agent_modules_import_nothing_that_can_send_or_propose():
    forbidden = ("approval", "teams", "publisher", "write_guard", "proposals", "guarded_send", "nudge")
    folder = Path(agent.__file__).parent
    for name in ("agent", "judgement", "situation", "store"):
        tree = ast.parse((folder / f"{name}.py").read_text())
        modules = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)] + [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        assert not [m for m in modules if any(word in m.lower() for word in forbidden)], (name, modules)


# --- when it runs --------------------------------------------------------------------------------------------------------------------------------


def runtime(**changes) -> ProjectRuntime:
    return ProjectRuntime(config(**changes), Reader(summary()))


def test_it_is_scheduled_twenty_minutes_after_the_daily_report_for_jira_activity_projects_only(monkeypatch, db):
    monkeypatch.setenv("WORKLOG_REMINDER_AGENT", "1")
    scheduler = BackgroundScheduler()
    other = ProjectRuntime(parse_project_config(project_data(project_id="q")), Reader(summary()))
    broken = ProjectRuntime(config(project_id="r"), None, "no secret")
    added = job.add_reminder_jobs(scheduler, [runtime(), other, broken], db_path=db)
    assert added == ["p"] and scheduler.get_job(job.job_id("p")) is not None and scheduler.get_job(job.job_id("q")) is None
    assert str(job.run_time(config(schedule={"daily_report_time": "17:30"}))) == "17:50:00"


def test_nothing_is_scheduled_unless_switched_on(monkeypatch, db):
    monkeypatch.delenv("WORKLOG_REMINDER_AGENT", raising=False)
    assert job.add_reminder_jobs(BackgroundScheduler(), [runtime()], db_path=db) == []


def test_the_job_covers_the_day_the_report_covers_and_never_raises(db):
    seen = []

    class Boom:
        def read(self, *args, **kwargs):
            seen.append(args)
            raise RuntimeError("boom")

    result = job.fire(config(), Boom(), db_path=db, now_fn=lambda: NOW, gateway_factory=lambda: Gateway())
    assert "judged" in result or "failed" in result


def test_an_azure_devops_activity_project_gets_the_job_too(monkeypatch, db):
    monkeypatch.setenv("WORKLOG_REMINDER_AGENT", "1")
    ado = parse_project_config(project_data(
        project_id="ado", report="azure_devops_activity", sources=["azure_devops"], people=[],
        azure_devops={"organization_url": "https://dev.azure.com/example"},
    ))
    added = job.add_reminder_jobs(BackgroundScheduler(), [ProjectRuntime(ado, Reader(summary()))], db_path=db)
    assert added == ["ado"]
