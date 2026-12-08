"""
Unattended Graph token refresh for the live runner (CHN-01's own
"separate future step" from scripts/graph_login.py, finally taken).

graph_login.py's own docstring says it plainly: "This access token is
short-lived by design -- re-run this script whenever it expires.
Turning this into something that refreshes itself automatically
without a human in the loop is a separate future step, deliberately
not attempted here." A live runner that polls Graph every few minutes,
all day, cannot work at all if a person has to re-run an interactive
device-code sign-in roughly once an hour -- so this module is that
step, built the same way MSAL itself recommends: a persisted
SerializableTokenCache holding the refresh token from one initial
interactive sign-in, and every later call going through
acquire_token_silent() first, which mints a fresh access token from
the cached refresh token with no browser, no code, and no human,
unless that refresh token has itself expired or been revoked.

get_access_token(allow_interactive=False) is the shape every unattended
caller (the live runner's own poll loop) must use: if silent refresh
fails for any reason, this raises GraphAuthError rather than ever
falling back to a blocking interactive prompt on a background thread
nobody may be watching. allow_interactive=True (the default, and what
a person running this by hand wants) is the one-time-seeding path: no
cached account yet, or the cached refresh token is dead, so a real
device-code sign-in runs -- exactly scripts/graph_login.py's own flow,
reused here rather than re-implemented, with the one addition that its
result also gets written into the persisted cache this time.

The cache file itself holds a live refresh token -- as sensitive as any
other credential in .env -- so it lives under data/ alongside the
sqlite databases, which .gitignore already excludes wholesale, rather
than inventing a new ignore rule.

Several runners share the one file (the two P1 runners both use the
default path), so it is protected three ways. Writes are atomic: a
temporary file in the same folder is written and renamed over the
cache, so a reader sees the whole old file or the whole new one, never
half of either (the old truncate-then-write left a stray character
behind on 24 Nov 2026 and every Teams poll failed for nine days). Only
one process at a time may load, refresh and save (an exclusive lock
beside the file), so one runner's refresh never overwrites another's.
And a file that cannot be read raises GraphCacheDamagedError, a
GraphAuthError, instead of a bare JSON error that no caller handled:
the runner then says so in its log (and refuses to start) rather than
failing every poll with a message that points nowhere.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import msal

GRAPH_SCOPES = [
    "ChannelMessage.Read.All",  # the only Graph call anything live makes -- see graph_login.py
]

# Repo-root-relative, matching every other script's own data/*.db convention.
DEFAULT_CACHE_PATH = Path(__file__).resolve().parent.parent.parent.parent / "data" / "graph_token_cache.bin"

NETWORK_TIMEOUT_SECONDS = 20.0
"""How long one call to Microsoft may take to connect and to answer. MSAL's own default is no limit at all: on 8 Dec
2026 a connection that dropped left a refresh waiting in a TLS handshake for ten hours, holding the cache lock, so
neither runner could get a token. With a limit the call fails, the lock is released and the next poll tries again."""

LOCK_WAIT_SECONDS = 60.0
"""How long one runner waits for another to finish refreshing the shared cache. A silent refresh is one
network call, so this is generous; if it runs out the poll is skipped and tried again next interval."""


class GraphAuthError(Exception):
    """Raised whenever a valid access token could not be produced.
    Unattended callers (allow_interactive=False) must treat this as
    "skip this poll, log it loudly, try again next interval" -- never
    as a reason to block. It means either no account has ever been
    cached (graph_login was never run against this cache), or the
    cached refresh token itself has expired/been revoked (Azure AD
    default is 90 days of no use, or sooner if an admin revokes it or
    the user's password changes) -- both require a real human to sign
    in again, which only allow_interactive=True ever attempts."""


class GraphCacheDamagedError(GraphAuthError):
    """The cache file exists but cannot be read. It is not "never signed in" and not "token expired": the file itself
    is damaged. Unattended callers skip the poll, as with any GraphAuthError; a person runs
    scripts/graph_repair_token_cache.py, or deletes the file and runs scripts/graph_seed_token_cache.py to sign in again."""


def _damaged(cache_path: Path, reason: str) -> GraphCacheDamagedError:
    # Never put the file's text in the message: it holds a refresh token. Only where it went wrong.
    return GraphCacheDamagedError(
        f"The Graph sign-in cache {cache_path} cannot be read ({reason}). Nothing was changed. "
        "To mend it run scripts/graph_repair_token_cache.py; if that cannot, delete the file "
        "and run scripts/graph_seed_token_cache.py to sign in again."
    )


def _load_cache(cache_path: Path) -> msal.SerializableTokenCache:
    cache = msal.SerializableTokenCache()
    if not cache_path.exists():
        return cache
    try:
        text = cache_path.read_text()
        holds_object = isinstance(json.loads(text), dict)
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError are both ValueErrors
        raise _damaged(cache_path, f"{type(exc).__name__}: {exc}") from None
    if not holds_object:
        raise _damaged(cache_path, "the file does not hold a JSON object")
    cache.deserialize(text)
    return cache


def _save_cache_if_changed(cache: msal.SerializableTokenCache, cache_path: Path) -> None:
    if cache.has_state_changed:
        write_cache_atomically(cache_path, cache.serialize())


def write_cache_atomically(cache_path: Path, text: str) -> None:
    """Replace the cache with `text` in one step: write a temporary file beside it, then rename it over the cache.
    A reader (another runner, or this one after a crash) sees the old file or the new one, never a torn mix. The
    file is private to its owner because it holds a refresh token. If anything fails the old file is untouched."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=cache_path.parent, prefix=cache_path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, cache_path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


class GraphCacheBusy(GraphAuthError):
    """Another runner held the cache for the whole wait. Nothing is wrong with the sign-in: a poll skips
    this time, and a runner that is starting waits and asks again (it must not die for it)."""


@contextlib.contextmanager
def exclusive_access(cache_path: Path, wait_seconds: float = LOCK_WAIT_SECONDS) -> Iterator[None]:
    """One process at a time may load, refresh and save the cache. The lock is a file beside the cache, released by the
    operating system if the holder dies, so it can never be left stuck. Waiting longer than `wait_seconds` raises
    GraphCacheBusy (a GraphAuthError), which an unattended caller treats as "skip this poll"."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_path.with_name(cache_path.name + ".lock")
    with open(lock_path, "a") as handle:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GraphCacheBusy(
                        f"Another runner has held the Graph sign-in cache {cache_path} for over {wait_seconds:g}s; "
                        "this poll was skipped and will be tried again."
                    ) from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def get_access_token(
    *,
    tenant_id: str,
    client_id: str,
    cache_path: Path = DEFAULT_CACHE_PATH,
    allow_interactive: bool = True,
    app_factory=msal.PublicClientApplication,
    lock_wait_seconds: float = LOCK_WAIT_SECONDS,
) -> str:
    """Returns a live Graph access token, refreshing silently from the
    persisted cache whenever possible.

    app_factory is the same test seam scripts/graph_login.py's own
    acquire_token() already uses -- production always calls the real
    msal.PublicClientApplication (the default); tests substitute a fake
    one so no real network call and no real interactive login ever
    happens under pytest.
    """
    with exclusive_access(cache_path, lock_wait_seconds):
        cache = _load_cache(cache_path)
        app = app_factory(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            token_cache=cache,
            timeout=NETWORK_TIMEOUT_SECONDS,
        )

        accounts = app.get_accounts()
        if accounts:
            result = app.acquire_token_silent(GRAPH_SCOPES, account=accounts[0])
            if result and "access_token" in result:
                _save_cache_if_changed(cache, cache_path)
                return result["access_token"]

        if not allow_interactive:
            raise GraphAuthError(
                "No valid cached Graph token: either scripts/graph_seed_token_cache.py has never been "
                "run against this cache, or the cached refresh token has expired/been revoked. "
                "Run scripts/graph_seed_token_cache.py once (interactive sign-in) to fix this."
            )

        # Exactly graph_login.py's own device-code flow, reused rather than
        # duplicated -- the only difference is the result is also persisted
        # into `cache` here, which graph_login.py's own .env-only flow never did.
        flow = app.initiate_device_flow(scopes=GRAPH_SCOPES)
        if "user_code" not in flow:
            raise GraphAuthError(f"Could not start device flow: {flow.get('error_description', flow)}")
        print(flow["message"])
        result = app.acquire_token_by_device_flow(flow)
        if "access_token" not in result:
            raise GraphAuthError(
                f"Sign-in did not produce a token: {result.get('error')} -- {result.get('error_description')}"
            )
        _save_cache_if_changed(cache, cache_path)
        return result["access_token"]
