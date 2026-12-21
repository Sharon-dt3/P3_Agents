"""One pass of the observe-only Worklog reminder agent for one project and one day.

It reads Jira's activity once for the last working days, finds the people who were active on the day and recorded less than a full day, asks the model one
question about each, checks the answer in code and writes down what it would do. A person's day is judged once. It spends at most PER_RUN model calls in
a pass and a day's cap in all (WORKLOG_REMINDER_AGENT_CALLS_A_DAY). It never messages anyone: this module takes no publisher and imports none.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from p1.llm.structured import generate_structured
from p1.prompts import PromptRegistry
from worklog.config import ProjectConfig
from worklog.reminder_agent.judgement import Judgement, ReminderDraft, check
from worklog.reminder_agent.situation import (
    Situation,
    situations_for,
    working_days_ending,
)
from worklog.reminder_agent.store import Costs, JudgementStore
from worklog.sources.base import SourceError

logger = logging.getLogger(__name__)

CAPABILITY = "worklog_reminder_agent"
ENV_SWITCH = "WORKLOG_REMINDER_AGENT"
ENV_DAILY_CAP = "WORKLOG_REMINDER_AGENT_CALLS_A_DAY"
DEFAULT_DAILY_CAP = 40
PER_RUN = 15
ANSWER_TOKENS = 1200
GIVE_UP_AFTER_FAILURES = 2
PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """On only when set to exactly 1: it spends model calls, so it is off until someone says so."""
    return (os.environ if env is None else env).get(ENV_SWITCH, "") == "1"


def daily_cap(env: Mapping[str, str] | None = None) -> int:
    raw = (os.environ if env is None else env).get(ENV_DAILY_CAP, "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_DAILY_CAP
    except ValueError:
        return DEFAULT_DAILY_CAP


class _Counting:
    """The gateway, remembering what the calls for one person-day cost."""

    def __init__(self, gateway) -> None:
        self._gateway = gateway
        self.model, self.prompt_tokens, self.completion_tokens, self.cache_hit = "", 0, 0, True

    def generate(self, *args, **kwargs):
        response = self._gateway.generate(*args, **kwargs)
        self.model = response.model
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        self.cache_hit = self.cache_hit and response.cache_hit
        return response


def _look(situation: Situation, gateway, registry: PromptRegistry, store: JudgementStore, now: datetime) -> Judgement:
    template = registry.get(CAPABILITY)
    prompt = template.render(
        now=now.isoformat(), day=situation.day.isoformat(), person_key=situation.key,
        recorded=f"{situation.recorded_minutes} minutes", expected=f"{situation.expected_minutes} minutes",
        facts_block="\n".join(f"- {fact.id} | {fact.text}" for fact in situation.facts),
    )
    counting = _Counting(gateway)
    draft = generate_structured(counting, prompt, ReminderDraft, tool_name="reminder_judgement", max_tokens=ANSWER_TOKENS)
    judgement = check(draft, situation)
    store.record(
        judgement, now=now,
        costs=Costs(counting.model, template.version, counting.prompt_tokens, counting.completion_tokens, counting.cache_hit),
    )
    return judgement


def run_reminder_agent(
    config: ProjectConfig,
    reader,
    day: date,
    *,
    gateway,
    db_path: str | Path,
    now: datetime | None = None,
    registry: PromptRegistry | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Judgement]:
    """The judgements written in this pass. Never raises: a person who cannot be judged is logged and left for the next pass."""
    if not enabled(env):
        return []
    now = now or datetime.now(timezone.utc)
    registry, store = registry or PromptRegistry(PROMPTS_DIR), JudgementStore(db_path)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    allowed = min(PER_RUN, daily_cap(env) - store.looks_since(day_start))
    done: list[Judgement] = []
    if allowed <= 0:
        return done
    try:
        first = working_days_ending(config, day)[0]
        summary = reader.read(first - timedelta(days=0), day, now=now)
        reminded = {key: last for key, last in store.last_reminders(config.project_id, day).items()}
        due = [s for s in situations_for(summary, config, day, reminded=reminded) if not store.already_judged(config.project_id, s.key, day)]
        failures = 0
        for situation in due:
            if len(done) >= allowed or failures >= GIVE_UP_AFTER_FAILURES:
                break
            try:
                done.append(_look(situation, gateway, registry, store, now))
            except Exception as exc:  # noqa: BLE001 - one person must not stop the others, or the worker
                failures += 1
                logger.warning("reminder agent could not judge one person-day in %s: %s: %s", config.project_id, type(exc).__name__, exc)
    except SourceError as exc:
        logger.warning("reminder agent could not read the activity source for %s, so nothing was judged: %s", config.project_id, exc)
    except Exception as exc:  # noqa: BLE001 - the agent is an observer: it must never cost the worker a tick
        logger.warning("reminder agent pass failed for %s: %s: %s", config.project_id, type(exc).__name__, exc)
    return done
