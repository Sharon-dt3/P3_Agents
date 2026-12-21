"""A model's judgement of whether one person needs a reminder for one day, kept only as far as the checks in code allow.

None of the answer is kept on its word. A fact it cites must be one it was shown and a quote must be found in that fact (12 characters or more). A reminder
also needs enough confidence, real activity on the day, a shortfall that code computed, and no reminder judged due for this person in the last two days.
Otherwise the action becomes "wait" with the reason written down.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from worklog.reminder_agent.situation import MIN_ACTIVITY, Situation

MIN_QUOTE_CHARS = 12
MIN_CONFIDENCE = 0.5
WORDING_LIMIT = 600
ACTIONS = ("none", "wait", "remind")


class DraftEvidence(BaseModel):
    fact_id: str
    quote: str


class ReminderDraft(BaseModel):
    action: Literal["none", "wait", "remind"]
    urgency: Literal["low", "normal", "high"] = "normal"
    wording: str = ""
    evidence: list[DraftEvidence] = []
    confidence: float = Field(ge=0.0, le=1.0)
    why: str = ""


@dataclass(frozen=True)
class Evidence:
    fact_id: str
    quote: str


@dataclass(frozen=True)
class Judgement:
    project_id: str
    person_key: str
    day: str
    recorded_minutes: int
    expected_minutes: int
    action: str
    urgency: str
    wording: str
    evidence: tuple[Evidence, ...]
    confidence: float
    why: str
    note: str


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _trimmed(wording: str) -> str:
    text = wording.strip()
    if len(text) <= WORDING_LIMIT:
        return text
    cut = text[:WORDING_LIMIT]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("."), cut.rfind("?"), cut.rfind("!"))
    return cut[: end + 1] if end > 0 else cut


def _checked_evidence(draft: ReminderDraft, situation: Situation) -> tuple[Evidence, ...]:
    shown, kept = situation.said(), []
    for item in draft.evidence:
        fact = shown.get(item.fact_id)
        quote = _plain(item.quote)
        if fact is not None and len(quote) >= MIN_QUOTE_CHARS and quote in fact.text:
            kept.append(Evidence(item.fact_id, quote))
    return tuple(kept)


def _held_back(draft: ReminderDraft, situation: Situation, evidence: tuple[Evidence, ...]) -> str | None:
    if not evidence:
        return "no evidence that checks out"
    if draft.confidence < MIN_CONFIDENCE:
        return "not sure enough"
    if situation.activity < MIN_ACTIVITY or situation.short_minutes <= 0:
        return "nothing shows the day was worked and short"
    if situation.reminded_recently:
        return "a reminder was judged due in the last two days"
    return None


def check(draft: ReminderDraft, situation: Situation) -> Judgement:
    """The draft, kept only as far as it checks out."""
    evidence = _checked_evidence(draft, situation)
    action, note = draft.action, ""
    if action == "remind":
        problem = _held_back(draft, situation, evidence)
        if problem:
            action, note = "wait", f"remind held back: {problem}"
    wording = _trimmed(draft.wording) if action == "remind" else ""
    return Judgement(
        situation.project_id, situation.key, situation.day.isoformat(), situation.recorded_minutes, situation.expected_minutes,
        action, draft.urgency, wording, evidence, draft.confidence, draft.why.strip()[:300], note,
    )
