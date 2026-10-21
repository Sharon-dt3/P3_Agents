"""Builders and fakes the worklog tests share: sample dates, a project definition, an entry factory and a recording publisher."""

from __future__ import annotations

import zlib
from datetime import date

from worklog.models import WorkEntry

MON = date(2026, 10, 12)
TUE = date(2026, 10, 13)
WED = date(2026, 10, 14)
THU = date(2026, 10, 15)
FRI = date(2026, 10, 16)
SAT = date(2026, 10, 17)


def project_data(**overrides) -> dict:
    data = {
        "project_id": "p",
        "display_name": "Project P",
        "timezone": "Asia/Colombo",
        "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "sources": ["jira", "excel"],
        "publish": {"target_channel_id": "summary-channel"},
        "people": [
            {"person_id": "ann", "display_name": "Ann", "identities": {"jira": ["acc-ann"]}},
            {"person_id": "bob", "display_name": "Bob", "identities": {"jira": ["acc-bob"], "excel": ["Bob B"]}},
        ],
    }
    data.update(overrides)
    return data


def make_entry(identity="acc-ann", day=MON, minutes=480, *, source="jira", entry_id=None, description="PROJ-1 Work", ref=None, started_at=None) -> WorkEntry:
    eid = entry_id or f"{source}-{identity}-{day.isoformat()}-{minutes}-{zlib.crc32(description.encode()):08x}"
    return WorkEntry(eid, source, identity, day, minutes, description, ref or f"https://example.invalid/{eid}", started_at=started_at)


class RecordingPublisher:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str]] = []

    def post_channel_message(self, channel_id: str, content: str) -> str:
        self.posts.append((channel_id, content))
        return "ok"
