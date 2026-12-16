"""Plane Alerts v7.0 pluggable notification channels (Web Push primary, Legacy Telegram opt-in)."""
from __future__ import annotations

from app.v7.channels.base import ChannelResult, FlightAlertPayload, NotificationChannel
from app.v7.channels.dispatcher import NotificationDispatcher, notification_dispatcher
from app.v7.channels.telegram_legacy import LegacyTelegramChannel
from app.v7.channels.webpush import (
    VapidKeyManager,
    WebPushChannel,
    decrypt_webpush_payload,
    encrypt_webpush_payload,
    vapid_manager,
    webpush_channel,
)

__all__ = [
    "ChannelResult",
    "FlightAlertPayload",
    "LegacyTelegramChannel",
    "NotificationChannel",
    "NotificationDispatcher",
    "VapidKeyManager",
    "WebPushChannel",
    "decrypt_webpush_payload",
    "encrypt_webpush_payload",
    "notification_dispatcher",
    "vapid_manager",
    "webpush_channel",
]
