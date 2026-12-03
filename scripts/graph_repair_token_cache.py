"""
Mend P1's Graph sign-in cache when it holds one good document followed by stray text -- the damage that stopped every Teams
poll on 24 Nov 2026 (see DECISION_LOG.md). Says what state the file is in and, with --apply, keeps the good part.

Prints only the state, the size and how many stray characters there are. It never prints the file's text, which holds
a refresh token.

A runner that is running does not heal the file itself, on purpose: the moment ingestion works again P1 acts on whatever
Teams messages it missed. Mend the file, then start the runner in log-only mode (--mode log-only) to see what it would
do before letting it post.

Usage:
    uv run python scripts/graph_repair_token_cache.py            # look only
    uv run python scripts/graph_repair_token_cache.py --apply    # mend it
    uv run python scripts/graph_repair_token_cache.py --cache PATH
Exit status: 0 healthy or mended, 1 cannot be mended or is missing, 3 repairable and not yet mended.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packages" / "spine" / "src"))

from p1.adapters.graph_auth import DEFAULT_CACHE_PATH, GraphAuthError
from p1.adapters.graph_cache_repair import CacheState, diagnose, repair


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mend P1's Graph sign-in cache if it has stray text after a good document.")
    parser.add_argument("--apply", action="store_true", help="mend the file (without this, only say what state it is in)")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE_PATH, help="the cache file (default: data/graph_token_cache.bin)")
    args = parser.parse_args(argv)

    found = diagnose(args.cache)
    print(f"{args.cache}: {found.state.value}, {found.size} characters" + (f", {found.stray} stray after the good document" if found.stray else ""))
    if found.state is CacheState.HEALTHY:
        print("Nothing to do.")
        return 0
    if found.state is CacheState.MISSING:
        print("No cache. Run scripts/graph_seed_token_cache.py to sign in.")
        return 1
    if found.state is CacheState.UNUSABLE:
        print("It cannot be mended. Delete it and run scripts/graph_seed_token_cache.py to sign in again.")
        return 1
    if not args.apply:
        print("It can be mended: the good document is kept and the stray text dropped. Run again with --apply.")
        return 3
    try:
        after = repair(args.cache)
    except GraphAuthError as exc:
        print(f"Not mended: {exc}")
        return 1
    print(f"Mended: now {after.state.value}, {after.size} characters.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
