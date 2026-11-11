"""
Was a question in the daily summary actually answered?

Until now any later reply in the question's thread from someone else counted as an answer. Teams threads are flat,
so that reply is often answering something else or asking its own question (live, 2026-11-10: "do we have the
meeting at 4 today?" was listed as answered because the next reply was someone else's own question).

One extra model call per digest (only when at least one of today's questions has a later reply from someone else)
asks, for each such question, whether one of those replies actually answers it, and to quote the words. Everything
is then checked in code, never taken on the model's word:

- the cited reply must be one of that question's own later replies (same thread, later, someone else);
- the quote must be an exact piece of that reply's plain text;
- the question must be one of the labelled ones (Q1, Q2, ...).

A question with no checked answer is listed as still awaiting an answer. If the check cannot run (the model is
unavailable, or its answer is not valid), no question is called answered: the summary never claims an answer it
could not check. On by default; ``P1_ANSWER_CHECK=0`` switches it off and brings back the old rule, under which
any later reply from someone else counts.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass

from pydantic import BaseModel

from p1.llm.structured import generate_structured
from p1.prompts import PromptRegistry
from p1.reporting.blocker_followup import plain_text
from p1.reporting.facts import DailyFact, Reply

logger = logging.getLogger(__name__)

QUESTION_ANSWERS_CAPABILITY = "chn13_question_answers"
ENV_SWITCH = "P1_ANSWER_CHECK"
_ANSWER_TOKENS = 2048


class DraftAnswer(BaseModel):
    question_id: str  # "Q1", "Q2", ... as labelled in the prompt
    reply_message_id: str
    quote: str


class QuestionAnswersDraft(BaseModel):
    answers: list[DraftAnswer] = []


@dataclass(frozen=True)
class Answer:
    """A reply, checked in code, that answers one question."""

    question_id: str
    reply_message_id: str
    author_id: str | None
    quote: str
    permalink: str


def enabled(env=None) -> bool:
    return (os.environ if env is None else env).get(ENV_SWITCH, "") != "0"


def _question_number(label: str) -> int | None:
    match = re.fullmatch(r"Q?\s*(\d+)", (label or "").strip(), re.IGNORECASE)
    return int(match.group(1)) if match else None


def check_answers(
    gateway,
    registry: PromptRegistry,
    questions: list[DailyFact],
    replies: dict[str, list[Reply]],
    name_of,
    *,
    env=None,
) -> dict[str, Answer] | None:
    """{question message_id: Answer} for the questions a reply really answers. None when the check is switched
    off (the caller then keeps the old rule). Never raises: a failure gives {} (nothing called answered)."""
    if not enabled(env):
        return None
    asked = [q for q in questions if replies.get(q.message_id)]
    if not asked:
        return {}
    try:
        return _check(gateway, registry, asked, replies, name_of)
    except Exception as exc:  # noqa: BLE001 - never cost the digest
        logger.warning("could not check answers, no question marked answered: %s: %s", type(exc).__name__, exc)
        return {}


def _check(gateway, registry, asked, replies, name_of) -> dict[str, Answer]:
    blocks = []
    for number, question in enumerate(asked, start=1):
        lines = [f'Q{number}. {name_of(question.author_id)} asked (posted {question.posted_at}): "{plain_text(question.body_raw)}"']
        for reply in replies[question.message_id]:
            lines.append(
                f"  - message_id: {reply.message_id}\n    from: {name_of(reply.author_id)}\n"
                f'    posted: {reply.posted_at}\n    text: "{plain_text(reply.body_raw)}"'
            )
        blocks.append("\n".join(lines))
    prompt = registry.get(QUESTION_ANSWERS_CAPABILITY).render(questions_block="\n\n".join(blocks))
    draft = generate_structured(gateway, prompt, QuestionAnswersDraft, tool_name="question_answers", max_tokens=_ANSWER_TOKENS)

    found: dict[str, Answer] = {}
    for item in draft.answers:
        number = _question_number(item.question_id)
        if number is None or not 1 <= number <= len(asked):
            continue
        question = asked[number - 1]
        reply = next((r for r in replies[question.message_id] if r.message_id == item.reply_message_id), None)
        quote = plain_text(item.quote)
        if reply is None or question.message_id in found or not quote or quote not in plain_text(reply.body_raw):
            continue
        found[question.message_id] = Answer(
            question_id=question.message_id,
            reply_message_id=reply.message_id,
            author_id=reply.author_id,
            quote=quote,
            permalink=reply.permalink,
        )
    return found
