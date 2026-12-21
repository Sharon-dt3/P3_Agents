"""Asking DEB's traffic control before a message goes to a person (step 9 of the plan to make the fleet agentic).

DEB tells each agent it starts one command in DEB_COORDINATOR_COMMAND. The agent runs

    <command> ask --agent <its name> --action <kind of message> --person <the person's name>

and reads one line of JSON, {"allowed": true|false, "reason": "...", "decision": N}. DEB answers from limits that hold across
every agent (one person is not messaged again and again by different agents; the fleet has a day limit), and from its kill
switch and holds. An allowed message is counted by DEB at once.

Fail closed: if the command is named but cannot be run, takes too long, or says something that is not that JSON, the answer is
"not allowed" and the agent asks again at its next look. With no command named (an agent DEB did not start) there is nobody
to ask and the agent keeps to its own limits only. The person's name goes to DEB's command on this Mac and is not logged here.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

ENV_COMMAND = "DEB_COORDINATOR_COMMAND"
ENV_AGENT = "DEB_AGENT_NAME"
TIMEOUT_SECONDS = 60
ACTIONS = {"nudge": "p1.blocker-agent-nudge", "escalate": "p1.blocker-agent-escalation"}
"""The kind of message, as DEB knows it: the same names its decision record and holds use."""


@dataclass(frozen=True)
class Permission:
    allowed: bool
    reason: str


def ask(kind: str, person: str, env: Mapping[str, str] | None = None) -> Permission | None:
    """DEB's answer for one more message of this kind to this person; None when there is no one to ask."""
    source = os.environ if env is None else env
    command = source.get(ENV_COMMAND, "").strip()
    if not command:
        return None
    args = [command, "ask", "--agent", source.get(ENV_AGENT) or "p1", "--action", ACTIONS[kind], "--person", person]
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)  # noqa: S603
        answer = json.loads(done.stdout.strip().splitlines()[-1])
        if done.returncode != 0 or not isinstance(answer.get("allowed"), bool):
            raise ValueError("not an answer")
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as exc:
        logger.warning("the fleet coordinator could not be asked: %s", type(exc).__name__)
        return Permission(False, "the fleet coordinator could not be asked")
    return Permission(answer["allowed"], str(answer.get("reason", "")))
