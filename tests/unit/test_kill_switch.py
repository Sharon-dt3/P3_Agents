"""
DEB's kill switch (PL-04, ADR-020) in the send path of P1 and the shared guard: while the flag file is there nothing
is sent, nothing is marked sent, no proposal is failed or applied, and no model is asked for a draft. Once it is
released the same proposal goes, once.

Stand-in files and a throwaway database in a temporary folder; the real flag is never read.
"""
from __future__ import annotations

import json
from datetime import date, time
from pathlib import Path

import pytest
from spine.approval.kill_switch import KILL_SWITCH_VARIABLE

from p1.adapters.teams_reader import TeamsMessage
from p1.approval.proposals import APPLIED, APPROVED, PENDING, ProposalStore
from p1.approval.write_guard import KillSwitchPressedError, WriteRefusedError, guarded_send
from p1.config.schema import ChannelConfig
from p1.escalations.escalation_job import HELD_BY_KILL_SWITCH as ESCALATION_HELD
from p1.escalations.escalation_job import SENT as ESCALATION_SENT
from p1.escalations.escalation_job import run_escalation_job
from p1.nudges.nudge_job import HELD_BY_KILL_SWITCH as NUDGE_HELD
from p1.nudges.nudge_job import SENT as NUDGE_SENT
from p1.nudges.nudge_job import run_nudge_job
from p1.publishing.daily_job import HELD_BY_KILL_SWITCH as DAILY_HELD
from p1.publishing.daily_job import run_daily_digest_job
from p1.publishing.weekly_job import HELD_BY_KILL_SWITCH as WEEKLY_HELD
from p1.publishing.weekly_job import run_weekly_rollup_job
from p1.storage.classifications_repo import ClassificationStore
from p1.storage.db import get_connection, init_db
from p1.storage.escalations_repo import EscalationStore
from p1.storage.messages_repo import MessageStore
from p1.storage.nudges_repo import NudgeStore

MON, TUE, WED, FRI_PREV = date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3), date(2026, 5, 29)


@pytest.fixture(autouse=True)
def _not_inherited(monkeypatch):
    monkeypatch.delenv(KILL_SWITCH_VARIABLE, raising=False)


@pytest.fixture
def flag(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "kill_switch.json"
    monkeypatch.setenv(KILL_SWITCH_VARIABLE, str(path))
    return path


def press(flag: Path) -> None:
    flag.write_text(json.dumps({"by": "someone"}), encoding="utf-8")


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    init_db(path)
    conn = get_connection(path)
    try:
        conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES ('ks-channel', 'C', 1)")
        for member_id in ("alice", "bob", "dave", "priya"):
            conn.execute("INSERT INTO members (id, display_name) VALUES (?, ?)", (member_id, member_id))
        conn.commit()
    finally:
        conn.close()
    return path


def _config(**overrides) -> ChannelConfig:
    defaults = {
        "channel_id": "ks-channel", "display_name": "Kill switch channel", "roster": ["alice", "bob", "dave"],
        "update_window_start": time(9, 0), "update_window_end": time(11, 0), "timezone": "UTC",
        "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "non_working_dates": [],
        "daily_digest_time": time(9, 0), "weekly_digest_day": "Fri", "weekly_digest_time": time(16, 0),
        "channel_owner_id": "priya", "exceptions": [], "nudge_enabled": True, "nudge_cap_per_day": 1,
        "escalation_threshold_days": 3,
    }
    defaults.update(overrides)
    return ChannelConfig(**defaults)


def _seed_update(db_path, member_id, day, prefix="m"):
    message_id = f"{prefix}-{member_id}-{day.isoformat()}"
    MessageStore(db_path).upsert_messages([TeamsMessage(
        id=message_id, channel_id="ks-channel", author_id=member_id,
        posted_at=f"{day.isoformat()}T09:30:00+00:00", body="text")])
    ClassificationStore(db_path).record(message_id=message_id, label="update", method="model", confidence=0.9)


def _seed_previously_nudged(db_path, member_id):
    NudgeStore(db_path).record(channel_id="ks-channel", member_id=member_id, date=FRI_PREV.isoformat(),
                               idempotency_key=f"ks-channel:{member_id}:seed", proposal_id="seed")
    NudgeStore(db_path).mark_sent(idempotency_key=f"ks-channel:{member_id}:seed", sent_at="2026-05-25T09:00:00+00:00")


class _Direct:
    def __init__(self):
        self.calls = []

    def post_direct_message(self, member_id, content):
        self.calls.append((member_id, content))
        return {"ok": True}


def _write_log(db_path):
    conn = get_connection(db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM write_log ORDER BY id").fetchall()]
    finally:
        conn.close()


def _approved(store, key="key-1"):
    proposal = store.create(type="test_action", payload={"msg": "hi"}, original_model_output={"msg": "hi"},
                            source_refs=[], idempotency_key=key)
    return store.approve(proposal.id, approver_id="priya")


# -- the shared guard ----------------------------------------------------------------------------------------------

def test_an_approved_send_is_refused_while_pressed_and_send_fn_never_runs(flag, db_path):
    store = ProposalStore(db_path)
    proposal = _approved(store)
    press(flag)
    sent = []

    with pytest.raises(KillSwitchPressedError):
        guarded_send(proposal.id, action_type="t", target="x", send_fn=lambda: sent.append(1),
                     store=store, db_path=db_path)

    assert sent == []
    assert store.get(proposal.id).status == APPROVED  # still approved and unsent: not failed, not applied


def test_the_refusal_is_a_write_refusal_so_every_caller_already_treats_it_as_nothing_sent(flag, db_path):
    store = ProposalStore(db_path)
    proposal = _approved(store)
    press(flag)

    with pytest.raises(WriteRefusedError):
        guarded_send(proposal.id, action_type="t", target="x", send_fn=lambda: None, store=store, db_path=db_path)


def test_the_refusal_is_in_the_write_log_with_its_reason(flag, db_path):
    store = ProposalStore(db_path)
    proposal = _approved(store)
    press(flag)

    with pytest.raises(KillSwitchPressedError):
        guarded_send(proposal.id, action_type="nudge", target="bob", send_fn=lambda: None,
                     store=store, db_path=db_path)

    [row] = _write_log(db_path)
    assert (row["status"], row["action_type"], row["target"], row["proposal_id"]) == (
        "refused", "nudge", "bob", proposal.id)
    assert json.loads(row["payload"])["reason"] == "kill_switch"


def test_a_pending_proposal_is_refused_for_the_switch_too_and_stays_pending(flag, db_path):
    store = ProposalStore(db_path)
    proposal = store.create(type="t", payload={}, original_model_output={}, source_refs=[], idempotency_key="k")
    press(flag)

    with pytest.raises(KillSwitchPressedError):
        guarded_send(proposal.id, action_type="t", target="x", send_fn=lambda: None, store=store, db_path=db_path)

    assert store.get(proposal.id).status == PENDING


def test_once_released_the_same_proposal_sends_once(flag, db_path):
    store = ProposalStore(db_path)
    proposal = _approved(store)
    press(flag)
    with pytest.raises(KillSwitchPressedError):
        guarded_send(proposal.id, action_type="t", target="x", send_fn=lambda: "no", store=store, db_path=db_path)
    flag.unlink()

    result = guarded_send(proposal.id, action_type="t", target="x", send_fn=lambda: "sent",
                          store=store, db_path=db_path)

    assert result == "sent"
    assert [r["status"] for r in _write_log(db_path)] == ["refused", "sent"]


def test_a_store_that_cannot_be_reached_does_not_matter_while_pressed(flag, db_path):
    """The switch is checked first, so it does not depend on anything else being up."""
    class Down:
        def get(self, proposal_id):
            raise TimeoutError("down")

    press(flag)

    with pytest.raises(KillSwitchPressedError):
        guarded_send("any", action_type="t", target="x", send_fn=lambda: None, store=Down(), db_path=db_path)


# -- the digests: nothing is built (no model is asked) and nothing is sent ----------------------------------------

class _NoModel:
    """A gateway that fails the test if it is ever asked for anything."""

    def __getattr__(self, name):
        raise AssertionError("the model was asked while the kill switch was pressed")


def test_the_daily_digest_is_held_and_no_model_is_asked(flag, db_path):
    press(flag)

    result = run_daily_digest_job("ks-channel", _config(), _NoModel(), None, day=MON, db_path=db_path)

    assert result.status == DAILY_HELD
    assert "kill switch" in result.detail.lower()
    assert ProposalStore(db_path).get_by_idempotency_key(f"ks-channel:{MON.isoformat()}:daily_publish") is None


def test_the_weekly_roll_up_is_held_and_no_model_is_asked(flag, db_path):
    press(flag)

    result = run_weekly_rollup_job("ks-channel", _config(), _NoModel(), None, week_end=date(2026, 6, 5), db_path=db_path)

    assert result.status == WEEKLY_HELD


def test_a_non_working_day_is_still_said_to_be_one_while_pressed(flag, db_path):
    from p1.publishing.daily_job import SKIPPED_NON_WORKING_DAY

    press(flag)

    result = run_daily_digest_job("ks-channel", _config(), _NoModel(), None, day=date(2026, 6, 6), db_path=db_path)

    assert result.status == SKIPPED_NON_WORKING_DAY


# -- the nudges and escalations -----------------------------------------------------------------------------------

def test_an_unattended_nudge_is_held_while_pressed_then_sent_once_when_released(flag, db_path):
    config = _config()
    _seed_previously_nudged(db_path, "bob")  # so this nudge needs no one's approval
    _seed_update(db_path, "alice", MON)
    publisher = _Direct()
    press(flag)

    held = run_nudge_job("ks-channel", config, publisher, day=MON, db_path=db_path)

    [bob] = [r for r in held if r.member_id == "bob"]
    assert bob.status == NUDGE_HELD
    assert publisher.calls == []
    assert NudgeStore(db_path).has_ever_been_nudged("ks-channel", "bob") is True  # only the seed: nothing new marked sent
    flag.unlink()

    sent = run_nudge_job("ks-channel", config, publisher, day=MON, db_path=db_path)

    assert [r.status for r in sent if r.member_id == "bob"] == [NUDGE_SENT]
    assert len(publisher.calls) == 1
    proposal = ProposalStore(db_path).get_by_idempotency_key(f"ks-channel:bob:{MON.isoformat()}:1")
    assert proposal.status == APPLIED


def test_a_nudge_that_was_waiting_for_a_person_is_held_not_failed_while_pressed(flag, db_path):
    config = _config()
    _seed_update(db_path, "alice", MON)
    publisher = _Direct()
    press(flag)

    results = run_nudge_job("ks-channel", config, publisher, day=MON, db_path=db_path)

    assert [r.status for r in results if r.member_id == "bob"] == [NUDGE_HELD]
    assert publisher.calls == []


def test_an_approved_escalation_is_held_while_pressed_then_sent_when_released(flag, db_path):
    config = _config()
    _seed_previously_nudged(db_path, "dave")
    _seed_update(db_path, "dave", FRI_PREV, "anchor")
    for day in (MON, TUE, WED):
        _seed_update(db_path, "alice", day)
    publisher = _Direct()
    run_escalation_job("ks-channel", config, publisher, day=WED, db_path=db_path)
    store = ProposalStore(db_path)
    store.approve(store.get_by_idempotency_key(f"ks-channel:dave:{MON.isoformat()}").id, approver_id="priya")
    press(flag)

    held = run_escalation_job("ks-channel", config, publisher, day=WED, db_path=db_path)

    assert [r.status for r in held if r.member_id == "dave"] == [ESCALATION_HELD]
    assert publisher.calls == []
    assert EscalationStore(db_path).has_ever_been_escalated("ks-channel", "dave") is False
    flag.unlink()

    sent = run_escalation_job("ks-channel", config, publisher, day=WED, db_path=db_path)

    assert [r.status for r in sent if r.member_id == "dave"] == [ESCALATION_SENT]
    assert len(publisher.calls) == 1


# -- the real publisher: a send that gets past everything else is still stopped ------------------------------------

def test_the_real_publisher_will_not_post_while_pressed(flag):
    import httpx

    from p1.adapters.teams_publisher_power_automate import PowerAutomateTeamsPublisher

    reached = []

    def handler(request):
        reached.append(request)
        return httpx.Response(200, json={"ok": True})

    publisher = PowerAutomateTeamsPublisher(flow_url="https://flow.example.invalid/x")
    publisher._client = httpx.Client(transport=httpx.MockTransport(handler))
    press(flag)

    with pytest.raises(KillSwitchPressedError):
        publisher.post_channel_message("c1", "hello")
    with pytest.raises(KillSwitchPressedError):
        publisher.post_direct_message("m1", "hello")

    assert reached == []
    flag.unlink()
    publisher.post_channel_message("c1", "hello")
    assert len(reached) == 1


# -- a person approving on the approval page ----------------------------------------------------------------------

def test_approving_on_the_page_while_pressed_approves_nothing_and_sends_nothing(flag, db_path):
    from p1.approval.service import approve_and_send

    store = ProposalStore(db_path)
    proposal = store.create(type="nudge", payload={"member_id": "bob", "content": "hi", "channel_id": "ks-channel"},
                            original_model_output={}, source_refs=[], idempotency_key="ks-channel:bob:x:1")
    press(flag)
    publisher = _Direct()

    result = approve_and_send(proposal.id, approver_id="priya", proposal_store=store, publisher=publisher,
                              db_path=db_path)

    assert result.outcome == "refused"
    assert "kill switch" in result.detail.lower()
    assert publisher.calls == []
    assert store.get(proposal.id).status == PENDING  # so it can be approved properly once released
