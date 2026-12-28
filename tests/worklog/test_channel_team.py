"""A project whose channel is in another team sends that team with its posts, and one that names none sends none."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx

from worklog.publishers import teams_of

TEAM = "11111111-2222-3333-4444-555555555555"


def test_only_a_project_that_names_a_team_gives_one():
    configs = [SimpleNamespace(target_channel_id="a", team_id=TEAM), SimpleNamespace(target_channel_id="b", team_id=None)]

    assert teams_of(configs) == {"a": TEAM}


def test_the_team_goes_with_a_post_to_its_channel_and_no_other(monkeypatch):
    from p1.adapters.factory import get_teams_publisher

    sent = []
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "power_automate")
    monkeypatch.setenv("POWER_AUTOMATE_FLOW_URL", "https://flow.example.test/post")
    publisher = get_teams_publisher(team_id_for={"19:other": TEAM}.get)
    publisher._client = httpx.Client(transport=httpx.MockTransport(lambda request: sent.append(json.loads(request.content)) or httpx.Response(202)))

    publisher.post_channel_message("19:other", "one")
    publisher.post_channel_message("19:own", "two")

    assert sent[0]["team_id"] == TEAM
    assert "team_id" not in sent[1]
