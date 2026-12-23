-- Plane Alerts v8.5 Migration: one stored pass per alert
-- Version: 006
-- Additive: existing rows keep an empty notification_id and are not covered by the index.

ALTER TABLE spotted_passes ADD COLUMN notification_id TEXT NOT NULL DEFAULT '';

CREATE UNIQUE INDEX IF NOT EXISTS idx_spotted_passes_notification
    ON spotted_passes(user_id, notification_id) WHERE notification_id != '';
