"""Keep the live ``.env`` out of the unit tests.

Importing ``p1.api.copilot_studio_api`` calls ``load_dotenv``, so a full test
run inherits whatever the operator has switched on for the live runners. The
opt-in settings below change what the code does (a shared nudge cap refuses a
second nudge; outcome emission writes files into the repository), so every test
starts with them cleared. A test that needs one sets it itself.
"""

from __future__ import annotations

import pytest

_OPT_IN_SETTINGS = (
    "P1_SHARED_NUDGE_CAP_PER_DAY",
    "P1_PEER_NUDGE_LEDGERS",
    "P1_WRITE_OUTCOME_RECORDS",
    "P1_OUTCOMES_DIR",
    "P1_AUTO_APPROVE_FIRST_ESCALATION",  # a first escalation is approved by the job: tests that expect it pending would find it applied
    "P1_ANSWER_CHALLENGES",  # replies to challenges in Teams: off in tests unless a test turns it on
    "P1_AUTO_APPROVE_FIRST_NUDGE",  # a first nudge is sent by the job: tests that expect it pending would find it applied
    "P1_BLOCKER_AGENT",  # the observe-only blocker agent spends model calls: off in tests unless a test turns it on
    "P1_BLOCKER_AGENT_CALLS_A_DAY",
    "P1_BLOCKER_AGENT_SENDS",  # the agent sends its own nudges and escalations: a test must never send because the live .env says so
    "P1_BLOCKER_AGENT_SENDS_A_DAY",
    "DEB_COORDINATOR_COMMAND",  # DEB's traffic control: a test run from a shell DEB started must not ask the live one
    "DEB_AGENT_NAME",
    "DEB_KILL_SWITCH_FILE",  # DEB's kill switch (PL-04): a test run from a shell DEB started must not find the live flag
)


@pytest.fixture(autouse=True)
def _no_opt_in_settings_from_the_live_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _OPT_IN_SETTINGS:
        monkeypatch.delenv(name, raising=False)
