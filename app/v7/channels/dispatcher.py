"""Channel-agnostic notification dispatcher (Web Push primary + opt-in Legacy Telegram)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.v7.channels.base import ChannelResult, FlightAlertPayload, NotificationChannel
from app.v7.channels.telegram_legacy import legacy_telegram_channel
from app.v7.channels.webpush import webpush_channel

logger = logging.getLogger(__name__)


class NotificationDispatcher:
    """Fans out a FlightAlertPayload across all registered channels concurrently."""

    def __init__(self, channels: list[NotificationChannel] | None = None) -> None:
        self._channels: list[NotificationChannel] = list(
            channels if channels is not None else [webpush_channel, legacy_telegram_channel]
        )

    @property
    def channels(self) -> list[NotificationChannel]:
        return list(self._channels)

    async def dispatch_to_user(
        self,
        user_id: str,
        payload: FlightAlertPayload,
        *,
        only_channels: set[str] | None = None,
        target_subscription_id: str | None = None,
        skip: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        selected = [
            ch for ch in self._channels
            if only_channels is None or ch.name in only_channels
        ]
        options: dict[str, Any] = {"skip": skip} if skip else {}
        answers = await asyncio.gather(
            *(
                ch.send_to_user(user_id, payload, target_subscription_id=target_subscription_id, **options)
                for ch in selected
            ),
            return_exceptions=True,
        )
        results: list[ChannelResult] = []
        for channel, answer in zip(selected, answers):
            if isinstance(answer, BaseException):
                # Trouble in one channel must not hide what another one delivered.
                logger.error("notification_channel_failed channel=%s user=%s", channel.name, user_id, exc_info=answer)
                answer = ChannelResult(channel=channel.name, failed=1, again=True)
            results.append(answer)
        total_delivered = sum(r.delivered for r in results)
        return {
            "ok": total_delivered > 0,
            "user_id": user_id,
            "total_delivered": total_delivered,
            "total_failed": sum(r.failed for r in results),
            "total_expired": sum(r.expired for r in results),
            "channels": {r.channel: r.to_dict() for r in results},
            "again": any(getattr(r, "again", False) for r in results),
            "busy": any(getattr(r, "busy", False) for r in results),
            "retry_after_s": max((getattr(r, "retry_after_s", 0.0) for r in results), default=0.0),
            "served": [device for r in results for device in getattr(r, "served", ())],
        }


notification_dispatcher = NotificationDispatcher()
