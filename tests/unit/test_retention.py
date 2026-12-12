"""Retention: message text older than the period is deleted; the system's own records are kept."""
import os
import time
from datetime import datetime, timezone

import pytest

from p1.storage.db import get_connection, init_db
from p1.storage.retention import (
    RETENTION_ENV,
    RetentionConfigError,
    purge_expired,
    retention_days_from_env,
)

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def _db(tmp_path):
    path = tmp_path / "p1.db"
    init_db(path)
    conn = get_connection(path)
    conn.execute("INSERT INTO channels (id, display_name, allowlisted) VALUES ('c1', 'One', 1)")
    conn.execute("INSERT INTO members (id, display_name) VALUES ('a', 'Alice')")
    conn.commit()
    conn.close()
    return path


def _message(path, message_id, posted_at, body="Finished the export job."):
    conn = get_connection(path)
    conn.execute(
        "INSERT INTO messages (id, channel_id, author_id, posted_at, body_raw, body_normalized) "
        "VALUES (?, 'c1', 'a', ?, ?, ?)", (message_id, posted_at, body, body),
    )
    conn.execute("INSERT INTO classifications (message_id, label, method) VALUES (?, 'update', 'model')", (message_id,))
    conn.execute("INSERT INTO classification_points (message_id, label, point_text) VALUES (?, 'update', ?)", (message_id, body))
    conn.commit()
    conn.close()


def _count(path, table):
    conn = get_connection(path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_old_messages_and_their_labels_go_and_recent_ones_stay(tmp_path):
    path = _db(tmp_path)
    _message(path, "old", "2026-09-01T10:00:00+05:30")
    _message(path, "recent", "2026-12-10T10:00:00+05:30")

    result = purge_expired(90, db_path=path, cache_dir=None, now=NOW)

    assert (result.messages, result.classifications, result.classification_points) == (1, 1, 1)
    conn = get_connection(path)
    assert [r["id"] for r in conn.execute("SELECT id FROM messages")] == ["recent"]
    assert [r["message_id"] for r in conn.execute("SELECT message_id FROM classifications")] == ["recent"]
    assert [r["message_id"] for r in conn.execute("SELECT message_id FROM classification_points")] == ["recent"]
    conn.close()


def test_the_cutoff_compares_real_instants_whatever_offset_the_time_is_written_in(tmp_path):
    path = _db(tmp_path)
    # Cutoff is 2026-12-02 12:00 UTC for a 10 day period.
    _message(path, "just-before", "2026-12-02T17:29:00+05:30")   # 11:59 UTC: old
    _message(path, "just-after", "2026-12-02T17:31:00+05:30")    # 12:01 UTC: kept
    _message(path, "z-suffix-old", "2026-12-01T00:00:00Z")

    purge_expired(10, db_path=path, cache_dir=None, now=NOW)

    conn = get_connection(path)
    assert sorted(r["id"] for r in conn.execute("SELECT id FROM messages")) == ["just-after"]
    conn.close()


def test_a_time_that_cannot_be_read_is_kept_not_deleted(tmp_path):
    path = _db(tmp_path)
    _message(path, "odd", "not a time")

    result = purge_expired(1, db_path=path, cache_dir=None, now=NOW)

    assert result.messages == 0 and _count(path, "messages") == 1


def test_the_systems_own_records_are_kept(tmp_path):
    path = _db(tmp_path)
    _message(path, "old", "2026-01-01T10:00:00+05:30")
    conn = get_connection(path)
    conn.execute("INSERT INTO digests (channel_id, date, type, content, idempotency_key) VALUES ('c1', '2026-01-01', 'daily', 'text', 'k1')")
    conn.commit()
    conn.close()

    purge_expired(30, db_path=path, cache_dir=None, now=NOW)

    assert _count(path, "digests") == 1


def test_the_search_index_forgets_a_deleted_message(tmp_path):
    path = _db(tmp_path)
    _message(path, "old", "2026-01-01T10:00:00+05:30", body="quarterly zebra migration")
    _message(path, "recent", "2026-12-11T10:00:00+05:30", body="weekly giraffe review")

    purge_expired(30, db_path=path, cache_dir=None, now=NOW)

    conn = get_connection(path)
    assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'zebra'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'giraffe'").fetchone()[0] == 1
    conn.close()


def test_a_dry_run_counts_and_deletes_nothing(tmp_path):
    path = _db(tmp_path)
    cache = tmp_path / "cache"
    cache.mkdir()
    old_file = cache / "k1.json"
    old_file.write_text("{}")
    os.utime(old_file, (NOW.timestamp() - 200 * 86400,) * 2)
    _message(path, "old", "2026-01-01T10:00:00+05:30")

    result = purge_expired(30, db_path=path, cache_dir=cache, now=NOW, dry_run=True)

    assert (result.messages, result.classifications, result.classification_points, result.cache_files) == (1, 1, 1, 1)
    assert result.dry_run and _count(path, "messages") == 1 and old_file.exists()


def test_old_cached_model_responses_go_and_recent_ones_stay(tmp_path):
    path = _db(tmp_path)
    cache = tmp_path / "cache"
    cache.mkdir()
    old_file, fresh_file, other = cache / "old.json", cache / "fresh.json", cache / "notes.txt"
    for f in (old_file, fresh_file, other):
        f.write_text("{}")
    os.utime(old_file, (NOW.timestamp() - 200 * 86400,) * 2)
    os.utime(other, (NOW.timestamp() - 200 * 86400,) * 2)
    os.utime(fresh_file, (NOW.timestamp() - 2 * 86400,) * 2)

    result = purge_expired(30, db_path=path, cache_dir=cache, now=NOW)

    assert result.cache_files == 1
    assert not old_file.exists() and fresh_file.exists() and other.exists()


def test_a_missing_cache_folder_is_not_an_error(tmp_path):
    path = _db(tmp_path)
    assert purge_expired(30, db_path=path, cache_dir=tmp_path / "nowhere", now=NOW).cache_files == 0


def test_running_it_twice_deletes_nothing_the_second_time(tmp_path):
    path = _db(tmp_path)
    _message(path, "old", "2026-01-01T10:00:00+05:30")
    purge_expired(30, db_path=path, cache_dir=None, now=NOW)

    assert purge_expired(30, db_path=path, cache_dir=None, now=NOW).messages == 0


def test_retention_is_off_unless_the_period_is_set_on_purpose():
    assert retention_days_from_env({}) is None
    assert retention_days_from_env({RETENTION_ENV: "  "}) is None
    assert retention_days_from_env({RETENTION_ENV: "90"}) == 90


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "1.5"])
def test_a_period_that_is_not_a_positive_whole_number_is_refused(bad):
    with pytest.raises(RetentionConfigError):
        retention_days_from_env({RETENTION_ENV: bad})


def test_purge_refuses_a_period_below_one_day(tmp_path):
    with pytest.raises(RetentionConfigError):
        purge_expired(0, db_path=_db(tmp_path), cache_dir=None, now=NOW)
