"""The command behind scripts/worklog_test_message.py: post one clearly labelled line to a Teams channel, to show
that the channel can receive this agent's reports before the agent goes live there.

  --channel=ID   the Teams channel to post to
  --team=ID      the Team it is in, when that is not the flow's own

It prints one JSON line, {"ok": true|false, "said": "..."}, and ends with 0 when the post was accepted. It posts through the same
publisher the agent's reports use, so the kill switch holds it and nothing about the flow's address is ever printed. It never reads
or changes the agent's database or settings.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from worklog.publishers import TEAMS, build_publisher

LABEL = "[DEB test message - {stamp}] A check that this channel can receive posts from the {agent} agent. No action needed."
ACCEPTED = "The test message was sent. Look in the channel to see that it arrived."
NO_CHANNEL = "A channel id is needed, on one line."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Post one labelled test line to a Teams channel.")
    parser.add_argument("--channel", required=True)
    parser.add_argument("--team", default="", help="the channel's Team, when it is not the flow's own")
    parser.add_argument("--shadow-file", default="data/logs/worklog_shadow.log")
    parser.add_argument("--from", dest="agent", default="Worklog Summary", help="the agent the line says it is from")
    return parser


def _said(ok: bool, said: str) -> int:
    print(json.dumps({"ok": ok, "said": said}))
    return 0 if ok else 1


def main(
    argv: list[str] | None = None,
    *,
    publisher_factory: Callable[..., Any] = build_publisher,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> int:
    args = build_parser().parse_args(argv)
    channel = args.channel.strip()
    if not channel or any(character.isspace() for character in channel):
        return _said(False, NO_CHANNEL)
    try:
        team = {"team_id": args.team.strip()} if args.team.strip() else {}
        publisher = publisher_factory(TEAMS, shadow_path=args.shadow_file, **team)
        publisher.post_channel_message(channel, LABEL.format(agent=args.agent, stamp=now_fn().strftime("%Y-%m-%d %H:%M UTC")))
    except Exception as error:  # noqa: BLE001 -- whatever went wrong is said in words; the publishers already hide addresses
        return _said(False, f"The test message was not sent. {error}"[:400])
    return _said(True, ACCEPTED)
