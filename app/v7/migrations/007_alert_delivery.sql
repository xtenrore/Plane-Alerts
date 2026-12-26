-- When the alert for a pass reached a device. After a crash this tells that it must not be sent again.
ALTER TABLE spotted_passes ADD COLUMN notified_at TEXT;

-- Until 8.7 five errors in a row switched a device off for good, also when our own connection was down.
-- Only "this subscription is gone" (404, 410) may do that, so the other devices are switched on again, once.
UPDATE push_subscriptions SET is_active = 1, fail_count = 0
WHERE is_active = 0 AND fail_count >= 5 AND last_error != ''
  AND last_error NOT LIKE 'HTTP 404%' AND last_error NOT LIKE 'HTTP 410%';
