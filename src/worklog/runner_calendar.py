"""The two small calendar rules the worker's jobs share: a clock time written as HH:MM, and the days a daily job fires."""

from __future__ import annotations

from datetime import time

from spine.config.calendar import WEEKDAY_NAMES

from worklog.config import ProjectConfig


def fire_days(config: ProjectConfig) -> list[str]:
    """The days the daily job fires: each working day, or the day after each one when reports are made the next day."""
    shift = config.day_offset
    return [WEEKDAY_NAMES[(WEEKDAY_NAMES.index(d) + shift) % 7] for d in config.working_days]


def clock(text: str) -> time:
    hour, minute = (int(part) for part in text.split(":"))
    return time(hour, minute)
