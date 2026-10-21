from __future__ import annotations

import json
from datetime import date

import pytest

from worklog.sources import CompositeSource, MockWorkRecordSource, SourceError
from worklog.testing import make_entry


def write(path, **data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


ROW = {"entry_id": "1", "source": "jira", "identity": "acc-ann", "work_date": "2026-10-12", "minutes": 60, "description": "d", "ref": "r"}


def test_the_mock_source_returns_only_the_requested_days(tmp_path):
    rows = [ROW, {**ROW, "entry_id": "2", "work_date": "2026-10-14"}, {**ROW, "entry_id": "3", "work_date": "2026-10-20"}]
    source = MockWorkRecordSource(write(tmp_path / "e.json", project_id="p", entries=rows))
    got = source.fetch("p", date(2026, 10, 12), date(2026, 10, 14))
    assert [e.entry_id for e in got] == ["1", "2"]


def test_a_file_for_another_project_is_refused(tmp_path):
    source = MockWorkRecordSource(write(tmp_path / "e.json", project_id="other", entries=[ROW]))
    with pytest.raises(SourceError, match="not 'p'"):
        source.fetch("p", date(2026, 10, 12), date(2026, 10, 12))


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"entries": "nope"}, "'entries' list"),
        ({"entries": [{"entry_id": "1"}]}, "missing source"),
        ({"entries": [{**ROW, "work_date": "12 Oct"}]}, "entry 0"),
        ({"entries": [{**ROW, "minutes": -5}]}, "negative"),
        ({"entries": [{**ROW, "minutes": "lots"}]}, "entry 0"),
    ],
)
def test_a_malformed_file_is_a_source_error(tmp_path, payload, message):
    source = MockWorkRecordSource(write(tmp_path / "e.json", **payload))
    with pytest.raises(SourceError, match=message):
        source.fetch("p", date(2026, 10, 12), date(2026, 10, 12))


def test_a_missing_or_broken_file_is_a_source_error(tmp_path):
    with pytest.raises(SourceError, match="cannot read"):
        MockWorkRecordSource(tmp_path / "missing.json").fetch("p", date(2026, 10, 12), date(2026, 10, 12))
    broken = tmp_path / "b.json"
    broken.write_text("{nope", encoding="utf-8")
    with pytest.raises(SourceError, match="not valid JSON"):
        MockWorkRecordSource(broken).fetch("p", date(2026, 10, 12), date(2026, 10, 12))


class Failing:
    name = "jira"

    def fetch(self, project_id, first_day, last_day):
        raise SourceError("401 unauthorized")


class Fixed:
    name = "excel"

    def fetch(self, project_id, first_day, last_day):
        return [make_entry()]


def test_the_composite_joins_sources_and_fails_whole_if_one_fails():
    assert len(CompositeSource([Fixed(), Fixed()]).fetch("p", date(2026, 10, 12), date(2026, 10, 12))) == 2
    with pytest.raises(SourceError, match="jira: 401 unauthorized"):
        CompositeSource([Fixed(), Failing()]).fetch("p", date(2026, 10, 12), date(2026, 10, 12))
