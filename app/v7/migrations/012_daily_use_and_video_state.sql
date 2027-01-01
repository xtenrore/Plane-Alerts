-- When somebody last used the site. The sessions alone forget it as soon as one is deleted.
ALTER TABLE users ADD COLUMN last_seen_at TEXT;
UPDATE users SET last_seen_at = (SELECT MAX(last_seen_at) FROM sessions WHERE sessions.user_id = users.id);
-- The right to change a published video, and how many people follow the channel.
ALTER TABLE youtube_account ADD COLUMN can_manage INTEGER NOT NULL DEFAULT 0;
ALTER TABLE youtube_account ADD COLUMN subscribers INTEGER;
ALTER TABLE youtube_account ADD COLUMN subscribers_at TEXT;
-- The owner made this one private here, and why one was rejected.
ALTER TABLE videos ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;
ALTER TABLE videos ADD COLUMN reject_reason TEXT NOT NULL DEFAULT '';
