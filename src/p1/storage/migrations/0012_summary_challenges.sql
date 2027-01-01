-- Challenges to a posted summary, and the corrections they led to (see p1.challenge).

-- One row per message the challenge step has looked at, so no message is judged or answered twice.
CREATE TABLE IF NOT EXISTS summary_challenges (
    message_id          TEXT PRIMARY KEY,
    channel_id          TEXT NOT NULL,
    author_id           TEXT,
    posted_at           TEXT NOT NULL,
    summary_date        TEXT NOT NULL,
    summary_message_id  TEXT NOT NULL,
    reply_to_id         TEXT NOT NULL,   -- the thread the answer goes into
    outcome             TEXT NOT NULL,   -- pending | ignored | corrected | unchanged | explained | over_limit | failed
    reason              TEXT,            -- which case it was (see p1.challenge.decide)
    answer              TEXT,            -- what the agent replied, or is about to
    attempts            INTEGER NOT NULL DEFAULT 0,
    answered_at         TEXT,            -- set once the reply is posted
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

-- How a message is to be counted from now on, whatever the rules or the model first said. A NULL label means
-- "not part of any summary" (a challenge or a question put to the agent is not that person's update).
CREATE TABLE IF NOT EXISTS summary_corrections (
    message_id            TEXT PRIMARY KEY,
    label                 TEXT,
    challenge_message_id  TEXT NOT NULL,
    created_at            TEXT NOT NULL DEFAULT (datetime('now'))
);
