#!/usr/bin/env python3
"""How often a challenge to a posted summary is handled correctly, by the real model.

Every case in eval/accuracy/challenges.yaml goes through the real code (p1.challenge) and the model named in .env, on a made-up
channel: nothing reaches Teams and nothing outside a temporary folder is written. Model calls cost money. Exits 1 when any case is wrong.

Usage:
    uv run python scripts/accuracy_challenges.py
    uv run python scripts/accuracy_challenges.py --repeat 3
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRATCH = Path(tempfile.mkdtemp(prefix="p1-accuracy-"))
# Set before the first import: importing the model gateway loads .env, which never replaces what is already set.
os.environ.update({"TEAMS_PUBLISHER_MODE": "mock", "POWER_AUTOMATE_FLOW_URL": "", "SUPABASE_DB_URL": "", "P1_CHANNEL_REPOS": "",
                   "P1_COMMIT_AUTHORS": "", "P1_DB_PATH": str(_SCRATCH / "unused.db"), "P1_OUTCOMES_DIR": str(_SCRATCH / "outcomes"),
                   "DEB_KILL_SWITCH_FILE": str(_SCRATCH / "kill-switch")})
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "packages" / "spine" / "src", _REPO_ROOT / "tests" / "unit"):
    sys.path.insert(0, str(_path))

import yaml
from test_summary_challenge import SUMMARY_ID, make_database, say, tick

from p1.adapters.teams_publisher_mock import LogPublisher
from p1.llm.gateway import LLMGateway, LLMGatewayError
from p1.storage.challenges_repo import CORRECTED, EXPLAINED, UNCHANGED, ChallengeStore

CASES = _REPO_ROOT / "eval" / "accuracy" / "challenges.yaml"
DID = {CORRECTED: "corrected", UNCHANGED: "answered", EXPLAINED: "answered"}


class Model(LLMGateway):
    """Remembers a call that was not answered: the code under test only logs it, which would read as a wrong answer."""

    refused: LLMGatewayError | None = None

    def generate(self, *args, **kwargs):
        try:
            response = super().generate(*args, **kwargs)
        except LLMGatewayError as exc:
            Model.refused = exc
            raise
        if response.degraded:  # the local model stood in, so nothing here would be a result for Claude
            Model.refused = LLMGatewayError("the local model answered in Claude's place")
        return response


def outcome(case: dict, folder: Path) -> tuple[str, str]:
    """Post the case's message after the summary. Returns what the agent did and everything it posted."""
    database = make_database(folder)
    if "missed" in case:
        say(database, "m-missed", "alice", "2025-06-02T14:05:00", case["missed"], label="chatter")
    say(database, "m-say", "alice", "2025-06-02T17:50:00", case["say"], root=SUMMARY_ID if case.get("reply") else None)
    publisher = LogPublisher(folder / "sent.jsonl")
    # A cache of its own, so a repeat asks the model again.
    tick(database, Model(provider="bedrock", cache_dir=folder / "cache", call_log_path=folder / "calls.jsonl"), publisher)
    record = ChallengeStore(database).get("m-say")
    posted = "\n".join(entry["content"] for entry in publisher.read_log())
    return (DID.get(record.outcome, "silent") if record and posted else "silent"), posted


def wrong(case: dict, did: str, posted: str) -> str:
    """What is wrong with an outcome, or nothing."""
    if did != case["expect"]:
        return f"{did}: {posted.splitlines()[0][:90]}" if posted else did
    if "adds" in case and f"https://t/m-{case['adds']}" not in posted:
        return "the corrected summary does not link to the message it should add"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeat", type=int, default=1, help="ask every case this many times; a case passes only if all are right")
    repeat = max(1, parser.parse_args().repeat)
    cases = yaml.safe_load(CASES.read_text(encoding="utf-8"))["cases"]
    failed = 0
    for number, case in enumerate(cases, 1):
        problems = []
        for turn in range(repeat):
            folder = _SCRATCH / f"case-{number}-{turn}"
            folder.mkdir()
            problem = wrong(case, *outcome(case, folder))
            if Model.refused:
                print(f"Stopped: Claude on Bedrock did not answer. Check the model settings in .env.\n{str(Model.refused)[:200]}")
                return 1
            if problem:
                problems.append(problem)
        failed += bool(problems)
        note = f"  <- {problems[0]} ({len(problems)} of {repeat})" if problems else ""
        print(f"{'FAIL' if problems else 'ok  '} {number:>2}. {case['say']}{note}")
    print(f"\n{len(cases) - failed} of {len(cases)} right, each asked {repeat} time(s), answered by Claude on Bedrock")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
