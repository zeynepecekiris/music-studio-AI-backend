-- 0012: real lyric timing + loudness levels per song, and per-song AI canvas videos (Pro). Additive only.
CREATE TABLE IF NOT EXISTS song_sync (
    song_id VARCHAR PRIMARY KEY REFERENCES songs(id) ON DELETE CASCADE,
    status VARCHAR(16) NOT NULL,               -- processing | ready | failed
    lines JSONB,                               -- [{"s": ms, "e": ms, "w": [["word", s, e], ...]}, ...]
    levels JSONB,                              -- {"fps": 12, "bands": ["0a3z...", ...]} low, mid, high
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

ALTER TABLE songs ADD COLUMN IF NOT EXISTS canvas_url VARCHAR;
ALTER TABLE songs ADD COLUMN IF NOT EXISTS canvas_poster_url VARCHAR;

-- One row per canvas video the server agreed to make; also the quota ledger
-- (failed ones don't count).
CREATE TABLE IF NOT EXISTS song_canvases (
    id VARCHAR PRIMARY KEY,
    song_id VARCHAR NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    user_id VARCHAR NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status VARCHAR(16) NOT NULL,               -- processing | ready | failed
    idea VARCHAR(200),
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_song_canvases_user_time ON song_canvases (user_id, created_at);
CREATE INDEX IF NOT EXISTS ix_song_canvases_song ON song_canvases (song_id, created_at);
