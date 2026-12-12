"""The daily clean-up the runners schedule: delete what is past the period, when a period is in force."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from p1.storage.retention import DEFAULT_CACHE_DIR, purge_expired
from p1.storage.retention_policy import effective_days


def run_retention_job(
    db_path: str | Path, *, cache_dir: str | Path = DEFAULT_CACHE_DIR, log: Callable[[str], None] = print,
) -> None:
    """One daily pass. With no period set it does nothing. It never raises: a failed clean-up is logged and
    tried again tomorrow, and must never stop a runner."""
    try:
        days = effective_days(db_path)
        if days is None:
            return
        result = purge_expired(days, db_path=db_path, cache_dir=cache_dir)
        log(
            f"[retention] kept {days} days: deleted {result.messages} message(s), "
            f"{result.classifications} label(s), {result.classification_points} point(s), "
            f"{result.cache_files} cached response(s)"
        )
    except Exception as exc:  # noqa: BLE001
        log(f"[retention] FAILED -- {type(exc).__name__}: {exc}")
