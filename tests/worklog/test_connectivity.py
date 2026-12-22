"""The test-message command, with a stand-in publisher: nothing is sent anywhere."""

import json
from datetime import datetime, timezone

import pytest

from worklog.connectivity import ACCEPTED, NO_CHANNEL, main

NOW = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)


class StandIn:
    def __init__(self, fail: Exception | None = None) -> None:
        self.fail, self.posts = fail, []

    def __call__(self, kind, *, shadow_path):
        self.kind = kind
        return self

    def post_channel_message(self, channel_id, content):
        if self.fail:
            raise self.fail
        self.posts.append((channel_id, content))


def run(argv, publisher, capsys):
    code = main(argv, publisher_factory=publisher, now_fn=lambda: NOW)
    return code, json.loads(capsys.readouterr().out)


def test_it_posts_one_labelled_line_to_the_named_channel_through_the_teams_publisher(capsys):
    publisher = StandIn()

    code, said = run(["--channel=19:abc@thread.tacv2"], publisher, capsys)

    assert (code, said) == (0, {"ok": True, "said": ACCEPTED})
    assert publisher.kind == "teams"
    ((channel, content),) = publisher.posts
    assert channel == "19:abc@thread.tacv2"
    assert content.startswith("[DEB test message - 2026-12-22 10:30 UTC]")
    assert "No action needed" in content


@pytest.mark.parametrize("channel", ["", "  ", "19:a b"])
def test_a_missing_or_multi_word_channel_is_refused_and_nothing_is_posted(channel, capsys):
    publisher = StandIn()

    code, said = run([f"--channel={channel}"], publisher, capsys)

    assert (code, said) == (1, {"ok": False, "said": NO_CHANNEL})
    assert publisher.posts == []


def test_a_failed_post_is_said_in_words_and_ends_non_zero(capsys):
    code, said = run(["--channel=19:abc@thread"], StandIn(RuntimeError("the kill switch is pressed")), capsys)

    assert code == 1
    assert said["ok"] is False
    assert "the kill switch is pressed" in said["said"]


def test_a_publisher_that_cannot_be_built_is_said_too(capsys):
    def refuse(kind, *, shadow_path):
        raise ValueError("Teams posting needs TEAMS_PUBLISHER_MODE=power_automate")

    code, said = run(["--channel=19:abc@thread"], refuse, capsys)

    assert code == 1
    assert "TEAMS_PUBLISHER_MODE" in said["said"]
