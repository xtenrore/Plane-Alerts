-- Plane Alerts v7.0 Phase 2 Migration: VAPID Keys, Push Telemetry & Local Hoster Leaderboard
-- Version: 002

CREATE TABLE IF NOT EXISTS vapid_keys (
    id TEXT PRIMARY KEY,
    public_key_b64url TEXT NOT NULL,
    encrypted_private_pem TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT 'mailto:noreply@mail.xtenrore.com',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS push_delivery_logs (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
    subscription_id TEXT REFERENCES push_subscriptions(id) ON DELETE SET NULL,
    platform TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('sent', 'expired', 'failed')),
    http_status INTEGER,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_push_logs_user_time
    ON push_delivery_logs(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_push_logs_status_time
    ON push_delivery_logs(status, created_at DESC);

CREATE TABLE IF NOT EXISTS node_leaderboard_stats (
    node_id TEXT PRIMARY KEY REFERENCES linked_nodes(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    public_opt_in INTEGER NOT NULL DEFAULT 1,
    display_handle TEXT NOT NULL DEFAULT '',
    region_label TEXT NOT NULL DEFAULT '',
    receiver_type TEXT NOT NULL DEFAULT 'adsb',
    total_uptime_seconds INTEGER NOT NULL DEFAULT 0,
    current_streak_days INTEGER NOT NULL DEFAULT 0,
    total_aircraft_tracked INTEGER NOT NULL DEFAULT 0,
    total_passes_detected INTEGER NOT NULL DEFAULT 0,
    total_rare_passes INTEGER NOT NULL DEFAULT 0,
    total_alerts_delivered INTEGER NOT NULL DEFAULT 0,
    score INTEGER NOT NULL DEFAULT 0,
    last_heartbeat_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_leaderboard_public_rank
    ON node_leaderboard_stats(public_opt_in, score DESC, total_passes_detected DESC);
