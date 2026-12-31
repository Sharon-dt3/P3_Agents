"""A 1-or-0 setting that lets a job do something without a person."""

import os
from collections.abc import Mapping

_TRUE, _FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off", ""}


def switched_on(name: str, env: Mapping[str, str] | None = None) -> bool:
    """False unless the setting is on. A set-but-unreadable value is an error, never a quiet default either way."""
    env = os.environ if env is None else env
    raw = (env.get(name) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name} must be 1 or 0, not {raw!r}")
