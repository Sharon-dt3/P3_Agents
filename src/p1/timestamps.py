"""Reading the message times Teams writes."""

from __future__ import annotations

import re
from datetime import datetime, timezone

_SECONDS_FRACTION = re.compile(r"\.(\d+)")


def parse_timestamp(value: str) -> datetime:
    """An ISO 8601 time, with "Z" or an offset; one without a zone is UTC. Raises ValueError for anything else.

    Teams drops the trailing zeros of the seconds' fraction ("12:05.63"), which Python 3.10 cannot read, so the fraction is made six digits first."""
    text = value.replace("Z", "+00:00")
    text = _SECONDS_FRACTION.sub(lambda match: "." + match.group(1)[:6].ljust(6, "0"), text, count=1)
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
