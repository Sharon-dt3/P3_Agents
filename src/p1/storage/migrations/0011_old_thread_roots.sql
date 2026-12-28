-- A channel with history_start never stores root messages posted before that date, but people keep replying to
-- last week's threads, and Graph only returns a reply through its root. This table keeps only the ids of those
-- skipped roots (no text, author or label), so their new replies are still fetched. See p1.ingestion.sync.
CREATE TABLE IF NOT EXISTS old_thread_roots (
    message_id      TEXT PRIMARY KEY,
    channel_id      TEXT NOT NULL,
    posted_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_old_thread_roots_channel ON old_thread_roots(channel_id);
