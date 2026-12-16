"""Opt-in Legacy Telegram notification channel (disabled by default in Plane Alerts v7.0)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from html import escape
import logging
from typing import Any

from app.config import settings
from app.v7.channels.base import ChannelResult, FlightAlertPayload
from app.v7.db import V7Database, v7_db

logger = logging.getLogger(__name__)

TelegramSenderFn = Callable[[int, str], Awaitable[None]]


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
        token = settings.telegram_bot_token.strip()
        if not token or token == "your_bot_token_from_botfather":
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
        from telegram import Bot
        from telegram.constants import ParseMode

        bot = Bot(token=token)
        await bot.send_message(chat_id=chat_id, text=html_text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    async def send_to_user(
        self,
        user_id: str,
        payload: FlightAlertPayload,
        *,
        target_subscription_id: str | None = None,
    ) -> ChannelResult:
        res = ChannelResult(channel=self.name)
        link = await self._db.afetch_one(
            "SELECT telegram_user_id, enabled FROM legacy_telegram_links WHERE user_id = ?",
            (user_id,),
        )
        if not link or not bool(link.get("enabled")):
            res.skipped = True
            return res

        chat_id = int(link["telegram_user_id"])
        res.attempted = 1
        html_text = self.format_html(payload)
        send_fn = self._sender or self._default_send
        try:
            await send_fn(chat_id, html_text)
            res.delivered = 1
            res.details.append({"telegram_user_id": chat_id, "status": "sent"})
        except Exception as exc:
            res.failed = 1
            err = f"{type(exc).__name__}: {exc}"[:240]
            logger.debug("Legacy Telegram delivery failed for user %s: %s", user_id, err)
            res.details.append({"telegram_user_id": chat_id, "status": "failed", "error": err})
        return res


legacy_telegram_channel = LegacyTelegramChannel(db=v7_db)
