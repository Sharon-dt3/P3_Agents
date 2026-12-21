"""One pass of the observe-only blocker agent for one channel.

For each blocker raised in the last few days that is due a look, it builds the situation, asks the model one
question, checks the answer in code and writes down what it would do. A blocker is looked at again when something
new was said after it, or after RELOOK_HOURS when it was still open (time passing can change the right action).
It spends at most PER_RUN model calls in a pass and a day's cap in all (P1_BLOCKER_AGENT_CALLS_A_DAY). It never
posts: this module takes no publisher and imports none. Acting on a judgement is `p1.blocker_agent.sender`'s job.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from p1.blocker_agent.judgement import BlockerJudgementDraft, Judgement, check
from p1.blocker_agent.situation import Situation, moment, open_blockers, situation_for
from p1.blocker_agent.store import Costs, JudgementStore, LastLook
from p1.llm.structured import generate_structured
from p1.prompts import PromptRegistry

logger = logging.getLogger(__name__)

CAPABILITY = "chn24_blocker_agent"
OBSERVING = "chn24_blocker_agent_observing"
ACTING = "chn24_blocker_agent_acting"
"""What the model is told its words will come to: two short prompts of their own, in prompts/."""
ENV_SWITCH = "P1_BLOCKER_AGENT"
ENV_SENDS = "P1_BLOCKER_AGENT_SENDS"
ENV_DAILY_CAP = "P1_BLOCKER_AGENT_CALLS_A_DAY"
DEFAULT_DAILY_CAP = 60
PER_RUN = 6
RELOOK_HOURS = 3.0
ANSWER_TOKENS = 1500
GIVE_UP_AFTER_FAILURES = 2


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """On only when set to exactly 1: it spends model calls, so it is off until someone says so."""
    return (os.environ if env is None else env).get(ENV_SWITCH, "") == "1"


def sends_enabled(env: Mapping[str, str] | None = None) -> bool:
    """On only when set to exactly 1, and only with the agent itself on: then its nudges and escalations are sent by the
    agent, with no one approving them (p1.blocker_agent.sender). Off, it only writes down what it would do."""
    source = os.environ if env is None else env
    return source.get(ENV_SENDS, "") == "1" and enabled(source)


def daily_cap(env: Mapping[str, str] | None = None) -> int:
    raw = (os.environ if env is None else env).get(ENV_DAILY_CAP, "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_DAILY_CAP
    except ValueError:
        return DEFAULT_DAILY_CAP


def due_for_look(last: LastLook | None, later_seen: int, now: datetime) -> bool:
    if last is None:
        return True
    if later_seen != last.later_seen:
        return True
    return last.status == "open" and now - moment(last.judged_at) >= timedelta(hours=RELOOK_HOURS)


class _Counting:
    """The gateway, remembering what the calls for one blocker cost."""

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


def _people_block(situation: Situation) -> str:
    return "\n".join(f"- {person} ({role})" for person, role in sorted(situation.people.items())) or "- (none known)"


def _history_block(situation: Situation) -> str:
    h = situation.history
    wait = "no earlier blocker was answered" if h.median_hours_to_first_reply is None else f"typically {h.median_hours_to_first_reply} hours"
    return (
        f"- Nudges sent in the last 14 days: {h.nudges_sent}\n- Escalations sent in the last 14 days: {h.escalations_sent}\n"
        f"- Earlier blockers looked at: {h.earlier_blockers}; time to a first reply from someone else: {wait}"
    )


def _line(said, now: datetime) -> str:
    hours = round((now - said.posted_at).total_seconds() / 3600, 1)
    return f'- {said.message_id} | {said.posted_at.isoformat()} | {said.author_id} | {hours}h ago | "{said.text}"'


def _prompt(registry: PromptRegistry, situation: Situation, now: datetime, env: Mapping[str, str] | None = None):
    template = registry.get(CAPABILITY)
    later = "\n".join(_line(m, now) for m in situation.later) or "- (nothing has been said since)"
    return template, template.render(
        consequence=registry.get(ACTING if sends_enabled(env) else OBSERVING).render().strip(), now=now.isoformat(), people_block=_people_block(situation), history_block=_history_block(situation),
        blocker_block=_line(situation.blocker, now), later_block=later,
    )


def _look(
    situation: Situation, gateway, registry: PromptRegistry, store: JudgementStore, now: datetime, env: Mapping[str, str] | None = None,
) -> Judgement:
    template, prompt = _prompt(registry, situation, now, env)
    counting = _Counting(gateway)
    draft = generate_structured(counting, prompt, BlockerJudgementDraft, tool_name="blocker_judgement", max_tokens=ANSWER_TOKENS)
    judgement = check(draft, situation, now)
    store.record(
        judgement, now=now, later_seen=len(situation.later),
        costs=Costs(counting.model, template.version, counting.prompt_tokens, counting.completion_tokens, counting.cache_hit),
    )
    return judgement


def run_blocker_agent(
    channel_id: str,
    *,
    gateway,
    db_path: str | Path,
    now: datetime | None = None,
    registry: PromptRegistry | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Judgement]:
    """The judgements written in this pass. Never raises: a blocker that cannot be judged is logged and left for the next pass."""
    if not enabled(env):
        return []
    now = now or datetime.now(timezone.utc)
    registry, store = registry or PromptRegistry(), JudgementStore(db_path)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    allowed = min(PER_RUN, daily_cap(env) - store.looks_since(day_start))
    done: list[Judgement] = []
    failures = 0
    try:
        candidates = []
        for blocker in open_blockers(db_path, channel_id, now):
            situation = situation_for(db_path, channel_id, blocker, now)
            last = store.last_look(channel_id, blocker.message_id)
            if due_for_look(last, len(situation.later), now):
                candidates.append((last is not None, last.judged_at if last else "", situation))
        candidates.sort(key=lambda item: (item[0], item[1]))  # never looked at first, then the longest unlooked
        for _seen, _when, situation in candidates:
            if len(done) >= allowed or failures >= GIVE_UP_AFTER_FAILURES:
                break
            try:
                done.append(_look(situation, gateway, registry, store, now, env))
            except Exception as exc:  # noqa: BLE001 - one blocker must not stop the others, or the scheduler
                failures += 1
                logger.warning("blocker agent could not judge one blocker in %s: %s: %s", channel_id, type(exc).__name__, exc)
    except Exception as exc:  # noqa: BLE001 - the agent is an observer: it must never cost the runner a tick
        logger.warning("blocker agent pass failed in %s: %s: %s", channel_id, type(exc).__name__, exc)
    return done
