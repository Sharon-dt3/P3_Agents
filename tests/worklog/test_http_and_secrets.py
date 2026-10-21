from __future__ import annotations

import json
import logging

import httpx
import pytest

from worklog.http import HttpClient, HttpError
from worklog.secrets import EnvSecretProvider, MissingSecretError
from worklog.testing import project_data


def client(handler, **kw):
    sleeps: list[float] = []
    c = HttpClient("https://x.example.invalid", transport=httpx.MockTransport(handler), sleep=sleeps.append, backoff_seconds=1.0, **kw)
    return c, sleeps


def test_a_good_reply_is_returned():
    c, _ = client(lambda r: httpx.Response(200, json={"ok": True}))
    assert c.get_json("/a") == {"ok": True}


def test_a_429_is_retried_after_the_wait_the_server_asked_for():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "7"}) if len(calls) == 1 else httpx.Response(200, json={})

    c, sleeps = client(handler)
    c.get_json("/a")
    assert len(calls) == 2
    assert sleeps == [7.0]


def test_the_wait_is_capped():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "99999"}) if len(calls) == 1 else httpx.Response(200, json={})

    c, sleeps = client(handler)
    c.get_json("/a")
    assert sleeps == [60.0]


def test_a_server_error_is_retried_then_given_up_on():
    c, sleeps = client(lambda r: httpx.Response(503), max_retries=2)
    with pytest.raises(HttpError, match="HTTP 503") as caught:
        c.get_json("/a")
    assert caught.value.status == 503
    assert sleeps == [1.0, 2.0]


def test_a_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(403)

    c, sleeps = client(handler)
    with pytest.raises(HttpError, match="HTTP 403"):
        c.get_json("/a")
    assert len(calls) == 1
    assert sleeps == []


def test_a_network_failure_is_retried_then_reported_without_details_that_could_leak():
    def handler(request):
        raise httpx.ConnectError("boom with secret-token-123 in it", request=request)

    c, sleeps = client(handler, max_retries=1)
    with pytest.raises(HttpError, match="could not reach the server") as caught:
        c.get_json("/a?token=secret-token-123")
    assert "secret-token-123" not in str(caught.value)
    assert len(sleeps) == 1


def test_an_error_and_the_logs_never_contain_the_query_string_or_credentials(caplog):
    c = HttpClient("https://x.example.invalid", auth=("me@example.invalid", "super-secret-token"), transport=httpx.MockTransport(lambda r: httpx.Response(503)), sleep=lambda s: None, max_retries=1)
    with caplog.at_level(logging.DEBUG), pytest.raises(HttpError) as caught:
        c.get_json("/a", params={"since": "1234567", "apikey": "query-secret"})
    everything = str(caught.value) + caplog.text
    for secret in ("super-secret-token", "me@example.invalid", "query-secret", "1234567"):
        assert secret not in everything


def test_it_sends_basic_credentials_to_the_server_only():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={})

    c = HttpClient("https://x.example.invalid", auth=("me@example.invalid", "tok"), transport=httpx.MockTransport(handler))
    c.get_json("/a")
    assert seen["auth"].startswith("Basic ")


def test_a_link_to_another_host_is_refused():
    c, _ = client(lambda r: httpx.Response(200, json={}))
    with pytest.raises(HttpError, match="outside x.example.invalid"):
        c.get_json("https://attacker.example.invalid/steal")


def test_a_reply_that_is_not_json_is_an_error():
    c, _ = client(lambda r: httpx.Response(200, text="<html>login</html>"))
    with pytest.raises(HttpError, match="not JSON"):
        c.get_json("/a")


def test_the_env_provider_names_the_missing_secret_and_never_a_value():
    provider = EnvSecretProvider({"A": " value ", "EMPTY": "  "})
    assert provider.get("A") == "value"
    with pytest.raises(MissingSecretError, match="EMPTY is not set"):
        provider.get("EMPTY")
    with pytest.raises(MissingSecretError, match="NOPE is not set"):
        provider.get("NOPE")


# ---- publishers: nothing secret may leave a failed post

def test_a_failing_real_publisher_is_wrapped_so_its_flow_address_never_escapes():
    from worklog.publishers import PublishFailedError, ScrubbedPublisher

    class Leaky:
        def post_channel_message(self, channel_id, content):
            raise ConnectionError("could not reach the flow at 'https://prod.example.invalid/flow/invoke?sig=SECRETSIGNATURE' (timed out)")

    with pytest.raises(PublishFailedError) as caught:
        ScrubbedPublisher(Leaky()).post_channel_message("c", "text")
    message = str(caught.value)
    assert "SECRETSIGNATURE" not in message and "prod.example.invalid" not in message
    assert message.startswith("ConnectionError: could not reach the flow at <address removed>")
    assert caught.value.__suppress_context__ is True  # the original, with its address, is not chained into tracebacks


def test_a_good_post_passes_straight_through():
    from worklog.publishers import ScrubbedPublisher

    class Fine:
        def post_channel_message(self, channel_id, content):
            return {"ok": True, "to": channel_id}

    assert ScrubbedPublisher(Fine()).post_channel_message("c", "t") == {"ok": True, "to": "c"}


def test_teams_mode_refuses_to_start_unless_the_publisher_is_power_automate(monkeypatch, tmp_path):
    from worklog.publishers import TEAMS, build_publisher

    monkeypatch.delenv("TEAMS_PUBLISHER_MODE", raising=False)
    with pytest.raises(ValueError, match="needs TEAMS_PUBLISHER_MODE=power_automate"):
        build_publisher(TEAMS, shadow_path=tmp_path / "s.log")
    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "mock")
    with pytest.raises(ValueError, match="'mock'"):
        build_publisher(TEAMS, shadow_path=tmp_path / "s.log")


def test_teams_mode_with_power_automate_builds_a_wrapped_publisher(monkeypatch, tmp_path):
    from worklog.publishers import TEAMS, ScrubbedPublisher, build_publisher

    monkeypatch.setenv("TEAMS_PUBLISHER_MODE", "power_automate")
    monkeypatch.setenv("POWER_AUTOMATE_FLOW_URL", "https://flow.example.invalid/invoke?sig=SECRET")
    assert isinstance(build_publisher(TEAMS, shadow_path=tmp_path / "s.log"), ScrubbedPublisher)


def test_a_failed_post_never_puts_the_address_in_the_write_log_or_the_audit_trail(tmp_path):
    import sqlite3
    from contextlib import closing

    from p1.storage.db import init_db
    from worklog import approval, job
    from worklog.audit import read_audit
    from worklog.config import parse_project_config
    from worklog.publishers import ScrubbedPublisher
    from worklog.testing import MON, make_entry

    class Leaky:
        def post_channel_message(self, channel_id, content):
            raise ConnectionError("down at https://prod.example.invalid/flow?sig=SECRETSIGNATURE")

    class Src:
        name = "mock"

        def fetch(self, *_):
            return [make_entry()]

    db = str(tmp_path / "w.db")
    init_db(db)
    config = parse_project_config(project_data())
    pid = job.run_daily_report(config, Src(), MON, publisher=Leaky(), db_path=db).proposal_id
    result = approval.approve_and_send(pid, approver_id="a", publisher=ScrubbedPublisher(Leaky()), db_path=db)
    assert result.outcome == approval.SEND_FAILED
    with closing(sqlite3.connect(db)) as conn:
        stored = " ".join(row[0] for row in conn.execute("SELECT payload FROM write_log"))
    everything = stored + json.dumps(read_audit(db, pid)) + result.detail
    assert "SECRETSIGNATURE" not in everything and "prod.example.invalid" not in everything
