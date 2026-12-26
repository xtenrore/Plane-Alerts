-- Accounts at scale: the share of the daily emails that is kept for codes, and indexes for every look-up and clean-up.

-- Emails of today that were not codes, and until when a sender takes no more ("" = it does).
ALTER TABLE email_providers ADD COLUMN extras_today INTEGER NOT NULL DEFAULT 0;
ALTER TABLE email_providers ADD COLUMN paused_until TEXT NOT NULL DEFAULT '';

-- Old rows are cleared in small steps.
CREATE INDEX IF NOT EXISTS idx_sessions_revoked ON sessions(revoked_at) WHERE revoked_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_email_logs_time ON email_delivery_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_linked_nodes_unclaimed ON linked_nodes(created_at) WHERE user_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_users_unconfirmed ON users(updated_at) WHERE is_verified = 0;

-- Without these, removing one user, place, station or device reads whole tables while nobody else can save.
CREATE INDEX IF NOT EXISTS idx_spotted_passes_profile ON spotted_passes(profile_id) WHERE profile_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_spotted_passes_node ON spotted_passes(node_id) WHERE node_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON audit_logs(actor_user_id) WHERE actor_user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_email_logs_user ON email_delivery_logs(user_id) WHERE user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_push_logs_subscription ON push_delivery_logs(subscription_id) WHERE subscription_id IS NOT NULL;

-- One aircraft: seen anywhere (public page) and seen by one person (rarity, aircraft page).
CREATE INDEX IF NOT EXISTS idx_spotted_passes_hex ON spotted_passes(UPPER(icao_hex), spotted_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_spotted_passes_user_hex ON spotted_passes(user_id, UPPER(icao_hex), spotted_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_spotted_passes_time ON spotted_passes(spotted_at_utc);

-- A copy of every summary email was kept that nothing ever read. The summary itself stays.
UPDATE daily_summaries SET html_body = '' WHERE html_body != '';
