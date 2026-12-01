-- Reviews without an evidence fingerprint cannot authorize a new block.
ALTER TABLE twitch_moderation_incidents ADD COLUMN evidence_digest TEXT;
