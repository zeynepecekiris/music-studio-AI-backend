-- 0013: a message can carry a feed item (post | story | activity). Additive only.
-- Songs keep using messages.song_id. No foreign key: the item may be deleted
-- later and the message then shows that it is gone.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS shared_type VARCHAR(16);
ALTER TABLE messages ADD COLUMN IF NOT EXISTS shared_id VARCHAR;
