"""
Per-channel daily summary (CHN-13).

Facts in code, prose from the model -- the split the WBS row itself
names as what "lets the digest be regenerated without factual drift":

  1. p1.reporting.facts.gather_daily_facts reads the classifications and
     messages tables directly (never the model) to decide WHAT happened
     today: which messages were classified update/blocker/decision/question,
     on this channel, on this day, by a roster member, not deleted, and (for
     a question) not yet answered by any thread reply. This is the same
     kind of pure, DB-derived computation CHN-10's ledger already is --
     nothing here is the model's impression of what moved. That
     fact-gathering code lives in its own module, with no import of
     p1.llm or p1.prompts anywhere in it, specifically so
     tests/unit/test_no_inline_prompts.py (SPN-05) -- which only scans
     model-calling modules for prompt-shaped literals -- never has reason
     to flag this module's own long SQL text as a suspected inline prompt.
     See p1.reporting.facts's own docstring for the full rationale.

  2. The model (Claude API, via SPN-03's generate_structured) is asked
     only to turn each fact into one line of plain prose, one section at
     a time, never to decide what counts as a fact in the first place.

  3. Every line the model returns is passed through SPN-06's grounding
     kernel before it is allowed into the rendered digest -- see
     _generate_section_lines for why the message_lookup used here is
     deliberately scoped to just that section's own facts, not the
     general sqlite-backed lookup grounding/message_lookup.py provides.

  4. The participation section (CHN-10's ledger, read fresh via
     build_ledger rather than the persisted participation table, so a
     digest never reports a stale ledger) is rendered directly from
     code with no model call at all -- there is no prose to write for a
     roster diff. The rendering itself (CHN-14) lives in its own
     module, p1.reporting.participation_rendering, for the same reason
     facts.py is split out of this one: the exact wording
     ("no message posted" / "posted, but no update" /
     "excluded - on the exceptions list") is a design decision this
     digest and every future one must render identically, not a detail
     that belongs to this particular digest's assembly code. See that
     module's own docstring and DECISION_LOG.md.

A channel with no traffic produces an honest empty summary: when a
section's fact list is empty, _generate_section_lines returns
immediately without ever calling the model -- the empty section is
rendered as a plain, honest statement ("No updates were posted today."),
never left for the model to fill in with invented content.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as date_type
from pathlib import Path

from pydantic import BaseModel

from p1.config.schema import ChannelConfig
from p1.grounding.kernel import (
    FactualLine,
    GroundingFailure,
    GroundingResult,
    MessageLookup,
    ground_with_retry,
)
from p1.llm.structured import generate_structured
from p1.participation.ledger import ParticipationRecord, build_ledger
from p1.prompts import Prompt, PromptRegistry
from p1.reporting.commit_section import commit_section
from p1.reporting.blocker_followup import FollowUp, find_blocker_followups
from p1.reporting.facts import (
    SECTION_ORDER,
    DailyFact,
    gather_daily_facts,
    inert_markdown,
    plain_text,
    render_facts_block,
    replies_to_questions,
)
from p1.reporting.participation_rendering import render_participation_section
from p1.reporting.question_answers import Answer, check_answers
from p1.storage.db import DEFAULT_DB_PATH
from p1.storage.digests_repo import DigestStore
from p1.storage.members_repo import resolve_display_name

DAILY_SUMMARY_CAPABILITY = "chn13_daily_summary"

_SECTION_TITLES = {
    "what_moved": "What moved",
    "blockers": "Blockers raised",
    "decisions": "Decisions taken",
    "questions": "Questions and requests still awaiting a reply",
}

# What the prompt calls this section -- matches the WBS row's own
# wording exactly, so the model is asked for precisely what the
# acceptance test names.
_SECTION_PROMPT_LABELS = {
    "what_moved": "what moved",
    "blockers": "blockers raised",
    "decisions": "decisions taken",
    "questions": "questions and requests still awaiting a reply",
}

_EMPTY_SECTION_TEXT = {
    "what_moved": "No updates were posted today.",
    "blockers": "No blockers were raised today.",
    "decisions": "No decisions were taken today.",
    "questions": "No questions or requests are awaiting a reply today.",
}


class DraftLine(BaseModel):
    """The model's own one-line prose for exactly one input fact.
    message_id is expected to be echoed back exactly as given -- the
    grounding kernel is what actually enforces that it is, not this
    schema, since a schema can only check shape, not truth."""

    message_id: str
    text: str
    quote: str | None = None


class DailySummarySectionDraft(BaseModel):
    lines: list[DraftLine]


@dataclass(frozen=True)
class DailySummaryResult:
    channel_id: str
    date: str
    section_lines: dict[str, list[FactualLine]]
    dropped: dict[str, list[GroundingFailure]]
    participation: list[ParticipationRecord]
    answered_questions: list[DailyFact]
    content: str
    blocker_follow_ups: dict[int, FollowUp] = field(default_factory=dict)
    question_answers: dict[str, Answer] = field(default_factory=dict)


# The model writes a line (or several) per fact. A fixed 1024-token answer limit was enough for a quiet day,
# but a busy section is cut off mid-answer, which comes back empty and fails the whole digest (live, 2026-10-07:
# seven "what moved" facts, three attempts, each stopped at exactly 1024). The room grows with the facts.
_MIN_ANSWER_TOKENS = 1024
_TOKENS_PER_FACT = 600
_MAX_ANSWER_TOKENS = 8192


def _answer_budget(fact_count: int) -> int:
    return max(_MIN_ANSWER_TOKENS, min(_MAX_ANSWER_TOKENS, _TOKENS_PER_FACT * fact_count))


def _generate_section_lines(
    gateway,
    prompt: Prompt,
    section_prompt_label: str,
    facts: list[DailyFact],
):
    """Returns a GroundingResult for one section. Calls the model at
    most once per retry attempt, and never at all when facts is empty --
    an empty section is an honest fact, not a prompt to fill in.

    The message_lookup handed to the grounding kernel is built ONLY from
    this section's own facts, deliberately not the general
    sqlite-backed lookup grounding/message_lookup.py provides for other
    callers. A message_id that resolves to some OTHER real message
    elsewhere in the store (a different day, a different section, a
    different channel entirely) is not a fact this section was ever
    given, and reference-or-drop alone can't tell the difference -- only
    scoping the lookup to exactly the facts this call handed the model
    can. See DECISION_LOG.md."""
    if not facts:
        return GroundingResult()

    facts_block = render_facts_block(facts)
    facts_by_id = {fact.message_id: fact.body_raw for fact in facts}
    message_lookup: MessageLookup = facts_by_id.get

    def generate_fn(feedback: str | None) -> list[FactualLine]:
        feedback_block = f"\n{feedback}\n" if feedback else ""
        rendered = prompt.render(
            section_label=section_prompt_label,
            facts_block=facts_block,
            feedback_block=feedback_block,
        )
        draft = generate_structured(
            gateway, rendered, DailySummarySectionDraft, tool_name="daily_summary_section",
            max_tokens=_answer_budget(len(facts)),
        )
        return [
            FactualLine(text=line.text, message_id=line.message_id, quote=line.quote)
            for line in draft.lines
        ]

    return ground_with_retry(generate_fn, message_lookup)


def _render_digest_markdown(
    display_name: str,
    day: date_type,
    section_lines: dict[str, list[FactualLine]],
    permalink_by_id: dict[str, str],
    participation: list[ParticipationRecord],
    answered_questions: list[DailyFact],
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    roster_size: int | None = None,
    blocker_follow_ups: dict[int, FollowUp] | None = None,
    author_by_id: dict[str, str] | None = None,
    question_answers: dict[str, Answer] | None = None,
    commit_lines: list[str] | None = None,
) -> str:
    # Bold, not "# ": Teams renders "##" headings but shows a lone "#" literally.
    parts = [f"**{display_name} — Daily Summary ({day.isoformat()})**", ""]

    def who(message_id: str, author_id: str | None = None) -> str:
        # "Who did what": the author is looked up in code from the line's own
        # message_id, never written by the model, so a line can't carry the
        # wrong name.
        author_id = author_id or (author_by_id or {}).get(message_id)
        if not author_id:
            return ""
        return f"**{resolve_display_name(author_id, db_path=db_path)}:** "

    for section in SECTION_ORDER:
        parts.append(f"## {_SECTION_TITLES[section]}")
        lines = section_lines[section]
        if not lines:
            parts.append(f"- {_EMPTY_SECTION_TEXT[section]}")
        else:
            for number, line in enumerate(lines, start=1):
                permalink = permalink_by_id.get(line.message_id, "")
                note = ""
                follow_up = (blocker_follow_ups or {}).get(number) if section == "blockers" else None
                if follow_up is not None:
                    # Checked in code (see blocker_followup): the words and a link, not a claim that it is resolved.
                    note = f" — later today: “{inert_markdown(follow_up.quote)}” ([source]({follow_up.permalink}))"
                parts.append(f"- {who(line.message_id)}{line.text} ([source]({permalink})){note}")
        parts.append("")

        # Rendered directly from code, right after "questions still
        # awaiting an answer", never through the model -- "was this
        # answered" is already a deterministic, code-computed fact (see
        # facts._answered_question_ids), no prose judgment call for a
        # model to make. Without this, a question correctly detected
        # AND correctly found answered rendered identically to one
        # never detected as a question at all -- both were just absent
        # (2026-10-01, see DECISION_LOG.md). This makes that real,
        # otherwise invisible distinction provable from the digest
        # itself, not just from the database.
        if section == "questions":
            parts.append("## Questions and requests answered today")
            if not answered_questions:
                parts.append("- No questions or requests were answered today.")
            else:
                for fact in answered_questions:
                    answer = (question_answers or {}).get(fact.message_id)
                    if answer is None:
                        note = " — answered."
                    else:
                        # Checked in code (see question_answers): a real piece of a later reply in the same thread.
                        answerer = resolve_display_name(answer.author_id, db_path=db_path) if answer.author_id else "someone"
                        source = f" ([source]({answer.permalink}))" if answer.permalink else ""
                        note = f" — answered by {answerer}: “{inert_markdown(answer.quote)}”{source}"
                    question = inert_markdown(plain_text(fact.body_raw))
                    parts.append(f"- {who(fact.message_id, fact.author_id)}{question} ([source]({fact.permalink})){note}")
            parts.append("")

    parts.extend(commit_lines or [])  # read from git in code (see commit_section); empty unless repositories are set
    parts.extend(render_participation_section(participation, db_path=db_path, roster_size=roster_size))

    return "\n".join(parts)


def generate_daily_summary(
    channel_id: str,
    day: date_type,
    config: ChannelConfig,
    gateway,
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    prompt_registry: PromptRegistry | None = None,
) -> DailySummaryResult:
    registry = prompt_registry or PromptRegistry()
    prompt = registry.get(DAILY_SUMMARY_CAPABILITY)

    facts_by_section, permalink_by_id, replied_questions = gather_daily_facts(channel_id, day, config, db_path)

    # A reply is not always an answer (see question_answers). Questions no reply answers go back to "still awaiting
    # an answer", before that section is written.
    question_answers = check_answers(
        gateway, registry, replied_questions, replies_to_questions(replied_questions, db_path),
        lambda member_id: resolve_display_name(member_id, db_path=db_path) if member_id else "someone",
    )
    if question_answers is None:  # switched off: the old rule, any later reply from someone else counts
        question_answers = {}
        answered_questions = replied_questions
    else:
        answered_questions = [q for q in replied_questions if q.message_id in question_answers]
        facts_by_section["questions"] = sorted(
            facts_by_section["questions"] + [q for q in replied_questions if q.message_id not in question_answers],
            key=lambda fact: fact.posted_at,
        )

    section_lines: dict[str, list[FactualLine]] = {}
    dropped: dict[str, list[GroundingFailure]] = {}
    for section in SECTION_ORDER:
        result = _generate_section_lines(
            gateway, prompt, _SECTION_PROMPT_LABELS[section], facts_by_section[section],
        )
        section_lines[section] = result.grounded_lines
        dropped[section] = result.failures

    blocker_follow_ups = find_blocker_followups(
        gateway,
        registry,
        section_lines["blockers"],
        {fact.message_id: [fact] for fact in facts_by_section["blockers"]},
        [fact for section in SECTION_ORDER for fact in facts_by_section[section]],
        permalink_by_id,
    )

    participation = build_ledger(channel_id, day, config, db_path=db_path)

    author_by_id = {fact.message_id: fact.author_id for facts in facts_by_section.values() for fact in facts}
    content = _render_digest_markdown(
        config.display_name, day, section_lines, permalink_by_id, participation, answered_questions,
        db_path=db_path, roster_size=len(config.roster), blocker_follow_ups=blocker_follow_ups,
        author_by_id=author_by_id, question_answers=question_answers,
        commit_lines=commit_section(config.display_name, channel_id, day, config.timezone),
    )

    return DailySummaryResult(
        channel_id=channel_id,
        date=day.isoformat(),
        section_lines=section_lines,
        dropped=dropped,
        participation=participation,
        answered_questions=answered_questions,
        content=content,
        blocker_follow_ups=blocker_follow_ups,
        question_answers=question_answers,
    )


def generate_and_persist_daily_summary(
    channel_id: str,
    day: date_type,
    config: ChannelConfig,
    gateway,
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    prompt_registry: PromptRegistry | None = None,
) -> DailySummaryResult:
    result = generate_daily_summary(
        channel_id, day, config, gateway, db_path=db_path, prompt_registry=prompt_registry,
    )
    DigestStore(db_path).record(
        channel_id=channel_id,
        date=result.date,
        type="daily",
        content=result.content,
        idempotency_key=f"{channel_id}:{result.date}:daily",
    )
    return result
