"""Mending a Graph sign-in cache that holds one good document followed by stray text.

That was the damage on 24 Nov 2026: 8,420 characters of a valid cache, then one more character, so every
read failed. Mending keeps the good document and drops what follows it. It is deliberately a person's act
(scripts/graph_repair_token_cache.py), never something a runner does by itself: a runner that healed its own
cache would begin ingesting again the moment it did, with nobody having decided to let it.

Nothing here ever returns, logs or prints the file's text. It holds a refresh token.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import msal

from p1.adapters.graph_auth import (
    GraphAuthError,
    exclusive_access,
    write_cache_atomically,
)


class CacheState(Enum):
    MISSING = "missing"
    HEALTHY = "healthy"
    REPAIRABLE = "repairable"
    UNUSABLE = "unusable"


@dataclass(frozen=True)
class Diagnosis:
    state: CacheState
    size: int
    """How many characters the file holds."""
    stray: int = 0
    """For a repairable file, how many characters follow its good document."""
    _good_length: int = 0


def diagnose(cache_path: Path) -> Diagnosis:
    """What state the file is in, from its structure alone."""
    if not cache_path.exists():
        return Diagnosis(CacheState.MISSING, 0)
    try:
        text = cache_path.read_text()
    except (OSError, UnicodeDecodeError):
        return Diagnosis(CacheState.UNUSABLE, cache_path.stat().st_size)
    try:
        if isinstance(json.loads(text), dict):
            return Diagnosis(CacheState.HEALTHY, len(text))
        return Diagnosis(CacheState.UNUSABLE, len(text))
    except ValueError:
        pass
    good = _first_cache_document(text)
    if good is None:
        return Diagnosis(CacheState.UNUSABLE, len(text))
    return Diagnosis(CacheState.REPAIRABLE, len(text), stray=len(text) - good, _good_length=good)


def _first_cache_document(text: str) -> int | None:
    """Where the first JSON object in the text ends, if it starts the text and MSAL accepts it as a cache."""
    start = len(text) - len(text.lstrip())
    try:
        document, end = json.JSONDecoder().raw_decode(text, start)
    except ValueError:
        return None
    if not isinstance(document, dict) or not document:
        return None
    try:
        msal.SerializableTokenCache().deserialize(text[start:end])
    except ValueError:
        return None
    return end


def repair(cache_path: Path, lock_wait_seconds: float = 10.0) -> Diagnosis:
    """Keep the good document and drop what follows it. Only a repairable file is touched; anything else raises
    GraphAuthError and is left exactly as it was. Done under the runners' own lock and written atomically, so a
    runner that happens to be refreshing cannot interleave with it. Returns the file's state afterwards."""
    with exclusive_access(cache_path, lock_wait_seconds):
        before = diagnose(cache_path)
        if before.state is CacheState.HEALTHY:
            return before
        if before.state is not CacheState.REPAIRABLE:
            raise GraphAuthError(
                f"The cache at {cache_path} is {before.state.value} and cannot be mended. Delete it and run "
                "scripts/graph_seed_token_cache.py to sign in again."
            )
        text = cache_path.read_text()
        write_cache_atomically(cache_path, text[: before._good_length].lstrip())
        return diagnose(cache_path)
