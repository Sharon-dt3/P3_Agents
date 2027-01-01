"""
PowerAutomateTeamsPublisher (CHN-22): the real implementation behind
the identical TeamsPublisher interface, posting via an HTTP-triggered
Power Automate flow acting as the flow bot.

NOT YET EXERCISED AGAINST A LIVE FLOW -- no Power Automate flow has
been provisioned yet (see DECISION_LOG.md, same status GraphTeamsReader
already carries for CHN-01/CHN-03's read side). Written against the
documented shape of an HTTP-triggered flow (one POST URL, one JSON
body, distinguished by an action_type field) so it's ready to wire in
by setting POWER_AUTOMATE_FLOW_URL and switching TEAMS_PUBLISHER_MODE;
the scored path (harness, CI, demo) never depends on this class --
LogPublisher is what every test, eval and demo actually uses.

Graph application permission to SEND channel messages is restricted
(this row's own rationale), so the flow itself -- not this Python
process -- holds whatever credential actually posts as the flow bot;
this class only knows the flow's one trigger URL, never a Graph token,
which is what keeps read and write permissions cleanly separated at
the code level too, not just at the Azure AD app-registration level.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx
from spine.approval.kill_switch import kill_switch_pressed
from spine.approval.write_guard import KillSwitchPressedError

from p1.adapters.teams_publisher import TeamsPublisher

CHANNEL_POST = "channel_post"
DIRECT_MESSAGE = "direct_message"
CHANNEL_REPLY = "channel_reply"

# A flow's address carries its signature, which is all anyone needs to post through it. Errors get logged and shown,
# so no address, and no signature on its own, is ever put in one.
_SECRET = re.compile(r"""https?://[^\s'"<>]+|(?<=sig=)[^&\s'"<>]+""", re.IGNORECASE)


_SIGNATURE = re.compile(r"""(?<=sig=)[^&\s'"<>]+""", re.IGNORECASE)


def _hidden(text: str) -> str:
    return _SECRET.sub("<hidden>", text)


def _hide_signature(record: logging.LogRecord) -> bool:
    """httpx logs each request's whole address at INFO, which some of these programs switch on."""
    message = record.getMessage()
    if _SIGNATURE.search(message):
        record.msg, record.args = _SIGNATURE.sub("<hidden>", message), ()
    return True


logging.getLogger("httpx").addFilter(_hide_signature)


class PowerAutomatePublishError(Exception):
    """Raised whenever the flow could not be reached, or responded with
    a non-2xx status -- a transport-level concern specific to calling a
    real HTTP-triggered flow, not part of the TeamsPublisher interface
    contract. Never raised for a refused send (SPN-09's guarded_send()
    is what decides whether this class is ever called at all)."""


class PowerAutomateTeamsPublisher(TeamsPublisher):
    def __init__(
        self, flow_url: str, *, timeout: float = 10.0, client: httpx.Client | None = None,
        team_id_for: Callable[[str], str | None] | None = None,
    ) -> None:
        """team_id_for: the Team of a channel that is not in the flow's own; it is sent as `team_id` with the post."""
        self._team_id_for = team_id_for
        self._flow_url = flow_url
        self._client = client or httpx.Client(timeout=timeout)

    def post_channel_message(self, channel_id: str, content: str) -> dict:
        team_id = self._team_id_for(channel_id) if self._team_id_for else None
        return self._post(action_type=CHANNEL_POST, target=channel_id, content=content, team_id=team_id)

    def reply_to_channel_message(self, channel_id: str, message_id: str, content: str) -> dict:
        team_id = self._team_id_for(channel_id) if self._team_id_for else None
        return self._post(
            action_type=CHANNEL_REPLY, target=channel_id, content=content, team_id=team_id, message_id=message_id,
        )

    def post_direct_message(self, member_id: str, content: str) -> dict:
        return self._post(action_type=DIRECT_MESSAGE, target=member_id, content=content)

    def _post(
        self, *, action_type: str, target: str, content: str, team_id: str | None = None, message_id: str | None = None,
    ) -> dict:
        # DEB's kill switch (PL-04, ADR-020): the last place anything can stop. Every real send of this program ends
        # here, so a send that got past every other check (or never went through one) is still not made.
        if kill_switch_pressed():
            raise KillSwitchPressedError("the kill switch is pressed; nothing is posted until it is released")
        try:
            resp = self._client.post(
                self._flow_url,
                json={"action_type": action_type, "target": target, "content": content}
                | ({"team_id": team_id} if team_id else {})
                | ({"message_id": message_id} if message_id else {}),
            )
        except httpx.RequestError as exc:
            raise PowerAutomatePublishError(
                f"could not reach the Power Automate flow on {self._host()}: {type(exc).__name__}: {_hidden(str(exc))}"
            ) from None  # a traceback would print the original error, which is not cleaned

        if resp.status_code >= 400:
            raise PowerAutomatePublishError(
                f"Power Automate flow on {self._host()} returned HTTP {resp.status_code}: {_hidden(resp.text)}"
            )

        try:
            return resp.json()
        except ValueError:
            return {"ok": True, "status_code": resp.status_code}

    def _host(self) -> str:
        return urlsplit(self._flow_url).hostname or "an unreadable address"
