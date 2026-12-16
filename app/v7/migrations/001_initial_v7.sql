-- Plane Alerts v7.0 Initial Relational Schema (SQLite WAL, SSD-Only)
-- Version: 001

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('owner', 'admin', 'user')),
    is_verified INTEGER NOT NULL DEFAULT 0,
    is_suspended INTEGER NOT NULL DEFAULT 0,
    suspended_reason TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'UTC',
    max_profiles_override INTEGER,
    max_push_devices_override INTEGER,
    max_nodes_override INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
CREATE INDEX IF NOT EXISTS idx_users_verified ON users(is_verified, is_suspended);
CREATE INDEX IF NOT EXISTS idx_users_last_login ON users(last_login_at);

CREATE TABLE IF NOT EXISTS email_verifications (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    email TEXT NOT NULL COLLATE NOCASE,
    purpose TEXT NOT NULL CHECK(purpose IN ('signup', 'password_reset', 'email_change')),
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_verifications_user_purpose
    ON email_verifications(user_id, purpose, consumed_at);
CREATE INDEX IF NOT EXISTS idx_email_verifications_expires
    ON email_verifications(expires_at);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    csrf_token_hash TEXT NOT NULL,
    ip_address TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    device_label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, revoked_at);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS invite_codes (
    id TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL UNIQUE,
    code_prefix TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    max_uses INTEGER NOT NULL DEFAULT 1,
    used_count INTEGER NOT NULL DEFAULT 0,
    created_by_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    expires_at TEXT,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invite_codes_active
    ON invite_codes(revoked_at, expires_at);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_label TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT 'desktop' CHECK(platform IN ('ios_pwa', 'android', 'desktop', 'other')),
    browser TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_push_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_push_subs_user ON push_subscriptions(user_id, is_active);
CREATE INDEX IF NOT EXISTS idx_push_subs_platform ON push_subscriptions(platform, is_active);

CREATE TABLE IF NOT EXISTS linked_nodes (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
    node_name TEXT NOT NULL,
    pairing_code_hash TEXT,
    pairing_expires_at TEXT,
    node_token_hash TEXT UNIQUE,
    lan_url TEXT NOT NULL DEFAULT '',
    exposure_mode TEXT NOT NULL DEFAULT 'lan_only' CHECK(exposure_mode IN ('lan_only', 'lan_plus_cloud')),
    app_version TEXT NOT NULL DEFAULT '',
    is_online INTEGER NOT NULL DEFAULT 0,
    last_heartbeat_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_linked_nodes_user ON linked_nodes(user_id, is_online);

CREATE TABLE IF NOT EXISTS user_profiles (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    latitude REAL,
    longitude REAL,
    radius_km REAL NOT NULL DEFAULT 15.0,
    min_alt_ft INTEGER,
    max_alt_ft INTEGER,
    min_elevation_deg REAL,
    filter_json TEXT NOT NULL DEFAULT '{}',
    rules_json TEXT NOT NULL DEFAULT '{}',
    notifications_enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_profiles_user ON user_profiles(user_id, is_active);

CREATE TABLE IF NOT EXISTS user_rarity_settings (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    preset TEXT NOT NULL DEFAULT 'rare_and_first_time'
        CHECK(preset IN ('ultra_rare', 'military_heavy', 'rare_and_first_time', 'custom')),
    min_rarity_score INTEGER NOT NULL DEFAULT 60 CHECK(min_rarity_score BETWEEN 0 AND 100),
    categories_json TEXT NOT NULL DEFAULT '["Military","Government","Cargo","Large Airliners","Experimental"]',
    always_rare_types_json TEXT NOT NULL DEFAULT '[]',
    always_rare_prefixes_json TEXT NOT NULL DEFAULT '[]',
    ignore_types_json TEXT NOT NULL DEFAULT '[]',
    novelty_window_days INTEGER NOT NULL DEFAULT 30,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_summary_settings (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL DEFAULT 0,
    send_local_time TEXT NOT NULL DEFAULT '08:00',
    timezone TEXT NOT NULL DEFAULT 'UTC',
    deliver_push INTEGER NOT NULL DEFAULT 1,
    deliver_email INTEGER NOT NULL DEFAULT 1,
    max_planes INTEGER NOT NULL DEFAULT 8,
    include_ai_narrative INTEGER NOT NULL DEFAULT 1,
    last_sent_local_date TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_daily_summary_enabled
    ON daily_summary_settings(enabled, send_local_time);

CREATE TABLE IF NOT EXISTS spotted_passes (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    profile_id TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
    node_id TEXT REFERENCES linked_nodes(id) ON DELETE SET NULL,
    icao_hex TEXT NOT NULL,
    callsign TEXT NOT NULL DEFAULT '',
    registration TEXT NOT NULL DEFAULT '',
    aircraft_type TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    is_military INTEGER NOT NULL DEFAULT 0,
    is_gov INTEGER NOT NULL DEFAULT 0,
    cpa_km REAL,
    min_alt_ft INTEGER,
    max_elevation_deg REAL,
    rarity_score INTEGER NOT NULL DEFAULT 0,
    rarity_reasons_json TEXT NOT NULL DEFAULT '[]',
    spotted_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_spotted_passes_user_time
    ON spotted_passes(user_id, spotted_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_spotted_passes_rarity
    ON spotted_passes(user_id, rarity_score DESC, spotted_at_utc DESC);

CREATE TABLE IF NOT EXISTS daily_summaries (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    plane_count INTEGER NOT NULL DEFAULT 0,
    top_planes_json TEXT NOT NULL DEFAULT '[]',
    ai_narrative TEXT NOT NULL DEFAULT '',
    html_body TEXT NOT NULL DEFAULT '',
    push_status TEXT NOT NULL DEFAULT 'skipped',
    email_status TEXT NOT NULL DEFAULT 'skipped',
    email_provider_used TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(user_id, local_date)
);

CREATE INDEX IF NOT EXISTS idx_daily_summaries_date
    ON daily_summaries(local_date DESC, created_at DESC);

CREATE TABLE IF NOT EXISTS email_providers (
    id TEXT PRIMARY KEY,
    owner_user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    provider_type TEXT NOT NULL
        CHECK(provider_type IN ('local_smtp', 'resend', 'custom_smtp', 'brevo', 'cloudflare_worker')),
    priority INTEGER NOT NULL DEFAULT 10,
    enabled INTEGER NOT NULL DEFAULT 1,
    from_email TEXT NOT NULL DEFAULT '',
    from_name TEXT NOT NULL DEFAULT 'Plane Alerts',
    config_json TEXT NOT NULL DEFAULT '{}',
    encrypted_secrets TEXT NOT NULL DEFAULT '',
    daily_limit INTEGER NOT NULL DEFAULT 0,
    sent_today INTEGER NOT NULL DEFAULT 0,
    sent_today_date TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_success_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_providers_owner
    ON email_providers(owner_user_id, enabled, priority);

CREATE TABLE IF NOT EXISTS email_delivery_logs (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    recipient_email TEXT NOT NULL,
    purpose TEXT NOT NULL,
    subject TEXT NOT NULL,
    provider_id TEXT,
    provider_type TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('queued', 'sent', 'failed', 'bounced')),
    error_message TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_email_logs_status_time
    ON email_delivery_logs(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_email_logs_recipient
    ON email_delivery_logs(recipient_email, created_at DESC);

CREATE TABLE IF NOT EXISTS legacy_telegram_links (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    telegram_user_id INTEGER NOT NULL UNIQUE,
    telegram_username TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 0,
    linked_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_by_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id TEXT PRIMARY KEY,
    actor_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    actor_label TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_id TEXT NOT NULL DEFAULT '',
    ip_address TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON audit_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON audit_logs(action, created_at DESC);
