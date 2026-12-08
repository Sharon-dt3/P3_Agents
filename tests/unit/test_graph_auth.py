"""Every call to Microsoft for a Graph token has a time limit, so a dropped connection cannot freeze a runner
(MSAL waits for ever by default). A fake MSAL client and a cache in tmp_path: no network, no real cache."""

from __future__ import annotations

from p1.adapters import graph_auth
from p1.adapters.graph_auth import get_access_token


class FakeApp:
    def __init__(self, token_cache, timeout):
        self.timeout = timeout

    def get_accounts(self):
        return [{"home_account_id": "a"}]

    def acquire_token_silent(self, scopes, account):
        return {"access_token": "access-token"}


def test_every_call_to_microsoft_has_a_time_limit(tmp_path):
    made = []

    def make(client_id, authority, token_cache, timeout=None):
        made.append(FakeApp(token_cache, timeout))
        return made[-1]

    token = get_access_token(
        tenant_id="t", client_id="c", cache_path=tmp_path / "cache.bin", app_factory=make, allow_interactive=False
    )

    assert token == "access-token"
    assert made[0].timeout == graph_auth.NETWORK_TIMEOUT_SECONDS
    assert 0 < graph_auth.NETWORK_TIMEOUT_SECONDS <= 30
