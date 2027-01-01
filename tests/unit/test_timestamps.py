"""Teams drops the trailing zeros of a time's seconds, which Python 3.10 cannot read by itself (the blocker check failed on one, live, 2026-12-29)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from p1.blocker_agent.situation import moment
from p1.reporting.blocker_followup import _when
from p1.timestamps import parse_timestamp


@pytest.mark.parametrize(("fraction", "microseconds"), [("", 0), (".6", 600000), (".63", 630000), (".630", 630000), (".6300123", 630012)])
def test_any_length_of_the_seconds_fraction_is_read(fraction, microseconds):
    expected = datetime(2026, 12, 29, 11, 12, 5, microseconds, tzinfo=timezone.utc)
    for read in (parse_timestamp, moment, _when):
        assert read(f"2026-12-29T11:12:05{fraction}Z") == expected


def test_an_offset_is_kept_and_a_time_without_a_zone_is_utc():
    assert parse_timestamp("2026-12-29T16:42:05.63+05:30").utcoffset() == timedelta(hours=5, minutes=30)
    assert parse_timestamp("2026-12-29T11:12:05").tzinfo == timezone.utc


def test_text_that_is_not_a_time_is_refused():
    with pytest.raises(ValueError):
        parse_timestamp("yesterday")
    assert _when("yesterday") is None
