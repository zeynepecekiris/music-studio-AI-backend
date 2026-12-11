-- 0011: server-side song credits (free song + plan quotas) and product analytics. Additive only.
-- Every existing account gets the free song automatically: it is "unused" until
-- a 'free' row exists in song_generations for that user.
CREATE TABLE IF NOT EXISTS song_generations (
    id VARCHAR PRIMARY KEY,
    user_id VARCHAR NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind VARCHAR(8) NOT NULL,                  -- free | pro
    plan VARCHAR(16),                          -- weekly | monthly
    duration INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_song_generations_user_time ON song_generations (user_id, created_at);
-- At most one free song per account, enforced by the database
CREATE UNIQUE INDEX IF NOT EXISTS ux_song_generations_free ON song_generations (user_id) WHERE kind = 'free';

CREATE TABLE IF NOT EXISTS analytics_events (
    id VARCHAR PRIMARY KEY,
    user_id VARCHAR REFERENCES users(id) ON DELETE CASCADE,
    name VARCHAR(48) NOT NULL,
    props JSON,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_analytics_events_name_time ON analytics_events (name, created_at);
CREATE INDEX IF NOT EXISTS ix_analytics_events_user ON analytics_events (user_id);
