-- Keys of other services that a person brings along. They are only ever used for that person.
CREATE TABLE IF NOT EXISTS own_keys (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    service TEXT NOT NULL,
    secret_encrypted TEXT NOT NULL,
    shown TEXT NOT NULL DEFAULT '',
    every_s INTEGER NOT NULL DEFAULT 0,
    a_day INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    used_day TEXT NOT NULL DEFAULT '',
    used INTEGER NOT NULL DEFAULT 0,
    last_ok_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (user_id, service)
);
CREATE INDEX IF NOT EXISTS idx_own_keys_on ON own_keys(enabled) WHERE enabled = 1;
