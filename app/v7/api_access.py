"""Keys for the public API. They belong to an account, and all keys of one account share its limits.

Without a key everything stays as it is: a limit for each internet address, see ``public_api_v1``.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import math
import secrets
import time
from typing import Any

from app.v7.db import OneConnection, utc_now_iso, v7_db
from app.v7.security import sha256_hex

logger = logging.getLogger(__name__)

USUAL_MINUTE, USUAL_DAY = 120, 5000
MOST_MINUTE, MOST_DAY = 600, 100_000
MOST_KEYS = 3
_PREFIX = "pa_live_"
_BELIEVED_S = 30.0  # a deleted key and a new limit count after this long at the latest, here at once
_MOST_REMEMBERED = 20_000


@dataclass(slots=True)
class Account:
    user_id: str
    per_minute: int
    per_day: int
    day: str
    used: int = 0
    saved: int = 0
    recent: deque[float] = field(default_factory=deque)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class ApiAccess:
    """Who a key belongs to and how much of the limits is left. Counting never waits for the database."""

    def __init__(self) -> None:
        self._keys: dict[str, tuple[float, str | None]] = {}
        self._accounts: dict[str, Account] = {}
        self._used_keys: dict[str, str] = {}

    def forget(self, user_id: str | None = None) -> None:
        """After a change of keys, limits or the account itself."""
        for key in [key for key, (_, owner) in self._keys.items() if user_id is None or owner in (user_id, None)]:
            del self._keys[key]

    async def account_of(self, key: str) -> Account | None:
        """None: there is no such key, or its account is closed."""
        hashed, now = sha256_hex(key), time.monotonic()
        known = self._keys.get(hashed)
        if known is None or now - known[0] > _BELIEVED_S:
            row = await v7_db.afetch_one(
                """
                SELECT k.user_id, COALESCE(l.per_minute, ?) AS per_minute, COALESCE(l.per_day, ?) AS per_day,
                       COALESCE((SELECT used FROM api_use WHERE user_id = k.user_id AND day = ?), 0) AS used
                FROM api_keys k JOIN users u ON u.id = k.user_id LEFT JOIN api_limits l ON l.user_id = k.user_id
                WHERE k.key_hash = ? AND u.is_suspended = 0
                """,
                (USUAL_MINUTE, USUAL_DAY, _today(), hashed),
            )
            if len(self._keys) >= _MOST_REMEMBERED:
                self._keys.clear()
            self._keys[hashed] = known = now, str(row["user_id"]) if row else None
            if row:
                account = self._accounts.get(known[1])
                if account is None:
                    account = self._accounts[known[1]] = Account(known[1], 0, 0, _today(), int(row["used"]), int(row["used"]))
                account.per_minute, account.per_day = int(row["per_minute"]), int(row["per_day"])
        if known[1] is None:
            return None
        self._used_keys[hashed] = utc_now_iso()
        return self._accounts[known[1]]

    def take(self, account: Account, *, heavy: bool = False, now: float | None = None) -> dict[str, Any]:
        """Count one request. Higher limits are not meant for heavy work, so that costs as much more as the limit is higher."""
        now = time.time() if now is None else now
        cost = max(1, math.ceil(account.per_minute / USUAL_MINUTE), math.ceil(account.per_day / USUAL_DAY)) if heavy else 1
        if account.day != _today():
            account.day, account.used, account.saved = _today(), 0, 0
        while account.recent and account.recent[0] <= now - 60.0:
            account.recent.popleft()
        reason, wait_s = "ok", 0
        if len(account.recent) + cost > account.per_minute:
            due = len(account.recent) + cost - account.per_minute - 1
            reason, wait_s = "minute_limit_exceeded", max(1, math.ceil(account.recent[min(due, len(account.recent) - 1)] + 60.0 - now)) if account.recent else 60
        elif account.used + cost > account.per_day:
            reason, wait_s = "daily_limit_exceeded", max(1, 86400 - int(now % 86400))
        else:
            account.recent.extend([now] * cost)
            account.used += cost
        return {
            "allowed": not wait_s, "retry_after": wait_s, "reason": reason,
            "limit_minute": account.per_minute, "remaining_minute": max(0, account.per_minute - len(account.recent)),
            "limit_day": account.per_day, "remaining_day": max(0, account.per_day - account.used),
            "reset_epoch": int(now + (wait_s or 60)),
        }

    def used_today(self, user_id: str) -> int | None:
        account = self._accounts.get(user_id)
        return None if account is None else account.used if account.day == _today() else 0

    async def save(self) -> None:
        """Called every minute, so a restart does not give everybody a new day."""
        changed = [(a, a.day, a.used) for a in self._accounts.values() if a.used != a.saved]
        used_keys, self._used_keys = self._used_keys, {}
        if not changed and not used_keys:
            return

        def write(books: OneConnection) -> None:
            for account, day, used in changed:
                # The account may have been deleted meanwhile.
                books.execute(
                    "INSERT INTO api_use (user_id, day, used) SELECT id, ?, ? FROM users WHERE id = ? "
                    "ON CONFLICT(user_id, day) DO UPDATE SET used = excluded.used",
                    (day, used, account.user_id),
                )
            for hashed, at in used_keys.items():
                books.execute("UPDATE api_keys SET last_used_at = ? WHERE key_hash = ?", (at, hashed))

        await v7_db.awrite(write)
        for account, day, used in changed:
            if account.day == day:
                account.saved = used
        for user_id in [a.user_id for a in self._accounts.values() if a.day != _today() and a.used == a.saved]:
            del self._accounts[user_id]
            self.forget(user_id)


api_access = ApiAccess()


def new_key() -> tuple[str, str, str]:
    """The key, its hash, and the part that may be shown later."""
    key = _PREFIX + secrets.token_urlsafe(32)
    return key, sha256_hex(key), f"{key[:len(_PREFIX) + 4]}…{key[-4:]}"


def key_in(authorization: str) -> str | None:
    """The key of an ``Authorization: Bearer`` header. Something else in there is not for us."""
    kind, _, key = authorization.strip().partition(" ")
    key = key.strip()
    return key if kind.lower() == "bearer" and key.startswith(_PREFIX) and len(key) <= 128 else None
