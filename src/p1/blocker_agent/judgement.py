"""What the model says about a blocker, and what is kept of it after the checks in code.

The model's answer is a draft. Nothing in it is kept on its word: a cited message must be one the model was
shown, a quote must be found in that message's text, and a person must be one of the people listed. An action
that rests on evidence that does not check out becomes "wait" and says why in `note`. A nudge or escalation
with no evidence is never kept (the evidence rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from p1.blocker_agent.situation import Situation
from p1.reporting.blocker_followup import plain_text

MIN_QUOTE_CHARS = 12
MIN_CONFIDENCE = 0.5
"""Below this the model is not sure enough for anything more than waiting."""
NUDGE_AFTER_HOURS = 2.0
ESCALATE_AFTER_HOURS = 8.0
"""Floors that hold whatever the model says: nobody is nudged or escalated about a blocker raised minutes ago."""
WORDING_LIMIT = 600
"""The longest draft kept; a longer one is cut back to its last whole sentence, never in the middle of one."""

STATUSES = ("open", "answered", "not_a_blocker", "unclear")
ACTIONS = ("none", "wait", "nudge", "escalate")


class DraftEvidence(BaseModel):
    message_id: str
    quote: str


class BlockerJudgementDraft(BaseModel):
    status: Literal["open", "answered", "not_a_blocker"]
    answered_by: str | None = None
    action: Literal["none", "wait", "nudge", "escalate"]
    who: str | None = None
    urgency: Literal["low", "normal", "high"] = "normal"
    wording: str = ""
    evidence: list[DraftEvidence] = []
    confidence: float = Field(ge=0.0, le=1.0)
    why: str = ""


@dataclass(frozen=True)
class Evidence:
    message_id: str
    quote: str


@dataclass(frozen=True)
class Judgement:
    channel_id: str
    message_id: str
    status: str
    answered_by: str | None
    action: str
    who: str | None
    urgency: str
    wording: str
    evidence: tuple[Evidence, ...]
    confidence: float
    why: str
    note: str


def _trimmed(wording: str) -> str:
    text = wording.strip()
    if len(text) <= WORDING_LIMIT:
        return text
    cut = text[:WORDING_LIMIT]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("."), cut.rfind("?"), cut.rfind("!"))
    return cut[: end + 1] if end > 0 else cut


def _checked_evidence(draft: BlockerJudgementDraft, situation: Situation) -> tuple[Evidence, ...]:
    said, kept = situation.said(), []
    for item in draft.evidence:
        message = said.get(item.message_id)
        quote = plain_text(item.quote)
        if message is not None and len(quote) >= MIN_QUOTE_CHARS and quote in message.text:
            kept.append(Evidence(item.message_id, quote))
    return tuple(kept)


def _held_back(draft: BlockerJudgementDraft, situation: Situation, evidence: tuple[Evidence, ...], age_hours: float) -> str | None:
    """Why a nudge or escalation cannot stand, or None when it can."""
    if not evidence:
        return "no evidence that checks out"
    if draft.who not in situation.people:
        return "the person is not one of the people in the channel"
    if draft.confidence < MIN_CONFIDENCE:
        return "not sure enough"
    if draft.action == "nudge" and age_hours < NUDGE_AFTER_HOURS:
        return "raised too recently to nudge"
    if draft.action == "escalate" and age_hours < ESCALATE_AFTER_HOURS:
        return "raised too recently to escalate"
    return None


def check(draft: BlockerJudgementDraft, situation: Situation, now: datetime) -> Judgement:
    """The draft, kept only as far as it checks out."""
    evidence = _checked_evidence(draft, situation)
    age_hours = (now - situation.blocker.posted_at).total_seconds() / 3600
    status, answered_by, action, who, note = draft.status, None, draft.action, draft.who, ""

    if status == "answered":
        backed = any(e.message_id == draft.answered_by and e.message_id != situation.blocker.message_id for e in evidence)
        if backed:
            answered_by = draft.answered_by
        else:
            status, note = "unclear", "said answered, but no later message with a quote that checks out"
    if status == "open" and action in ("none",):
        action = "wait"
    if status != "open":
        action, who = "none", None
    elif action in ("nudge", "escalate"):
        problem = _held_back(draft, situation, evidence, age_hours)
        if problem:
            action, who, note = "wait", None, f"{draft.action} held back: {problem}"
    if action not in ("nudge", "escalate"):
        who = None
    wording = _trimmed(draft.wording) if action in ("nudge", "escalate") else ""
    return Judgement(
        situation.channel_id, situation.blocker.message_id, status, answered_by, action, who, draft.urgency, wording,
        evidence, draft.confidence, draft.why.strip()[:300], note,
    )
