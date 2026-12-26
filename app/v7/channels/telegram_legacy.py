"""Opt-in Legacy Telegram notification channel (disabled by default in Plane Alerts v7.0)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from html import escape
import logging

from telegram.error import BadRequest, ChatMigrated, Forbidden, InvalidToken, RetryAfter, TelegramError

from app.v7.alert_books import alert_books, read
from app.v7.channels.base import ChannelResult, FlightAlertPayload
from app.v7.channels.reach import Unreachable
from app.v7.db import V7Database, utc_now_iso, v7_db

logger = logging.getLogger(__name__)

TelegramSenderFn = Callable[[int, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TelegramTrouble:
    """What a failed Telegram call means for the next one."""

    again: bool  # the same message may work a moment later
    retry_after_s: float = 0.0
    unreachable: bool = False  # the person blocked the bot or deleted the chat


def telegram_trouble(exc: BaseException) -> TelegramTrouble:
    if isinstance(exc, RetryAfter):
        wait = exc.retry_after
        return TelegramTrouble(True, wait.total_seconds() if isinstance(wait, timedelta) else float(wait))
    if isinstance(exc, Forbidden) or (isinstance(exc, BadRequest) and "chat not found" in str(exc).lower()):
        return TelegramTrouble(False, unreachable=True)
    if isinstance(exc, (BadRequest, ChatMigrated, InvalidToken)):
        return TelegramTrouble(False)
    return TelegramTrouble(isinstance(exc, (TelegramError, OSError, TimeoutError)))


class LegacyTelegramChannel:
    """Delivers alerts to a linked Telegram account ONLY when explicitly opted in."""

    name = "telegram_legacy"

    def __init__(
        self,
        *,
        db: V7Database = v7_db,
        sender: TelegramSenderFn | None = None,
    ) -> None:
        self._db = db
        self._sender = sender

    def set_sender(self, sender: TelegramSenderFn | None) -> None:
        self._sender = sender

    def format_html(self, payload: FlightAlertPayload) -> str:
        lines = [f"<b>{escape(payload.title)}</b>", escape(payload.body)]
        meta: list[str] = []
        if payload.aircraft_type:
            meta.append(f"Type: <code>{escape(payload.aircraft_type)}</code>")
        if payload.cpa_km is not None:
            meta.append(f"CPA: {payload.cpa_km:.1f} km")
        if payload.altitude_ft is not None:
            meta.append(f"Alt: {payload.altitude_ft:,} ft")
        if payload.rarity_score is not None:
            meta.append(f"Rarity: {payload.rarity_score}/100")
        if meta:
            lines.append(" · ".join(meta))
        if payload.adsb_url:
            lines.append(f'<a href="{escape(payload.adsb_url, quote=True)}">Track live</a>')
        return "\n".join(lines)

    async def _default_send(self, chat_id: int, html_text: str) -> None:
        """Raises Unreachable when the message was not even tried."""
        from app.worker.notifications import send_telegram_text

        await send_telegram_text(chat_id, html_text)

    async def send_to_user(
        self,
        user_id: str,
        payload: FlightAlertPayload,
        *,
        target_subscription_id: str | None = None,
        skip: frozenset[str] = frozenset(),
    ) -> ChannelResult:
        res = ChannelResult(channel=self.name)
        link = await read(self._db, lambda reader: reader.fetch_one(
            "SELECT telegram_user_id, enabled FROM legacy_telegram_links WHERE user_id = ?", (user_id,)
        ))
        if not link or not bool(link.get("enabled")) or f"telegram:{link['telegram_user_id']}" in skip:
            res.skipped = True
            return res

        chat_id = int(link["telegram_user_id"])
        res.attempted = 1
        try:
            await (self._sender or self._default_send)(chat_id, self.format_html(payload))
        except Unreachable:
            res.failed, res.again, res.busy = 1, True, True
            return res
        except Exception as exc:
            trouble = telegram_trouble(exc)
            res.failed, res.again, res.retry_after_s = 1, trouble.again, trouble.retry_after_s
            error = f"{type(exc).__name__}: {exc}"[:240]
            logger.warning("telegram_channel_failed user=%s again=%s error=%s", user_id, trouble.again, type(exc).__name__)
            res.details.append({"telegram_user_id": chat_id, "status": "failed", "error": error})
            if trouble.unreachable:
                await self._disconnect(user_id, chat_id)
            return res
        res.delivered = 1
        res.served.append(f"telegram:{chat_id}")
        res.details.append({"telegram_user_id": chat_id, "status": "sent"})
        return res

    async def _disconnect(self, user_id: str, chat_id: int) -> None:
        """The person blocked the bot: show the link as off until they turn it on again."""
        now = utc_now_iso()
        entry = alert_books.add(self._db, lambda conn: conn.execute(
            "UPDATE legacy_telegram_links SET enabled = 0, updated_at = ? WHERE user_id = ? AND telegram_user_id = ?",
            (now, user_id, chat_id),
        ))
        await alert_books.wait(entry, 0.5)
        from app.v7.live_bridge import invalidate_live_v7_monitor_cache

        invalidate_live_v7_monitor_cache()


legacy_telegram_channel = LegacyTelegramChannel(db=v7_db)
