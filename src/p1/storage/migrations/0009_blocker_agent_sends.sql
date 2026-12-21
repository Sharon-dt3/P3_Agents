-- 0009_blocker_agent_sends.sql
--
-- Where the blocker agent (p1.blocker_agent) acts on its own judgement, it writes down here that it did, on the look
-- that led to it: when it sent, to whom (a member id) and the proposal that carries the audit trail. A look that was not
-- acted on keeps these empty. Purely additive: existing rows and readers are unaffected.
ALTER TABLE blocker_judgements ADD COLUMN sent_at TEXT;
ALTER TABLE blocker_judgements ADD COLUMN sent_to TEXT;
ALTER TABLE blocker_judgements ADD COLUMN proposal_id TEXT;
