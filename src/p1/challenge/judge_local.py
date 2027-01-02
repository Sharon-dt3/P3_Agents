"""The same judgement, for when only the small model on this computer can answer.

Asked everything at once, that model read plain updates as complaints and pointed at the wrong message. So here fixed
rules decide whether the summary is being spoken about, and the model is only asked what one message reports. The
draft goes through the same checks as Claude's. This route can add something the summary left out; it never removes
or moves a line, and a complaint worded some other way than these rules know is only seen as a reply under the summary.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel

from p1.challenge.find import Message
from p1.challenge.judge import (
    DISPUTE,
    NO_EVIDENCE,
    OTHER,
    QUESTION,
    RIGHT,
    WRONG,
    ChallengeDraft,
    DraftEvidence,
    Question,
)
from p1.llm.structured import generate_structured
from p1.prompts import PromptRegistry

CAPABILITY = "chn25_summary_challenge_line"
_EARLIER = 6  # of the challenger's own unlisted messages, the latest ones

_ABOUT = re.compile(
    r"\b(?:summary|roll[- ]?up) (?:is|was|has|says|shows|does|did|missed|left|lists?)\b"
    r"|\b(?:in|from|on|to) (?:the|this|your|today['’]?s|this week['’]?s) (?:daily |weekly )?(?:summary|roll[- ]?up)\b"
    r"|\bleft (?:me|us|my \w+|it|this|that) (?:out|off)\b|\bleft out\b"
    r"|\b(?:you|it)(?:['’]ve| have)? (?:missed|forgot|skipped)\b|\b(?:missed|forgot) mine\b"
    r"|\b(?:my|our) (?:\w+ )?(?:update|work|blocker) (?:is |was )?(?:missing|not (?:there|listed|included))\b"
    r"|\bi did (?:post|send|share|give)\b"
    r"|\bwhy (?:is|are|was|were|isn['’]?t|wasn['’]?t)\b.{0,60}\b(?:listed|included)\b",
    re.IGNORECASE,
)
_THANKS = re.compile(r"^\W*(?:thanks|thank you|thx|ok|okay|great|good (?:work|job)|noted|got it|cool|nice|sure)\b.{0,40}$", re.IGNORECASE)
_TICKET = re.compile(r"\bmove\b.*\b[A-Z][A-Z0-9]+-\d+|\b[A-Z][A-Z0-9]+-\d+\b.*\bto (?:done|in progress|to do)\b", re.IGNORECASE)
_ASKS = re.compile(r"^\W*(?:why|where|who|what|how|when|is|are|did|does|can|could)\b[^.!]*\?\s*$", re.IGNORECASE)
_MINE = re.compile(r"\b(?:my|mine|me)\b", re.IGNORECASE)
_DENIES = re.compile(r"\b(?:not|never|no)\b|n['’]t\b", re.IGNORECASE)
_CLAUSE_END = re.compile(r"(?<=[.!?;,])\s+")
_FILLER = frozenset({
    "the", "and", "was", "were", "are", "why", "who", "what", "how", "when", "where", "did", "does", "can", "could",
    "you", "this", "that", "listed", "included", "summary",
})


class LineDraft(BaseModel):
    belongs_in: Literal["update", "blocker", "decision", "question", "none"] = "none"


def about_summary(question: Question) -> bool:
    text = question.message_text
    if _ABOUT.search(text):
        return True
    return question.under_summary and not (_THANKS.match(text) or _TICKET.search(text))


def _listed(message: Message, question: Question) -> bool:
    return bool(message.permalink) and message.permalink in question.summary_text


def _words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]{3,}", text.lower()) if word not in _FILLER}


def _reported_part(text: str) -> str:
    """The longest stretch of the message that is neither the complaint, a denial nor a question: its own news."""
    runs: list[list[str]] = [[]]
    for clause in _CLAUSE_END.split(text):
        if _ABOUT.search(clause) or _DENIES.search(clause) or clause.endswith("?"):
            runs.append([])
        else:
            runs[-1].append(clause)
    best = max((" ".join(run) for run in runs), key=len)
    return best if len(best.split()) >= 3 else ""


def _reports(gateway, text: str, registry: PromptRegistry) -> str:
    prompt = registry.get(CAPABILITY).render(message_text=text)
    return generate_structured(gateway, prompt, LineDraft, tool_name="summary_line", max_tokens=100).belongs_in


def _read(gateway, numbered: list[tuple[int, str]], registry: PromptRegistry) -> list[DraftEvidence]:
    found = []
    for number, text in numbered:
        belongs_in = _reports(gateway, text, registry)
        if belongs_in != "none":
            found.append(DraftEvidence(message=f"M{number}", quote=text, belongs_in=belongs_in))
    return found


def _about_listed(question: Question) -> list[DraftEvidence]:
    """The listed messages a question is about: those sharing a word with it."""
    asked = _words(question.message_text)
    return [
        DraftEvidence(message=f"M{number}", quote=message.text, belongs_in="update")
        for number, (message, _) in enumerate(question.evidence, start=1)
        if _listed(message, question) and asked & _words(message.text)
    ][:2]


def local_draft(gateway, question: Question, registry: PromptRegistry) -> ChallengeDraft:
    said = question.message_text
    if not about_summary(question):
        return ChallengeDraft(kind=OTHER)
    if _ASKS.match(said) and not _MINE.search(said):
        shown = _about_listed(question)
        return ChallengeDraft(complaint=said, kind=QUESTION, verdict=RIGHT if shown else NO_EVIDENCE, evidence=shown)
    numbered = list(enumerate((message for message, _ in question.evidence), start=1))
    own = next(((number, message) for number, message in numbered if message.id == question.message_id), None)
    found: list[DraftEvidence] = []
    if own:
        earlier = [
            (number, message.text)
            for number, message in numbered
            if message.author_id == own[1].author_id and message.channel_id == own[1].channel_id
            and message.id != own[1].id and not _listed(message, question)
        ]
        found = _read(gateway, earlier[-_EARLIER:], registry)
        news = "" if found else _reported_part(said)
        if news:
            found = _read(gateway, [(own[0], news)], registry)
    return ChallengeDraft(complaint=said, kind=DISPUTE, verdict=WRONG if found else NO_EVIDENCE, evidence=found)
