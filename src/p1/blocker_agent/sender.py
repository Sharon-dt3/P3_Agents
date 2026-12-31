"""The blocker agent acting on its own judgement: a nudge or an escalation, sent with no one approving it.

This is the one place the agent can reach a person. It does so only when P1_BLOCKER_AGENT_SENDS=1 (and the agent itself is
on), and only for a judgement that already passed the checks in code (evidence that checks out, a person from the channel,
sure enough, old enough). On top of those it keeps its own limits, none of which the model can change:

- the channel's own nudge switch is on, and it is a working day and daytime in the channel's own time zone;
- one nudge and one escalation for each blocker, ever, and no nudge after an escalation;
- at most P1_BLOCKER_AGENT_SENDS_A_DAY messages a day in the channel (5 unless set), one a day to any one person;
- a nudge never goes to the person who raised the blocker; an escalation goes to the channel owner;
- when DEB started the agent, DEB's traffic control (p1.blocker_agent.coordinator) says yes: it limits messages to one person
  and in all across every agent, and honours the kill switch and holds. If it cannot be asked, nothing is sent this time.

The send goes through the same door as every other outbound message: a proposal (approved by "system:blocker_agent", so the
audit trail never claims a person did) and guarded_send, which refuses while DEB's kill switch is pressed and writes the
write log. Nothing is left pending for a human and nothing is shown for approval. What was sent is recorded on the look.
Counts and ids only reach the log; never a word of what was said.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from p1.approval.proposals import APPROVED, PENDING, ProposalStore
from p1.approval.write_guard import KillSwitchPressedError, WriteRefusedError, guarded_send
from p1.blocker_agent import coordinator
from p1.blocker_agent.agent import sends_enabled
from p1.blocker_agent.judgement import Judgement
from p1.blocker_agent.store import JudgementStore
from p1.config.schema import ChannelConfig
from p1.storage.db import get_connection
from p1.storage.members_repo import known_name, member_ids, resolve_display_name

logger = logging.getLogger(__name__)

ENV_DAILY_CAP = "P1_BLOCKER_AGENT_SENDS_A_DAY"
DEFAULT_DAILY_CAP = 5
APPROVER = "system:blocker_agent"
"""Who approved, in the audit trail: the agent's own rule, never a person."""
FROM_HOUR, TO_HOUR = time(9, 0), time(17, 0)
"""Daytime, in the channel's own time zone: nothing is sent at night."""
KINDS = {"nudge": "blocker_nudge", "escalate": "blocker_escalation"}
"""The proposal type for each kind of message."""
SIGNATURE = "(An automatic follow-up from the channel assistant.)"
UNNAMED_PERSON, UNNAMED_RECIPIENT = "a team member", "there"
"""What is written when no name is on file: an id or an address is never printed as if it were one."""
DAYS = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat", 6: "Sun"}


@dataclass(frozen=True)
class Outcome:
    sent: bool
    reason: str
    """Why not, when it was not sent. Always words about the rules, never about the people."""


def daily_cap(env: Mapping[str, str] | None = None) -> int:
    raw = (os.environ if env is None else env).get(ENV_DAILY_CAP, "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_DAILY_CAP
    except ValueError:
        return DEFAULT_DAILY_CAP


def in_daytime(config: ChannelConfig, now: datetime) -> bool:
    """A working day, between 09:00 and 17:00 where the channel is."""
    local = now.astimezone(ZoneInfo(config.timezone))
    return DAYS[local.weekday()] in config.working_days and local.date() not in config.non_working_dates and FROM_HOUR <= local.time() < TO_HOUR


def _day_start(config: ChannelConfig, now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo(config.timezone))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _author(db_path: str | Path, message_id: str) -> str | None:
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT author_id FROM messages WHERE id = ?", (message_id,)).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def _recipient(judgement: Judgement, config: ChannelConfig) -> str | None:
    return config.channel_owner_id if judgement.action == "escalate" else judgement.who


def _with_names(text: str, people: Iterable[str], db_path: str | Path) -> str:
    """The draft with each person it mentions by id written by name. The model is shown ids only, and may write one whole
    or just its first block."""
    for person in people:
        forms = [person, person.split("-")[0]] if re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", person) else [person]
        pattern = rf"(?<![\w-])(?:{'|'.join(re.escape(form) for form in forms)})(?![\w-])"
        if re.search(pattern, text, re.IGNORECASE):
            name = known_name(person, db_path=db_path) or UNNAMED_PERSON
            text = re.sub(pattern, lambda _, name=name: name, text, flags=re.IGNORECASE)
    return text


def _message(judgement: Judgement, to: str, config: ChannelConfig, db_path: str | Path) -> str:
    people = {*member_ids(db_path=db_path), *config.roster, config.channel_owner_id, to}
    body = _with_names(judgement.wording, sorted(people), db_path)
    body = body.replace("{person}", known_name(to, db_path=db_path) or UNNAMED_RECIPIENT)
    cited = ", ".join(e.message_id for e in judgement.evidence)
    return f"{body}\n\nThis is about message(s) {cited} in the channel.\n{SIGNATURE}"


def _why_not(judgement: Judgement, config: ChannelConfig, store: JudgementStore, to: str | None, author: str | None, now: datetime, env) -> str | None:
    if not config.nudge_enabled:
        return "nudges are switched off for this channel"
    if not in_daytime(config, now):
        return "outside working hours in the channel"
    if not to or not judgement.wording or not judgement.evidence:
        return "no one to send to, or nothing to say"
    if judgement.action == "nudge" and to == author:
        return "a nudge never goes to the person who raised the blocker"
    if store.sent_for(judgement.channel_id, judgement.message_id, judgement.action):
        return "already sent about this blocker"
    if judgement.action == "nudge" and store.sent_for(judgement.channel_id, judgement.message_id, "escalate"):
        return "already escalated"
    start = _day_start(config, now)
    if store.sent_on(judgement.channel_id, start) >= daily_cap(env):
        return "the day's limit of messages is used"
    if store.person_sent_on(to, start) >= 1:
        return "this person was already messaged today"
    return None


def send_if_allowed(
    judgement: Judgement, *, publisher, config: ChannelConfig, db_path: str | Path, now: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> Outcome:
    """Send the judgement's message, when it is one the agent may send on its own. Never raises."""
    now = now or datetime.now(timezone.utc)
    if judgement.action not in KINDS or not sends_enabled(env):
        return Outcome(False, "not a message, or sending is off")
    store = JudgementStore(db_path)
    to = _recipient(judgement, config)
    try:
        problem = _why_not(judgement, config, store, to, _author(db_path, judgement.message_id), now, env)
        if problem or to is None:
            return Outcome(False, problem or "no one to send to")
        return _send(judgement, to, publisher, config, store, db_path, now, env)
    except Exception as exc:  # noqa: BLE001 - a failed send must not cost the runner its tick; the next look tries again
        logger.warning("blocker agent could not send in %s: %s: %s", judgement.channel_id, type(exc).__name__, exc)
        return Outcome(False, f"could not send: {type(exc).__name__}")


def _send(
    judgement: Judgement, to: str, publisher, config: ChannelConfig, store: JudgementStore, db_path, now: datetime, env=None,
) -> Outcome:
    permission = coordinator.ask(judgement.action, resolve_display_name(to, db_path=db_path), env)
    if permission is not None and not permission.allowed:
        return Outcome(False, f"the fleet coordinator: {permission.reason}"[:160])
    proposals = ProposalStore(db_path)
    content = _message(judgement, to, config, db_path)
    payload = {
        "channel_id": judgement.channel_id, "member_id": to, "blocker_message_id": judgement.message_id, "kind": judgement.action,
        "urgency": judgement.urgency, "evidence_message_ids": [e.message_id for e in judgement.evidence], "content": content,
    }
    proposal = proposals.create(
        type=KINDS[judgement.action], payload=payload, original_model_output=payload,
        source_refs=[e.message_id for e in judgement.evidence],
        idempotency_key=f"blocker-agent:{judgement.action}:{judgement.channel_id}:{judgement.message_id}",
    )
    if proposal.status == PENDING:
        proposal = proposals.approve(proposal.id, approver_id=APPROVER)
    if proposal.status != APPROVED:
        return Outcome(False, f"already {proposal.status}")

    def send_fn():
        return publisher.post_direct_message(to, content)

    try:
        guarded_send(proposal.id, action_type=KINDS[judgement.action], target=to, send_fn=send_fn, store=proposals, db_path=db_path)
    except KillSwitchPressedError:
        return Outcome(False, "the kill switch is pressed")
    except WriteRefusedError as exc:
        return Outcome(False, f"refused: {exc}"[:120])
    store.mark_sent(judgement.channel_id, judgement.message_id, sent_at=now, sent_to=to, proposal_id=proposal.id)
    return Outcome(True, "sent")

