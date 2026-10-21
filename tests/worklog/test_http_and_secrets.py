from __future__ import annotations

import logging

import httpx
import pytest

from worklog.http import HttpClient, HttpError
from worklog.secrets import EnvSecretProvider, MissingSecretError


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
