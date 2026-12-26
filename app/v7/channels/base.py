"""Channel-agnostic alert payload & channel protocol for Plane Alerts v7.0."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(slots=True)
class FlightAlertPayload:
    """Normalized notification payload delivered across Web Push, Email, or Legacy Telegram."""

    title: str
    body: str
    kind: str = "flight_alert"  # flight_alert | daily_summary | test | broadcast
    callsign: str = ""
    icao_hex: str = ""
    aircraft_type: str = ""
    registration: str = ""
    category: str = ""
    state: str = ""
    confidence: str = ""
    eta_seconds: float | None = None
    cpa_km: float | None = None
    altitude_ft: int | None = None
    rarity_score: int | None = None
    rarity_reasons: list[str] = field(default_factory=list)
    url: str = "/"
    adsb_url: str = ""
    tag: str = ""
    urgency: str = "high"  # very-low | low | normal | high
    ttl_seconds: int = 90
    renotify: bool = False
    actions: list[dict[str, str]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_webpush_json(self) -> dict[str, Any]:
        import time as _time

        default_actions = self.actions or (
            [{"action": "view", "title": "View Flight"}]
            if self.kind == "flight_alert"
            else [{"action": "open", "title": "Open Plane Alerts"}]
        )
        return {
            "kind": self.kind,
            "title": self.title[:120],
            "body": self.body[:280],
            "url": self.url or "/",
            "tag": self.tag or (f"pa-{self.icao_hex}" if self.icao_hex else f"pa-{self.kind}"),
            "renotify": bool(self.renotify),
            "timestamp_ms": int(_time.time() * 1000),
            "icon": "/icons/icon-192.png",
            "badge": "/icons/badge-72.png",
            "actions": default_actions,
            "data": {
                "kind": self.kind,
                "url": self.url or "/",
                "adsb_url": self.adsb_url,
                "icao_hex": self.icao_hex,
                "callsign": self.callsign,
                "aircraft_type": self.aircraft_type,
                "cpa_km": self.cpa_km,
                "eta_seconds": self.eta_seconds,
                "altitude_ft": self.altitude_ft,
                "rarity_score": self.rarity_score,
                "rarity_reasons": self.rarity_reasons[:4],
                **self.extra,
            },
        }


@dataclass(slots=True)
class ChannelResult:
    channel: str
    attempted: int = 0
    delivered: int = 0
    expired: int = 0
    failed: int = 0
    skipped: bool = False
    details: list[dict[str, Any]] = field(default_factory=list)
    again: bool = False  # a failure that may be over in a moment
    busy: bool = False  # the service is out of reach or has a long line, so the pause does not grow
    retry_after_s: float = 0.0
    served: list[str] = field(default_factory=list)  # the devices or chats that have the message now

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "attempted": self.attempted,
            "delivered": self.delivered,
            "expired": self.expired,
            "failed": self.failed,
            "skipped": self.skipped,
            "details": self.details,
        }


class NotificationChannel(Protocol):
    name: str

    async def send_to_user(
        self,
        user_id: str,
        payload: FlightAlertPayload,
        *,
        target_subscription_id: str | None = None,
        skip: frozenset[str] = frozenset(),
    ) -> ChannelResult:
        """Send to every device of a user except those in `skip`, which already have the message."""
        ...
