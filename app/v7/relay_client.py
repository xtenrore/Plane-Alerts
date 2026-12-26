"""Zero-port-forwarding outbound WebSocket Relay Client for community self-hosted nodes."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from typing import Any

import websockets

from app.config import settings
from app.version import VERSION
from app.worker.monitor import get_cycle_stats

logger = logging.getLogger(__name__)


def detect_lan_ip() -> str:
    """Detect the primary non-loopback LAN IPv4 address for 0.0.0.0 display & setup links."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = str(sock.getsockname()[0])
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        if host_ip and not host_ip.startswith("127."):
            return host_ip
    except OSError:
        pass
    return "127.0.0.1"


_CLOUD = "https://planealerts-api.xtenrore.com"


def cloud_http_to_relay_ws_url(cloud_url: str) -> str:
    base = str(cloud_url or _CLOUD).strip().rstrip("/")
    if base.lower() == "https://planealerts.xtenrore.com":
        base = _CLOUD  # the website and the server have had addresses of their own since 9.2
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    elif base.startswith(("wss://", "ws://")):
        ws_base = base
    else:
        ws_base = "wss://" + base
    if ws_base.endswith("/api/v7/relay/connect"):
        return ws_base
    return f"{ws_base}/api/v7/relay/connect"


class CommunityRelayClient:
    """Persistent outbound WSS client linking a home LAN node to planealerts.xtenrore.com."""

    def __init__(self, *, heartbeat_interval_s: float = 60.0) -> None:
        self._heartbeat_interval_s = max(5.0, float(heartbeat_interval_s))
        self._ws: Any = None
        self._connected = False
        self._started_at = time.monotonic()
        self._last_score = 0
        self._last_error = ""
        self._pending_passes = 0
        self._pending_rare = 0
        self._pending_tracked = 0
        self._last_hb_ts = time.monotonic()

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_score(self) -> int:
        return self._last_score

    def record_local_telemetry(self, *, aircraft_tracked: int = 0, passes: int = 0, rare_passes: int = 0) -> None:
        self._pending_tracked += max(0, int(aircraft_tracked))
        self._pending_passes += max(0, int(passes))
        self._pending_rare += max(0, int(rare_passes))

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.is_configured(),
            "connected": self._connected,
            "cloud_url": self._cloud_url(),
            "last_score": self._last_score,
            "last_error": self._last_error,
        }

    def _node_token(self) -> str:
        return os.getenv("V7_NODE_TOKEN", "").strip() or settings.v7_node_token.strip()

    def _cloud_url(self) -> str:
        return os.getenv("V7_CLOUD_URL", "").strip() or settings.v7_cloud_url.strip() or _CLOUD

    def is_configured(self) -> bool:
        mode = (os.getenv("V7_EXPOSURE_MODE", "").strip() or settings.v7_exposure_mode.strip() or "lan_only").lower()
        return bool(self._node_token()) and mode in {"lan_plus_cloud", "cloud_relay"}

    async def forward_flight_alert(self, payload: dict[str, Any]) -> bool:
        ws = self._ws
        if not self._connected or ws is None:
            return False
        try:
            await ws.send(json.dumps({"type": "flight_alert", "payload": payload}))
            return True
        except Exception as exc:
            logger.debug("Could not forward flight_alert to cloud relay: %s", exc)
            return False

    def _handle_command(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        cmd = str(command or "").strip().lower()
        if cmd == "ping":
            return {"ok": True, "data": {"pong": True, "version": VERSION}}
        if cmd == "status":
            lan_ip = detect_lan_ip()
            return {
                "ok": True,
                "data": {
                    "version": VERSION,
                    "uptime_seconds": round(time.monotonic() - self._started_at, 1),
                    "lan_url": f"http://{lan_ip}:{settings.port}",
                    "exposure_mode": settings.v7_exposure_mode,
                    "receiver_type": settings.local_adsb_receiver_type if settings.local_adsb_url else "public-adsb",
                    "cycle_stats": get_cycle_stats(),
                },
            }
        if cmd == "get_settings":
            return {
                "ok": True,
                "data": {
                    "host": settings.host,
                    "port": settings.port,
                    "poll_interval_seconds": settings.poll_interval_seconds,
                    "default_radius_km": settings.default_radius_km,
                    "exposure_mode": settings.v7_exposure_mode,
                    "route_oracle_enabled": settings.route_oracle_enabled,
                },
            }
        if cmd == "reload_filters":
            return {"ok": True, "data": {"reloaded": True}}
        return {"ok": False, "error": f"Unknown command: {cmd}"}

    async def run_once(self, *, cloud_url: str | None = None, node_token: str | None = None) -> None:
        """Connect once to the cloud relay until disconnected or cancelled."""
        token = (node_token or self._node_token()).strip()
        ws_url = cloud_http_to_relay_ws_url(cloud_url or self._cloud_url())
        if not token:
            return

        lan_url = f"http://{detect_lan_ip()}:{settings.port}"
        receiver = settings.local_adsb_receiver_type if settings.local_adsb_url else "public-adsb"

        async with websockets.connect(
            ws_url,
            additional_headers={"Authorization": f"Bearer {token}"},
            ping_interval=25,
            ping_timeout=20,
        ) as ws:
            self._ws = ws
            self._connected = True
            self._last_error = ""
            self._last_hb_ts = time.monotonic()

            async def _send_heartbeat() -> None:
                now_m = time.monotonic()
                delta_s = max(1, min(3600, int(round(now_m - self._last_hb_ts))))
                self._last_hb_ts = now_m
                tracked, passes, rare = self._pending_tracked, self._pending_passes, self._pending_rare
                self._pending_tracked = 0
                self._pending_passes = 0
                self._pending_rare = 0
                await ws.send(
                    json.dumps(
                        {
                            "type": "heartbeat",
                            "uptime_delta_s": delta_s,
                            "aircraft_tracked_delta": tracked,
                            "passes_delta": passes,
                            "rare_passes_delta": rare,
                            "streak_days": max(1, int((now_m - self._started_at) // 86400) + 1),
                            "lan_url": lan_url,
                            "app_version": VERSION,
                            "receiver_type": receiver,
                        }
                    )
                )

            async def _hb_loop() -> None:
                await _send_heartbeat()
                while True:
                    await asyncio.sleep(self._heartbeat_interval_s)
                    await _send_heartbeat()

            hb_task = asyncio.create_task(_hb_loop(), name="v7-relay-heartbeat")
            try:
                async for raw in ws:
                    try:
                        frame = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    ftype = str(frame.get("type") or "").lower()
                    if ftype == "heartbeat_ack":
                        self._last_score = int(frame.get("score") or self._last_score)
                    elif ftype == "command":
                        req_id = str(frame.get("request_id") or "")
                        res = self._handle_command(str(frame.get("command") or ""), frame.get("payload") or {})
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "command_response",
                                    "request_id": req_id,
                                    "ok": bool(res.get("ok", True)),
                                    "data": res.get("data"),
                                    "error": res.get("error"),
                                }
                            )
                        )
            finally:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
                self._connected = False
                self._ws = None

    async def run_forever(self) -> None:
        """Auto-reconnecting background loop for community nodes paired to the cloud relay."""
        backoff = 2.0
        while True:
            if not self.is_configured():
                await asyncio.sleep(30.0)
                continue
            try:
                await self.run_once()
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected = False
                self._ws = None
                self._last_error = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("Community cloud relay disconnected (%s); reconnecting in %.0fs", self._last_error, backoff)
                await asyncio.sleep(backoff)
                backoff = min(60.0, backoff * 2.0)


community_relay_client = CommunityRelayClient()
