"""One model call about one message, and nothing taken on the model's word.

The model says whether the message challenges the summary and points at the messages that show it. Here every
pointer is checked: the message must be one it was given, the quoted words must be exactly in it, and words quoted
from the summary must be in the summary. A "the summary is wrong" with no proof left becomes "no evidence".
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from p1.challenge.find import Message
from p1.llm.gateway import LLMGatewayError
from p1.llm.structured import generate_structured
from p1.prompts import PromptRegistry
from p1.reporting.blocker_followup import plain_text

logger = logging.getLogger("p1.challenge")

CAPABILITY = "chn25_summary_challenge"
_TOKENS = 2048
_TEXT_LIMIT = 800  # characters of one message shown to the model
_SUMMARY_LIMIT = 6000
_EXPLANATION_LIMIT = 300

DISPUTE, QUESTION, OTHER = "dispute", "question", "other"
WRONG, RIGHT, NO_EVIDENCE = "summary_wrong", "summary_right", "no_evidence"
NOT_LISTED = "not_listed"


class DraftEvidence(BaseModel):
    message: str  # "M1", "M2", ... as labelled in the prompt
    quote: str
    belongs_in: Literal["update", "blocker", "decision", "question", "not_listed"]


class ChallengeDraft(BaseModel):
    complaint: str = ""  # first, so the model settles what is said about the summary before it names the kind
    kind: Literal["dispute", "question", "other"]
    verdict: Literal["summary_wrong", "summary_right", "no_evidence"] = NO_EVIDENCE
    evidence: list[DraftEvidence] = []
    summary_quote: str = ""
    explanation: str = ""


@dataclass(frozen=True)
class Evidence:
    message: Message
    quote: str
    belongs_in: str


@dataclass(frozen=True)
class Judgement:
    kind: str
    verdict: str
    evidence: tuple[Evidence, ...] = ()
    summary_quote: str = ""
    explanation: str = ""


@dataclass(frozen=True)
class Question:
    """What the model is asked about: already worded, with its evidence in order (the first is M1)."""

    summary_day: str
    summary_time: str
    summary_text: str
    evidence: tuple[tuple[Message, str], ...]  # (message, its one-line heading)
    thread: tuple[str, ...]
    arrived: str
    author: str
    message_text: str
    under_summary: bool  # a reply in the summary's thread: it is about the summary, whatever its words
    message_id: str = ""


def _short(text: str, limit: int = _TEXT_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + " ..."


_GENDERED = re.compile(r"\b(?:he|she|him|her|his|hers|himself|herself)\b", re.IGNORECASE)


def safe_sentence(text: str) -> str:
    """The model's own words, made safe to post: one line, no links, no Markdown that could hide one, and short.
    A sentence that guesses somebody's gender is not posted at all: the quoted messages still carry the answer."""
    flat = re.sub(r"https?://\S+|www\.\S+", "", plain_text(text or ""))
    flat = re.sub(r"[\[\]()<>*_`#|]", " ", flat)
    flat = re.sub(r"\s+", " ", flat).strip()
    if _GENDERED.search(flat):
        return ""
    return flat if len(flat) <= _EXPLANATION_LIMIT else flat[:_EXPLANATION_LIMIT].rsplit(" ", 1)[0] + " ..."


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_LABEL = re.compile(r"\bM(\d+)\b")


def without_labels(text: str, count: int) -> str:
    """The text without any sentence naming a message by the label the model was given it under: nobody else has the labels."""
    kept = [s for s in _SENTENCE_END.split(text or "") if not any(1 <= int(n) <= count for n in _LABEL.findall(s))]
    return " ".join(kept)


def _complains(draft: ChallengeDraft, question: Question) -> bool:
    """A new message in the channel is about the summary only if it says so in its own words: a late update is just an update."""
    words = plain_text(draft.complaint)
    return question.under_summary or (bool(words) and words in plain_text(question.message_text))


class _NoStandIn:
    """The gateway, without the local model answering the one long question in Claude's place."""

    def __init__(self, gateway):
        self._gateway = gateway

    def generate(self, prompt, **kwargs):
        return self._gateway.generate(prompt, fallback=False, **kwargs)


def judge(gateway, question: Question, *, registry: PromptRegistry | None = None) -> Judgement:
    """May raise: the caller leaves the message for the next pass."""
    blocks = [
        f'M{number}. {heading}\n    "{_short(message.text)}"'
        for number, (message, heading) in enumerate(question.evidence, start=1)
    ]
    registry = registry or PromptRegistry()
    prompt = registry.get(CAPABILITY).render(
        summary_day=question.summary_day,
        summary_time=question.summary_time,
        summary_text=_short(question.summary_text, _SUMMARY_LIMIT),
        messages_block="\n".join(blocks) or "(none)",
        thread_block="\n".join(_short(line) for line in question.thread) or "(nothing)",
        arrived=question.arrived,
        author=question.author,
        message_text=_short(question.message_text),
    )
    draft = None
    if getattr(gateway, "provider", None) != "ollama":
        try:
            draft = generate_structured(_NoStandIn(gateway), prompt, ChallengeDraft, tool_name="summary_challenge", max_tokens=_TOKENS)
        except LLMGatewayError as exc:
            logger.warning("Claude did not judge a challenge, so the local route does: %s", exc)
    if draft is None:
        # imported here, because that module builds on this one
        from p1.challenge.judge_local import local_draft

        draft = local_draft(gateway, question, registry)
    return checked(draft, question)


def checked(draft: ChallengeDraft, question: Question) -> Judgement:
    if draft.kind == OTHER or not _complains(draft, question):
        return Judgement(OTHER, NO_EVIDENCE)
    evidence: list[Evidence] = []
    seen: set[str] = set()
    for item in draft.evidence:
        match = re.fullmatch(r"M?\s*(\d+)", item.message.strip(), re.IGNORECASE)
        number = int(match.group(1)) if match else 0
        if not 1 <= number <= len(question.evidence):
            continue
        message = question.evidence[number - 1][0]
        quote = plain_text(item.quote)
        if message.id in seen or not quote or quote not in message.text:
            continue
        seen.add(message.id)
        evidence.append(Evidence(message, quote, item.belongs_in))
    summary_quote = plain_text(draft.summary_quote)
    if summary_quote and summary_quote not in plain_text(question.summary_text):
        summary_quote = ""
    verdict = draft.verdict
    if (verdict == WRONG and not evidence) or (verdict == RIGHT and not evidence and not summary_quote):
        verdict = NO_EVIDENCE
    return Judgement(draft.kind, verdict, tuple(evidence), summary_quote, safe_sentence(without_labels(draft.explanation, len(question.evidence))))
