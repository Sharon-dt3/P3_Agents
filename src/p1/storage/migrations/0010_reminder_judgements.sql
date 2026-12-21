-- 0010_reminder_judgements.sql
-- The Worklog reminder agent's own record of what it judged about one person's day (observe-only to begin with).
-- Written only by that agent (worklog.reminder_agent.store). A person is a key, a short hash of their name, never the name itself.

CREATE TABLE IF NOT EXISTS reminder_judgements (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id        TEXT NOT NULL,
    person_key        TEXT NOT NULL,
    day               TEXT NOT NULL,                 -- the local date the judgement is about
    judged_at         TEXT NOT NULL,                 -- UTC, ISO 8601
    recorded_minutes  INTEGER NOT NULL,              -- computed in code
    expected_minutes  INTEGER NOT NULL,              -- computed in code
    action            TEXT NOT NULL,                 -- none | wait | remind
    urgency           TEXT NOT NULL,
    wording           TEXT NOT NULL DEFAULT '',      -- the draft, with {person} where a name goes
    evidence          TEXT NOT NULL DEFAULT '[]',    -- JSON [{fact_id, quote}], checked in code
    confidence        REAL,
    why               TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',      -- what the checks in code changed, if anything
    model             TEXT,
    prompt_version    TEXT,
    prompt_tokens     INTEGER,
    completion_tokens INTEGER,
    cache_hit         INTEGER NOT NULL DEFAULT 0,
    UNIQUE (project_id, person_key, day)
);
CREATE INDEX IF NOT EXISTS idx_reminder_judgements_day ON reminder_judgements (project_id, day);
