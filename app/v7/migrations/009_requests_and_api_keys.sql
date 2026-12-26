-- What people ask the owner for, and keys for the public API that belong to an account.

CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('feature', 'api_limit')),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    want_minute INTEGER,
    want_day INTEGER,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'approved', 'declined')),
    answer TEXT NOT NULL DEFAULT '',
    granted_minute INTEGER,
    granted_day INTEGER,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    -- The owner: when it was announced (NULL = not yet), from when the reminders count, and how many went out.
    owner_told_at TEXT,
    waiting_since TEXT NOT NULL,
    reminders INTEGER NOT NULL DEFAULT 0,
    -- The user: the last decision they were told, and tries that failed since.
    told TEXT NOT NULL DEFAULT '',
    tell_tries INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_requests_user ON requests(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_requests_open ON requests(waiting_since) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_requests_decided ON requests(decided_at) WHERE decided_at IS NOT NULL;

INSERT OR IGNORE INTO requests (id, user_id, kind, title, description, created_at, waiting_since)
    SELECT id, user_id, 'feature', title, description, created_at, created_at FROM setting_requests WHERE status IN ('submitted', 'triaged');

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    shown TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);

-- Only accounts with more than the usual limits have a row here.
CREATE TABLE IF NOT EXISTS api_limits (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    per_minute INTEGER NOT NULL,
    per_day INTEGER NOT NULL,
    request_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_use (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    used INTEGER NOT NULL,
    PRIMARY KEY (user_id, day)
);
CREATE INDEX IF NOT EXISTS idx_api_use_day ON api_use(day);
