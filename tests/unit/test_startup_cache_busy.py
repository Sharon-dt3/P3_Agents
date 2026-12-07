"""A runner that starts while the other runner holds the shared Graph sign-in cache waits for it instead of
dying (7 Dec 2026: a restarted runner gave up after one 60 s wait, and stayed down until someone started it
again). Only that wait is retried: a real sign-in problem still stops startup. Both runners share the code,
so every test runs against both."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from p1.adapters.graph_auth import GraphAuthError, GraphCacheBusy

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

RUNNERS = ["live_runner_p1_agent_test", "live_runner_teams_agent_test"]


@pytest.fixture(params=RUNNERS)
def stand(request, monkeypatch):
    runner = importlib.import_module(request.param)
    lines: list[str] = []
    slept: list[float] = []
    monkeypatch.setattr(runner, "_log", lines.append)
    monkeypatch.setattr(runner.time, "sleep", slept.append)
    return SimpleNamespace(runner=runner, lines=lines, slept=slept)


def busy():
    return GraphCacheBusy("Another runner has held the Graph sign-in cache x for over 60s; this poll was skipped")


def test_a_cache_that_is_busy_is_a_kind_of_sign_in_error_so_other_callers_are_unchanged():
    assert issubclass(GraphCacheBusy, GraphAuthError)


def test_startup_waits_while_the_other_runner_holds_the_cache_and_then_goes_on(stand, monkeypatch):
    attempts = []

    def token(**kwargs):
        attempts.append(1)
        if len(attempts) < 4:
            raise busy()
        return "token"

    monkeypatch.setattr(stand.runner, "get_access_token", token)

    stand.runner._wait_for_token("tenant", "client")

    assert len(attempts) == 4
    assert sum("holding the Graph sign-in cache" in line for line in stand.lines) == 3
    assert stand.slept == [stand.runner._CACHE_BUSY_RETRY_SECONDS] * 3


def test_a_real_sign_in_problem_still_stops_startup_at_once(stand, monkeypatch):
    def denied(**kwargs):
        raise GraphAuthError("refresh token revoked")

    monkeypatch.setattr(stand.runner, "get_access_token", denied)

    with pytest.raises(GraphAuthError, match="revoked"):
        stand.runner._wait_for_token("tenant", "client")

    assert stand.slept == []


def test_a_damaged_cache_is_not_mistaken_for_a_busy_one(stand, monkeypatch):
    def damaged(**kwargs):
        raise GraphAuthError("The Graph sign-in cache x is damaged")

    monkeypatch.setattr(stand.runner, "get_access_token", damaged)

    with pytest.raises(GraphAuthError, match="damaged"):
        stand.runner._wait_for_token("tenant", "client")


def test_waiting_for_the_internet_and_for_the_cache_can_both_happen_at_startup(stand, monkeypatch):
    from requests.exceptions import ConnectionError as NoInternet

    steps = iter([NoInternet("offline"), busy(), "token"])

    def token(**kwargs):
        step = next(steps)
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(stand.runner, "get_access_token", token)

    stand.runner._wait_for_token("tenant", "client")

    assert stand.slept == [stand.runner._NETWORK_WAIT_SECONDS, stand.runner._CACHE_BUSY_RETRY_SECONDS]
