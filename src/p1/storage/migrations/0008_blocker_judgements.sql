-- 0008_blocker_judgements.sql
--
-- What the observe-only blocker agent (p1.blocker_agent) made of each open blocker, one row per look.
-- It is a record of what the agent WOULD do: nothing reads it to send anything, and the agent that
-- writes it has no way to post. DEB reads it, read-only, to set its judgement beside the fixed
-- rules' (the nudge and escalation jobs are unchanged).
--
-- Purely additive: no existing table is touched. Evidence is stored checked (each quote was found
-- in the message it cites), never as the model gave it.
CREATE TABLE IF NOT EXISTS blocker_judgements (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id        TEXT NOT NULL REFERENCES channels(id),
    message_id        TEXT NOT NULL REFERENCES messages(id),    -- the blocker that was judged
    judged_at         TEXT NOT NULL,                             -- UTC, ISO 8601
    later_seen        INTEGER NOT NULL,                          -- later messages the model was shown
    status            TEXT NOT NULL,                             -- open | answered | not_a_blocker | unclear
    answered_by       TEXT,                                      -- message id, only when status = answered
    action            TEXT NOT NULL,                             -- none | wait | nudge | escalate
    who_member_id     TEXT,                                      -- who the nudge or escalation would go to
    urgency           TEXT NOT NULL,                             -- low | normal | high
    wording           TEXT NOT NULL DEFAULT '',                  -- the draft, with {person} where a name goes
    evidence          TEXT NOT NULL DEFAULT '[]',                -- JSON [{message_id, quote}], checked in code
    confidence        REAL,
    why               TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',                  -- what the checks in code changed, if anything
    model             TEXT,
    prompt_version    TEXT,
    prompt_tokens     INTEGER,
    completion_tokens INTEGER,
    cache_hit         INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_blocker_judgements_blocker ON blocker_judgements(channel_id, message_id, id);
CREATE INDEX IF NOT EXISTS idx_blocker_judgements_judged_at ON blocker_judgements(judged_at);
