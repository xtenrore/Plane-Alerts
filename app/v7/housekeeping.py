"""Clears rows of the accounts database that nobody needs any more, a few at a time.

What people collected (spotted passes, summaries, places) is never touched.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging

from app.v7.db import V7Database, v7_db

logger = logging.getLogger(__name__)

_FIRST_AFTER_S = 300.0
_EVERY_S = 6 * 3600.0
_BATCH = 200

# Table, which rows may go, and for how many days they are kept. Every rule has an index.
_OLD = (
    ("sessions", "expires_at < ?", 30),
    ("sessions", "revoked_at < ?", 30),
    ("email_verifications", "expires_at < ?", 7),
    ("email_delivery_logs", "created_at < ?", 90),
    ("audit_logs", "action IN ('login_success', 'login_failed', 'logout') AND created_at < ?", 90),
    ("audit_logs", "created_at < ?", 365),
    ("requests", "decided_at < ?", 14),
    ("api_use", "day < ?", 7),
    ("linked_nodes", "user_id IS NULL AND created_at < ?", 1),
    ("users", "is_verified = 0 AND updated_at < ? AND last_login_at IS NULL AND is_suspended = 0 AND role = 'user'", 7),
)


async def tidy_accounts(db: V7Database = v7_db, now: datetime | None = None) -> dict[str, int]:
    """Remove what is old. After every step everybody else gets a turn."""
    now = now or datetime.now(timezone.utc)
    removed: dict[str, int] = {}
    for table, rule, days in _OLD:
        sql = f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {rule} LIMIT {_BATCH})"
        before = (now - timedelta(days=days)).isoformat()
        while count := await db.aexecute(sql, (before,)):
            removed[table] = removed.get(table, 0) + count
            await asyncio.sleep(0.05)
    return removed


async def accounts_housekeeping_loop() -> None:
    await asyncio.sleep(_FIRST_AFTER_S)
    while True:
        try:
            removed = await tidy_accounts()
            if removed:
                logger.info("accounts_tidied %s", " ".join(f"{table}={count}" for table, count in removed.items()))
        except Exception as exc:
            logger.warning("accounts_tidy_failed error=%s", exc)
        await asyncio.sleep(_EVERY_S)
