-- Plane Alerts v7.9+ Onboarding Persistence, Setting Requests, Smart Location & Airframe Age Cache
-- Version: 004

ALTER TABLE users ADD COLUMN onboarding_state_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE users ADD COLUMN onboarding_completed_at TEXT;

ALTER TABLE user_profiles ADD COLUMN location_mode TEXT NOT NULL DEFAULT 'fixed';
ALTER TABLE user_profiles ADD COLUMN location_interval_minutes INTEGER NOT NULL DEFAULT 5;
ALTER TABLE user_profiles ADD COLUMN smart_anchor_lat REAL;
ALTER TABLE user_profiles ADD COLUMN smart_anchor_lon REAL;
ALTER TABLE user_profiles ADD COLUMN last_gps_at TEXT;

CREATE TABLE IF NOT EXISTS setting_requests (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    context_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'submitted' CHECK(status IN ('submitted', 'triaged', 'planned', 'shipped', 'declined')),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_setting_requests_user ON setting_requests(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS airframe_metadata (
    icao_hex TEXT PRIMARY KEY,
    registration TEXT NOT NULL DEFAULT '',
    aircraft_type TEXT NOT NULL DEFAULT '',
    operator_icao TEXT NOT NULL DEFAULT '',
    manufacturer TEXT NOT NULL DEFAULT '',
    built_year INTEGER,
    first_flight_date TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'local',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_airframe_metadata_type ON airframe_metadata(aircraft_type, built_year);
