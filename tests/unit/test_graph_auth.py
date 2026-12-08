"""The shared Graph sign-in cache: written whole or not at all, used by one runner at a time, and a damaged file
named for what it is (the failure of 24 Nov 2026, when a stray character stopped every Teams poll for nine days).

Every test uses a cache file in tmp_path and a fake MSAL client: none touches data/graph_token_cache.bin or the network.
The secret marker below stands for a refresh token; no message may ever contain it.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest
import requests

from p1.adapters import graph_auth
from p1.adapters.graph_auth import (
    GraphAuthError,
    GraphCacheBusy,
    GraphCacheDamagedError,
    exclusive_access,
    get_access_token,
    write_cache_atomically,
)

SECRET = "REFRESH-TOKEN-MARKER-9f31"
HEALTHY = json.dumps({"RefreshToken": {"k": {"secret": SECRET}}, "Account": {"a": {"username": "x@example.test"}}}, indent=4)


class FakeApp:
    """Stands in for msal.PublicClientApplication. `silent` decides what a silent refresh does."""

    def __init__(self, token_cache, *, accounts=True, silent=None, flow=None):
        self.cache = token_cache
        self._accounts = accounts
        self._silent = silent or (lambda cache: {"access_token": "access-token"})
        self.flow = flow if flow is not None else {"user_code": "ABC", "message": "go sign in"}
        self.device_flow_started = False

    def get_accounts(self):
        return [{"home_account_id": "a"}] if self._accounts else []

    def acquire_token_silent(self, scopes, account):
        return self._silent(self.cache)

    def initiate_device_flow(self, scopes):
        self.device_flow_started = True
        return self.flow

    def acquire_token_by_device_flow(self, flow):
        self.cache.deserialize(HEALTHY)
        self.cache.has_state_changed = True
        return {"access_token": "signed-in-token"}


def factory(**options):
    made = []

    def make(client_id, authority, token_cache, timeout=None):
        app = FakeApp(token_cache, **options)
        app.timeout = timeout
        made.append(app)
        return app

    make.made = made
    return make


def token(path: Path, app_factory, **more) -> str:
    return get_access_token(tenant_id="t", client_id="c", cache_path=path, app_factory=app_factory, **more)


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    path = tmp_path / "graph_token_cache.bin"
    path.write_text(HEALTHY)
    return path


# ------------------------------------------------------------------------------ the normal path


def test_a_cached_account_gives_a_token_without_a_sign_in(cache):
    app = factory()
    assert token(cache, app, allow_interactive=False) == "access-token"
    assert app.made[0].device_flow_started is False


def test_a_refresh_that_changes_the_cache_saves_it_whole_and_privately(cache):
    def refreshed(c):
        c.deserialize(json.dumps({"RefreshToken": {"k": {"secret": "new-secret"}}}))
        c.has_state_changed = True
        return {"access_token": "t"}

    token(cache, factory(silent=refreshed))

    assert json.loads(cache.read_text())["RefreshToken"]["k"]["secret"] == "new-secret"
    assert os.stat(cache).st_mode & 0o777 == 0o600
    assert sorted(p.name for p in cache.parent.iterdir()) == [cache.name, cache.name + ".lock"]  # no temporary file left


def test_a_refresh_that_changes_nothing_does_not_rewrite_the_file(cache):
    before = os.stat(cache).st_ino, cache.read_text()
    token(cache, factory())
    assert (os.stat(cache).st_ino, cache.read_text()) == before


def test_no_cache_and_no_person_is_an_ordinary_auth_error_not_a_damaged_file(tmp_path):
    with pytest.raises(GraphAuthError) as raised:
        token(tmp_path / "none.bin", factory(accounts=False), allow_interactive=False)
    assert not isinstance(raised.value, GraphCacheDamagedError)


def test_signing_in_by_hand_writes_the_cache(tmp_path):
    path = tmp_path / "new.bin"
    assert token(path, factory(accounts=False), allow_interactive=True) == "signed-in-token"
    assert json.loads(path.read_text())["RefreshToken"]["k"]["secret"] == SECRET


# ------------------------------------------------------------------------------ writes are all or nothing


def test_a_write_that_fails_leaves_the_old_cache_and_no_temporary_file(cache, monkeypatch):
    def disk_full(source, target):
        raise OSError("no space left on device")

    monkeypatch.setattr(graph_auth.os, "replace", disk_full)
    with pytest.raises(OSError, match="no space"):
        write_cache_atomically(cache, "{}")

    assert cache.read_text() == HEALTHY
    assert [p.name for p in cache.parent.iterdir()] == [cache.name]


def test_a_reader_never_sees_half_a_cache_while_writers_replace_it(tmp_path):
    """The bug itself: truncate-then-write let a reader (or a crash) find an empty or torn file."""
    path = tmp_path / "shared.bin"
    write_cache_atomically(path, json.dumps({"n": 0}))
    stop, failures, reads = threading.Event(), [], [0]

    def writer(padding):
        n = 0
        while not stop.is_set():
            n += 1
            write_cache_atomically(path, json.dumps({"n": n, "pad": "x" * padding}))

    def reader():
        while not stop.is_set():
            try:
                json.loads(path.read_text())
                reads[0] += 1
            except ValueError as error:
                failures.append(str(error))

    threads = [threading.Thread(target=writer, args=(size,)) for size in (5, 20000)] + [threading.Thread(target=reader)]
    for thread in threads:
        thread.start()
    time.sleep(1.0)
    stop.set()
    for thread in threads:
        thread.join()

    assert failures == []
    assert reads[0] > 100  # the reader really ran


# ------------------------------------------------------------------------------ one runner at a time


def test_runners_refreshing_together_never_lose_each_others_update(tmp_path):
    path = tmp_path / "shared.bin"
    path.write_text(json.dumps({"counter": 0}))

    def counting(c):
        state = json.loads(c.serialize())
        time.sleep(0.02)
        state["counter"] += 1
        c.deserialize(json.dumps(state))
        c.has_state_changed = True
        return {"access_token": "t"}

    runners = [threading.Thread(target=token, args=(path, factory(silent=counting))) for _ in range(8)]
    for runner in runners:
        runner.start()
    for runner in runners:
        runner.join()

    assert json.loads(path.read_text())["counter"] == 8


def test_a_runner_that_cannot_get_the_lock_skips_the_poll_instead_of_waiting_forever(cache):
    with exclusive_access(cache), pytest.raises(GraphCacheBusy, match="Another runner has held"):
        token(cache, factory(), lock_wait_seconds=0.2)


def test_the_lock_is_released_even_when_the_call_fails(tmp_path):
    path = tmp_path / "x.bin"
    path.write_text("{ not json")
    with pytest.raises(GraphCacheDamagedError):
        token(path, factory())
    with exclusive_access(path, wait_seconds=0.2):  # would raise if the failed call had kept it
        pass



# ------------------------------------------------------------------------------ a dropped connection cannot freeze a runner


def test_every_call_to_microsoft_has_a_time_limit(cache):
    """MSAL waits for ever by default; on 8 Dec 2026 one call waited ten hours in a TLS handshake while holding the lock."""
    app = factory()
    token(cache, app)
    assert app.made[0].timeout == graph_auth.NETWORK_TIMEOUT_SECONDS
    assert 0 < graph_auth.NETWORK_TIMEOUT_SECONDS <= 30


def test_a_call_that_times_out_fails_and_lets_the_other_runner_in(cache):
    def timed_out(c):
        raise requests.exceptions.ConnectTimeout("handshake did not finish")

    with pytest.raises(requests.exceptions.ConnectTimeout):
        token(cache, factory(silent=timed_out))

    assert token(cache, factory(), lock_wait_seconds=0.2) == "access-token"  # the lock was released

# ------------------------------------------------------------------------------ a damaged file is named, not mistaken


DAMAGED = {
    "a good document and one stray character (the live shape)": HEALTHY + "}",
    "a good document and a second one": HEALTHY + HEALTHY,
    "cut off half way": HEALTHY[: len(HEALTHY) // 2],
    "empty": "",
    "not an object": "[]",
    "not JSON": "garbage",
}


@pytest.mark.parametrize("content", DAMAGED.values(), ids=DAMAGED.keys())
@pytest.mark.parametrize("allow_interactive", [False, True])
def test_a_damaged_cache_is_a_clear_auth_error_that_leaves_the_file_alone(tmp_path, content, allow_interactive):
    path = tmp_path / "graph_token_cache.bin"
    path.write_text(content)
    app = factory()

    with pytest.raises(GraphCacheDamagedError) as raised:
        token(path, app, allow_interactive=allow_interactive)

    message = str(raised.value)
    assert isinstance(raised.value, GraphAuthError)  # so every existing `except GraphAuthError` handles it
    assert str(path) in message
    assert "graph_repair_token_cache.py" in message
    assert SECRET not in message  # the file's text is never quoted
    assert path.read_text() == content  # nothing was changed
    assert app.made == [] or not app.made[0].device_flow_started  # and no sign-in was started in the background


def test_a_file_that_is_not_text_is_damaged_too(tmp_path):
    path = tmp_path / "graph_token_cache.bin"
    path.write_bytes(b"\xff\xfe\x00 not utf-8")
    with pytest.raises(GraphCacheDamagedError):
        token(path, factory())
