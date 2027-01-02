"""What a checked judgement means for the summary, and the words of the answer. No model and no database here.

The model only points at messages. Whether the summary changes is settled by facts: which channel and day each
message is from, who wrote it, whether it was posted before or after the summary, and whether it is listed already.
The summary never changes on someone's say-so alone, because a bare complaint is not evidence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from p1.challenge.judge import NOT_LISTED, QUESTION, RIGHT, WRONG, Evidence, Judgement
from p1.reporting.facts import inert_markdown
from p1.storage.challenges_repo import CORRECTED, EXPLAINED, UNCHANGED

SECTION_NAMES = {
    "update": "What moved",
    "blocker": "Blockers raised",
    "decision": "Decisions taken",
    "question": "Questions and requests",
}
WEEKLY_SECTION_NAMES = {
    "update": "Participation",
    "blocker": "Recurring blockers",
    "decision": "Decisions this week",
    "question": "Questions and requests that went unanswered all week",
}
_COUNTED_NOT_LISTED = ("update", "blocker")  # a roll-up counts these; it lists a blocker only when it recurs
_QUOTE_LIMIT = 300


@dataclass(frozen=True)
class Facts:
    """What is known about the challenge, apart from what the model said."""

    author_id: str  # who challenged
    channel_id: str
    summary_day: date
    summary_at: datetime
    now: datetime
    timezone: str
    roster: frozenset[str]
    summary_text: str
    listed_labels: dict[str, set[str]]  # message id -> the labels it is counted under now
    name_of: object  # member id -> display name
    channel_name: object  # channel id -> display name
    first_day: date | None = None  # a weekly roll-up's first day; summary_day is then its last
    report: str = "summary"  # what the person is answered about: "summary" or "weekly roll-up"

    @property
    def sections(self) -> dict[str, str]:
        return SECTION_NAMES if self.first_day is None else WEEKLY_SECTION_NAMES


@dataclass(frozen=True)
class Decision:
    outcome: str
    reason: str
    answer: str
    corrections: dict[str, str | None] = field(default_factory=dict)  # message id -> label, None = not listed
    added: tuple[Evidence, ...] = ()  # the messages the corrected summary must show


def _local(moment: datetime, facts: Facts) -> datetime:
    return moment.astimezone(ZoneInfo(facts.timezone))


def _time(moment: datetime, facts: Facts) -> str:
    local = _local(moment, facts)
    return local.strftime("%H:%M") if local.date() == facts.summary_day else local.strftime("%d %b %H:%M")


def _quote(text: str) -> str:
    text = re.sub(r"\s*\(\[source\]\([^)]*\)\)", "", text)
    text = inert_markdown(text)
    if len(text) > _QUOTE_LIMIT:
        text = text[:_QUOTE_LIMIT].rsplit(" ", 1)[0] + " ..."
    return f"“{text}”"


def _whose(item: Evidence, facts: Facts) -> str:
    return "Your" if item.message.author_id == facts.author_id else f"{facts.name_of(item.message.author_id)}'s"


def _is_listed(item: Evidence, facts: Facts) -> bool:
    return bool(item.message.permalink) and item.message.permalink in facts.summary_text


def _standing(item: Evidence, facts: Facts) -> str:
    """"fix", or why this message changes nothing."""
    if item.message.channel_id != facts.channel_id:
        return "elsewhere"
    if not (facts.first_day or facts.summary_day) <= _local(item.message.at, facts).date() <= facts.summary_day:
        return "other_day"
    if item.message.author_id not in facts.roster:
        return "not_member"
    if item.belongs_in == NOT_LISTED:
        return "fix" if _is_listed(item, facts) else "already"
    counted = facts.first_day is not None and item.belongs_in in _COUNTED_NOT_LISTED
    if (counted or _is_listed(item, facts)) and item.belongs_in in facts.listed_labels.get(item.message.id, set()):
        return "already"
    return "fix"


def _fix_line(item: Evidence, facts: Facts) -> str:
    said, when = _quote(item.quote), _time(item.message.at, facts)
    if item.belongs_in == NOT_LISTED:
        return f"I listed this and should not have: {said}"
    if item.message.at > facts.summary_at:
        who = "You" if item.message.author_id == facts.author_id else facts.name_of(item.message.author_id)
        return f"{who} posted at {when}, after the summary went out at {_time(facts.summary_at, facts)}. I have added it: {said}"
    if _is_listed(item, facts):
        return f"{_whose(item, facts)} message at {when} was under the wrong heading. It belongs under {facts.sections[item.belongs_in]}: {said}"
    return f"{_whose(item, facts)} message at {when} was there and I left it out. That was my mistake: {said}"


def _unchanged_line(item: Evidence, reason: str, facts: Facts) -> str:
    when = _time(item.message.at, facts)
    if reason == "elsewhere":
        return (
            f"I found your message at {when} in {facts.channel_name(item.message.channel_id)}, not in this channel. This "
            f"{facts.report} covers only this channel, so I have not changed it. Post it here if it belongs here."
        )
    if reason == "other_day":
        day = _local(item.message.at, facts).strftime("%d %b")
        if facts.first_day is not None:
            return (
                f"That message is from {day}, outside the week of {facts.first_day:%d %b} to {facts.summary_day:%d %b}, "
                f"so I have not changed the {facts.report}: {_quote(item.quote)}"
            )
        return (
            f"That message is from {day}, so it belongs to that day's summary and not to the one for "
            f"{facts.summary_day.strftime('%d %b')}. I have not changed it: {_quote(item.quote)}"
        )
    if reason == "not_member":
        return (
            f"{_whose(item, facts)} message is here, but the {facts.report} counts only this channel's listed members, so I have "
            f"not changed it: {_quote(item.quote)}"
        )
    where = facts.sections.get(item.belongs_in)
    held = f"I checked, and the {facts.report} already has it under {where}" if where else f"I checked, and the {facts.report} does not list it"
    return f"{held}, so I have not changed anything: {_quote(item.quote)}"


def _evidence_line(item: Evidence, facts: Facts) -> str:
    return f"{facts.name_of(item.message.author_id)} at {_time(item.message.at, facts)}: {_quote(item.quote)}"


def _paragraphs(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


def decide(judgement: Judgement, facts: Facts) -> Decision:
    if judgement.verdict == WRONG:
        return _decide_wrong(judgement, facts)
    if judgement.kind == QUESTION:
        lines = [_evidence_line(item, facts) for item in judgement.evidence]
        answer = _paragraphs(judgement.explanation, *lines) or "I could not find anything in the messages that answers that."
        return Decision(EXPLAINED, "question", answer)
    if judgement.verdict == RIGHT:
        answer = _paragraphs(
            f"I checked, and I have not changed the {facts.report}.",
            judgement.explanation,
            f"The {facts.report} says: {_quote(judgement.summary_quote)}" if judgement.summary_quote else "",
            *[_evidence_line(item, facts) for item in judgement.evidence],
        )
        return Decision(UNCHANGED, "summary_right", answer)
    period = f"{facts.summary_day:%d %b}" if facts.first_day is None else f"{facts.first_day:%d %b} to {facts.summary_day:%d %b}"
    answer = (
        f"I looked at the messages in {facts.channel_name(facts.channel_id)} for {period}, "
        f"up to {_time(facts.now, facts)}, and could not find that, so I have not changed the {facts.report}. Reply here with the "
        "update, or say which message you mean, and I will check again."
    )
    return Decision(UNCHANGED, "no_message", answer)


def _decide_wrong(judgement: Judgement, facts: Facts) -> Decision:
    standings = [(item, _standing(item, facts)) for item in judgement.evidence]
    fixes = [item for item, reason in standings if reason == "fix"]
    if not fixes:
        item, reason = standings[0]
        return Decision(UNCHANGED, reason, _unchanged_line(item, reason, facts))
    return Decision(
        CORRECTED,
        "corrected",
        _paragraphs(f"You are right. I have corrected the {facts.report}.", *[_fix_line(item, facts) for item in fixes]),
        corrections={item.message.id: None if item.belongs_in == NOT_LISTED else item.belongs_in for item in fixes},
        added=tuple(item for item in fixes if item.belongs_in != NOT_LISTED),
    )
