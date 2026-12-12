"""
Per-channel weekly roll-up (CHN-19).

"Rates and trends are computed, never estimated by a model. The
narrative sentence is the only generated part." Every section of this
roll-up except the last is rendered directly from
p1.reporting.weekly_facts.WeeklyFacts -- participation rates, the
week-over-week trend, recurring blockers, decisions, and unanswered
questions are all plain arithmetic and verbatim quotes of the authors'
own message text, with no model call anywhere in their rendering. The
model is asked for exactly one thing: a single closing sentence of
narrative prose giving the week's overall tone, given everything above
it as a briefing.

That one sentence is not allowed to state a number. This is enforced,
not merely requested: WeeklyNarrativeDraft's own field_validator rejects
any digit character in the returned text, which p1.llm.structured.
generate_structured() treats exactly like any other schema validation
failure -- it retries automatically with the validator's own message
fed back as feedback, the same retry loop CHN-13's structured drafts
already use for an invalid label or a malformed field. A model that
tries to restate "3 decisions" or "40%" simply gets asked again, up to
generate_structured's own max_attempts, rather than that figure ever
reaching the rendered roll-up -- see DECISION_LOG.md for why this is a
validator, not just a prompt instruction.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date as date_type
from pathlib import Path

from pydantic import BaseModel, field_validator

from p1.config.schema import ChannelConfig
from p1.llm.structured import generate_structured
from p1.prompts import Prompt, PromptRegistry
from p1.config.calendar import to_local
from p1.reporting import question_answers
from p1.reporting.facts import DailyFact, inert_markdown, plain_text, replies_to_questions
from p1.reporting.weekly_facts import (
    ParticipationTrend,
    RecurringBlocker,
    WeeklyFact,
    WeeklyFacts,
    gather_weekly_facts,
    weekly_questions,
)
from p1.storage.db import DEFAULT_DB_PATH
from p1.storage.digests_repo import DigestStore
from p1.storage.members_repo import resolve_display_name

# Renders a member_id as a person's name. The default is the raw id, so a
# caller with no members table (a unit test) is unchanged; the real
# generate_weekly_rollup() passes a db-backed resolver.
NameOf = Callable[[str], str]


def _raw_id(member_id: str) -> str:
    return member_id

WEEKLY_ROLLUP_CAPABILITY = "chn19_weekly_narrative"

# A quoted message is cut to this many characters. Live, 2026-11-13: one
# blocker quote was a whole multi-page test report.
QUOTE_LIMIT = 200
NARRATIVE_MAX_WORDS = 60
NARRATIVE_MAX_SENTENCES = 3


def short_quote(text: str, limit: int = QUOTE_LIMIT) -> str:
    """A person's message as a short, safe quote: plain text, links made
    inert, cut at a word boundary with "…" when longer than limit."""
    quote = inert_markdown(plain_text(text))
    if len(quote) <= limit:
        return quote
    cut = quote[:limit].rsplit(" ", 1)[0] or quote[:limit]
    return cut.rstrip(" ,;:-") + "…"


def _source(permalink: str, *, cut: bool = False) -> str:
    """The link to the original message. When the quote above it was cut, the
    link says so, so a reader knows the full text is one click away."""
    if not permalink:
        return ""
    return f" ([read the full message]({permalink}))" if cut else f" ([source]({permalink}))"


def _quoted(text: str, permalink: str) -> str:
    """A short quote in double quotes, followed by its source link."""
    quote = short_quote(text)
    cut = quote.endswith("…") and not plain_text(text).rstrip().endswith("…")
    return f'"{quote}"{_source(permalink, cut=cut)}'


class WeeklyNarrativeDraft(BaseModel):
    narrative: str

    @field_validator("narrative")
    @classmethod
    def _no_digits(cls, value: str) -> str:
        if any(char.isdigit() for char in value):
            raise ValueError(
                "the narrative sentence must never contain a digit -- every figure is "
                "already rendered elsewhere in the roll-up; describe the week in words only"
            )
        if len(value.split()) > NARRATIVE_MAX_WORDS:
            raise ValueError(
                f"the narrative must be at most {NARRATIVE_MAX_WORDS} words -- "
                "write two or three short sentences"
            )
        if len(re.findall(r"[.!?](?:\s|$)", value.strip())) > NARRATIVE_MAX_SENTENCES:
            raise ValueError(
                f"the narrative must be at most {NARRATIVE_MAX_SENTENCES} sentences"
            )
        return value


@dataclass(frozen=True)
class WeeklyRollupResult:
    channel_id: str
    week_start: str
    week_end: str
    facts: WeeklyFacts
    narrative: str
    content: str


def _format_pct(rate: float) -> str:
    return f"{round(rate * 100)}%"


def _format_trend(trend: ParticipationTrend) -> str:
    if trend.delta is None:
        return "no prior week to compare"
    points = round(trend.delta * 100)
    prior_pct = _format_pct(trend.prior.rate) if trend.prior.rate is not None else "n/a"
    if points > 0:
        return f"up {points} pts from last week ({prior_pct})"
    if points < 0:
        return f"down {abs(points)} pts from last week ({prior_pct})"
    return f"no change from last week ({prior_pct})"


def _render_participation(facts: WeeklyFacts, name_of: NameOf = _raw_id) -> list[str]:
    lines = ["## Participation", ""]
    for member_id in sorted(facts.participation):
        trend = facts.participation[member_id]
        current = trend.current
        if current.rate is None:
            lines.append(f"- **{name_of(member_id)}**: no working days this week to measure")
            continue
        lines.append(
            f"- **{name_of(member_id)}**: {_format_pct(current.rate)} "
            f"({current.contributed_days} of {current.working_days} working days) "
            f"— {_format_trend(trend)}"
        )
    for excluded in facts.excluded_members:
        lines.append(f"- **{name_of(excluded.member_id)}**: excluded ({excluded.reason})")
    lines.append("")
    return lines


def _render_recurring_blockers(blockers: list[RecurringBlocker], name_of: NameOf = _raw_id) -> list[str]:
    lines = ["## Recurring blockers", ""]
    if not blockers:
        lines.append("No recurring blockers this week.")
    else:
        for blocker in blockers:
            days_str = ", ".join(blocker.days)
            lines.append(f"- **{name_of(blocker.author_id)}** raised a blocker on more than one day this week ({days_str}):")
            permalinks = blocker.permalinks or ("",) * len(blocker.quotes)
            for quote, permalink in zip(blocker.quotes, permalinks):
                lines.append(f"  - {_quoted(quote, permalink)}")
    lines.append("")
    return lines


def _render_fact_list(
    title: str, facts: list[WeeklyFact], empty_text: str, name_of: NameOf = _raw_id,
) -> list[str]:
    lines = [f"## {title}", ""]
    if not facts:
        lines.append(empty_text)
    else:
        for fact in facts:
            lines.append(
                f"- {fact.date}, **{name_of(fact.author_id)}**: {_quoted(fact.body_raw, fact.permalink)}"
            )
    lines.append("")
    return lines


def _render_briefing_block(facts: WeeklyFacts, name_of: NameOf = _raw_id) -> str:
    """The model-facing summary of everything already computed -- this
    MAY include numbers (the model needs real context to write a
    relevant sentence), the rule is only that its OWN output sentence
    may not restate one."""
    lines = []
    for member_id in sorted(facts.participation):
        trend = facts.participation[member_id]
        current = trend.current
        rate_str = _format_pct(current.rate) if current.rate is not None else "n/a"
        lines.append(f"- {name_of(member_id)}: {rate_str} this week ({_format_trend(trend)})")
    for excluded in facts.excluded_members:
        lines.append(f"- {name_of(excluded.member_id)}: excluded this week ({excluded.reason})")
    lines.append(f"- recurring blockers: {len(facts.recurring_blockers)} author(s)")
    lines.append(f"- decisions taken: {len(facts.decisions)}")
    lines.append(f"- questions unanswered all week: {len(facts.unanswered_questions)}")
    return "\n".join(lines)


def generate_weekly_rollup(
    channel_id: str,
    week_end: date_type,
    config: ChannelConfig,
    gateway,
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    prompt_registry: PromptRegistry | None = None,
) -> WeeklyRollupResult:
    facts = gather_weekly_facts(channel_id, week_end, config, db_path=db_path)

    def name_of(member_id: str) -> str:
        return resolve_display_name(member_id, db_path=db_path)

    registry = prompt_registry or PromptRegistry()
    checked = _checked_unanswered(channel_id, week_end, config, gateway, registry, name_of, db_path)
    if checked is not None:
        facts = dataclasses.replace(facts, unanswered_questions=checked)
    prompt: Prompt = registry.get(WEEKLY_ROLLUP_CAPABILITY)
    briefing_block = _render_briefing_block(facts, name_of)
    rendered_prompt = prompt.render(briefing_block=briefing_block)
    draft = generate_structured(
        gateway, rendered_prompt, WeeklyNarrativeDraft, tool_name="weekly_narrative",
    )

    # Bold, not "# ": Teams renders "##" headings but shows a lone "#" literally.
    parts = [f"**{config.display_name} — Weekly Roll-up ({facts.week_start} to {facts.week_end})**", ""]
    parts.extend(_render_participation(facts, name_of))
    parts.extend(_render_recurring_blockers(facts.recurring_blockers, name_of))
    parts.extend(
        _render_fact_list("Decisions this week", facts.decisions, "No decisions were taken this week.", name_of)
    )
    parts.extend(
        _render_fact_list(
            "Questions and requests that went unanswered all week", facts.unanswered_questions,
            "No questions or requests went unanswered all week.", name_of,
        )
    )
    parts.append("## This week in brief")
    parts.append("")
    parts.append(draft.narrative)

    content = "\n".join(parts)

    return WeeklyRollupResult(
        channel_id=channel_id,
        week_start=facts.week_start,
        week_end=facts.week_end,
        facts=facts,
        narrative=draft.narrative,
        content=content,
    )


def _checked_unanswered(
    channel_id: str, week_end: date_type, config: ChannelConfig, gateway, registry: PromptRegistry,
    name_of: NameOf, db_path: str | Path,
) -> list[WeeklyFact] | None:
    """This week's questions that no reply within the week really answers,
    using the same check as the daily summary (p1.reporting.question_answers):
    only a later reply from someone else, posted on or before week_end, can
    answer, and the model's pick is verified in code. A question with no such
    reply is unanswered without any model call. If the check fails, nothing
    is called answered. None when the check is off (P1_ANSWER_CHECK=0); the
    old rule in weekly_facts then stands."""
    if not question_answers.enabled():
        return None
    questions = weekly_questions(channel_id, week_end, config, db_path=db_path)
    if not questions:
        return []
    as_daily = [
        DailyFact(q.message_id, q.author_id, q.body_raw, q.permalink, q.label, q.posted_at, q.thread_root_id)
        for q in questions
    ]
    replies = {
        qid: in_week
        for qid, found in replies_to_questions(as_daily, db_path).items()
        if (in_week := [r for r in found if to_local(r.posted_at, config.timezone).date() <= week_end])
    }
    answers = question_answers.check_answers(gateway, registry, as_daily, replies, name_of) or {}
    return [q for q in questions if q.message_id not in answers]


def generate_and_persist_weekly_rollup(
    channel_id: str,
    week_end: date_type,
    config: ChannelConfig,
    gateway,
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    prompt_registry: PromptRegistry | None = None,
) -> WeeklyRollupResult:
    result = generate_weekly_rollup(
        channel_id, week_end, config, gateway, db_path=db_path, prompt_registry=prompt_registry,
    )
    DigestStore(db_path).record(
        channel_id=channel_id,
        date=result.week_end,
        type="weekly",
        content=result.content,
        idempotency_key=f"{channel_id}:{result.week_end}:weekly",
    )
    return result
