-- Videos for the owner's YouTube channel, and the connection to it. There is only ever one row in youtube_account.
CREATE TABLE IF NOT EXISTS youtube_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    client_encrypted TEXT NOT NULL DEFAULT '',
    client_shown TEXT NOT NULL DEFAULT '',
    addresses TEXT NOT NULL DEFAULT '',
    token_encrypted TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL DEFAULT '',
    channel_title TEXT NOT NULL DEFAULT '',
    connected_at TEXT,
    trouble TEXT NOT NULL DEFAULT '',
    pause_until TEXT,
    pause_why TEXT NOT NULL DEFAULT '',
    locked INTEGER NOT NULL DEFAULT 0,
    figures_note TEXT NOT NULL DEFAULT ''
);
-- One sign-in at Google that is under way. It belongs to the session that started it and is used once.
CREATE TABLE IF NOT EXISTS youtube_signins (
    state_hash TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    verifier_encrypted TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    file TEXT NOT NULL DEFAULT '',
    cover TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    place REAL NOT NULL DEFAULT 0,
    rev INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'scheduled', 'uploading', 'published', 'failed', 'rejected')),
    publish_at TEXT,
    note TEXT NOT NULL DEFAULT '',
    approved_by TEXT,
    started_at TEXT,
    session_encrypted TEXT NOT NULL DEFAULT '',
    all_sent INTEGER NOT NULL DEFAULT 0,
    tries INTEGER NOT NULL DEFAULT 0,
    next_try_at TEXT,
    youtube_id TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    privacy TEXT NOT NULL DEFAULT '',
    processed INTEGER NOT NULL DEFAULT 0,
    cover_sent INTEGER NOT NULL DEFAULT 0,
    views INTEGER,
    likes INTEGER,
    watched_pct REAL,
    looked_at TEXT,
    figures_at TEXT,
    file_deleted_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status, publish_at);
