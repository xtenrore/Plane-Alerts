"""Zero-port-forwarding LAN-to-Cloud WebSocket Relay Hub & Community Hoster Scoring."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import secrets
import threading
from typing import Any
from uuid import uuid4

from fastapi import WebSocket

from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import notification_dispatcher
from app.v7.db import OneConnection, V7Database, utc_now_iso, v7_db
from app.v7.rarity import record_spotted_pass
from app.v7.security import sha256_hex

logger = logging.getLogger(__name__)

SILENT_AFTER_S = 300.0  # stations say something every minute


def compute_hoster_score(
    *,
    total_uptime_seconds: int,
    total_passes_detected: int,
    total_rare_passes: int,
    total_aircraft_tracked: int,
    current_streak_days: int,
) -> int:
    """Transparent, abuse-resistant leaderboard score for self-hosted local nodes."""
    uptime_hours = max(0, int(total_uptime_seconds)) // 3600
    passes = max(0, int(total_passes_detected))
    rare = max(0, int(total_rare_passes))
    tracked_bonus = min(max(0, int(total_aircraft_tracked)) // 50, 5000)
    streak = max(0, int(current_streak_days))
    return int(uptime_hours * 2 + passes + rare * 15 + streak * 25 + tracked_bonus)


class NodeRelayHub:
    """Manages active outbound WebSocket connections from community self-hosted nodes."""

    def __init__(self, db: V7Database = v7_db) -> None:
        self._db = db
        self._lock = threading.RLock()
        self._connections: dict[str, WebSocket] = {}
        self._pending_commands: dict[str, asyncio.Future[dict[str, Any]]] = {}
        # One-time pairing claim cache: pairing_session_id -> metadata
        self._pending_claims: dict[str, dict[str, Any]] = {}

    async def mark_silent_offline(self) -> None:
        """A station whose connection ended with a crash or a restart of this server never said goodbye."""
        limit = (datetime.now(timezone.utc) - timedelta(seconds=SILENT_AFTER_S)).isoformat()
        silent = "is_online = 1 AND COALESCE(last_heartbeat_at, '') < ?"
        if await self._db.afetch_scalar(f"SELECT EXISTS (SELECT 1 FROM linked_nodes WHERE {silent})", (limit,), 0):
            await self._db.aexecute(f"UPDATE linked_nodes SET is_online = 0 WHERE {silent}", (limit,))

    def reset(self) -> None:
        with self._lock:
            self._connections.clear()
            for fut in self._pending_commands.values():
                if not fut.done():
                    fut.cancel()
            self._pending_commands.clear()
            self._pending_claims.clear()

    def register_pending_pairing(
        self,
        *,
        node_id: str,
        pairing_code: str,
        expires_at: datetime,
    ) -> tuple[str, str]:
        """Stage a pairing session so the community Pi can claim its node_token once paired."""
        session_id = uuid4().hex
        poll_secret = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_expired_claims()
            self._pending_claims[session_id] = {
                "node_id": node_id,
                "pairing_code_hash": sha256_hex(pairing_code),
                "poll_secret_hash": sha256_hex(poll_secret),
                "node_token": None,
                "paired": False,
                "expires_at": expires_at,
            }
        return session_id, poll_secret

    def mark_pairing_completed(self, *, node_id: str, raw_node_token: str) -> None:
        with self._lock:
            for item in self._pending_claims.values():
                if item["node_id"] == node_id:
                    item["node_token"] = raw_node_token
                    item["paired"] = True
                    break

    def claim_pairing_token(self, *, pairing_session_id: str, poll_secret: str) -> dict[str, Any]:
        """One-time poll by the community node to retrieve its scoped node_token."""
        now = datetime.now(timezone.utc)
        with self._lock:
            self._prune_expired_claims()
            entry = self._pending_claims.get(pairing_session_id)
            if not entry:
                return {"status": "expired"}
            if entry["poll_secret_hash"] != sha256_hex(poll_secret):
                return {"status": "unauthorized"}
            if entry["expires_at"] <= now:
                self._pending_claims.pop(pairing_session_id, None)
                return {"status": "expired"}
            if not entry["paired"] or not entry["node_token"]:
                return {"status": "pending"}
            # Pop immediately so the plaintext token can only ever be claimed ONCE
            popped = self._pending_claims.pop(pairing_session_id)
            return {
                "status": "paired",
                "node_id": popped["node_id"],
                "node_token": popped["node_token"],
                "relay_ws_path": "/api/v7/relay/connect",
            }

    def _prune_expired_claims(self) -> None:
        now = datetime.now(timezone.utc)
        expired = [sid for sid, item in self._pending_claims.items() if item["expires_at"] <= now]
        for sid in expired:
            self._pending_claims.pop(sid, None)

    def is_connected(self, node_id: str) -> bool:
        with self._lock:
            return node_id in self._connections

    def connected_node_ids(self) -> list[str]:
        with self._lock:
            return list(self._connections.keys())

    async def attach(self, node_id: str, ws: WebSocket) -> None:
        old_ws: WebSocket | None = None
        with self._lock:
            old_ws = self._connections.get(node_id)
            self._connections[node_id] = ws
        if old_ws is not None and old_ws is not ws:
            try:
                await old_ws.close(code=4001, reason="Replaced by newer connection")
            except Exception:
                pass
        now = utc_now_iso()
        await self._db.aexecute(
            "UPDATE linked_nodes SET is_online = 1, last_heartbeat_at = ?, updated_at = ? WHERE id = ?",
            (now, now, node_id),
        )

    async def detach(self, node_id: str, ws: WebSocket | None = None) -> None:
        should_mark_offline = False
        with self._lock:
            current = self._connections.get(node_id)
            if current is not None and (ws is None or current is ws):
                self._connections.pop(node_id, None)
                should_mark_offline = True
        if should_mark_offline:
            await self._db.aexecute(
                "UPDATE linked_nodes SET is_online = 0, updated_at = ? WHERE id = ?",
                (utc_now_iso(), node_id),
            )

    async def disconnect_node(self, node_id: str, *, reason: str = "Node unpaired") -> None:
        ws: WebSocket | None = None
        with self._lock:
            ws = self._connections.pop(node_id, None)
        if ws is not None:
            try:
                await ws.close(code=4003, reason=reason)
            except Exception:
                pass

    async def send_command(
        self,
        node_id: str,
        *,
        command: str,
        payload: dict[str, Any] | None = None,
        timeout_seconds: float = 8.0,
    ) -> dict[str, Any]:
        with self._lock:
            ws = self._connections.get(node_id)
        if ws is None:
            raise ConnectionError("Node is currently offline.")

        req_id = uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._lock:
            self._pending_commands[req_id] = fut
        try:
            await ws.send_json(
                {
                    "type": "command",
                    "request_id": req_id,
                    "command": command,
                    "payload": payload or {},
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout_seconds)
        finally:
            with self._lock:
                self._pending_commands.pop(req_id, None)

    async def handle_frame(
        self,
        *,
        node_id: str,
        user_id: str,
        frame: dict[str, Any],
        ws: WebSocket,
    ) -> None:
        msg_type = str(frame.get("type") or "").strip().lower()
        now = utc_now_iso()

        if msg_type == "heartbeat":
            uptime_delta = max(0, min(3600, int(frame.get("uptime_delta_s") or 0)))
            aircraft_delta = max(0, min(5000, int(frame.get("aircraft_tracked_delta") or 0)))
            passes_delta = max(0, min(500, int(frame.get("passes_delta") or 0)))
            rare_delta = max(0, min(50, int(frame.get("rare_passes_delta") or 0)))
            alerts_delta = max(0, min(500, int(frame.get("alerts_delta") or 0)))
            streak_days = max(0, min(3650, int(frame.get("streak_days") or 0)))
            lan_url = str(frame.get("lan_url") or "").strip()[:200]
            app_version = str(frame.get("app_version") or "").strip()[:32]
            receiver_type = str(frame.get("receiver_type") or "").strip()[:32]

            def _apply_heartbeat(conn: OneConnection) -> int:
                conn.execute(
                    """
                    UPDATE linked_nodes
                    SET is_online = 1,
                        lan_url = CASE WHEN ? != '' THEN ? ELSE lan_url END,
                        app_version = CASE WHEN ? != '' THEN ? ELSE app_version END,
                        last_heartbeat_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (lan_url, lan_url, app_version, app_version, now, now, node_id),
                )
                cur = conn.execute(
                    "SELECT * FROM node_leaderboard_stats WHERE node_id = ?",
                    (node_id,),
                ).fetchone()
                if cur is None:
                    tot_u = uptime_delta
                    tot_a = aircraft_delta
                    tot_p = passes_delta
                    tot_r = rare_delta
                    tot_al = alerts_delta
                    streak = streak_days
                    score = compute_hoster_score(
                        total_uptime_seconds=tot_u,
                        total_passes_detected=tot_p,
                        total_rare_passes=tot_r,
                        total_aircraft_tracked=tot_a,
                        current_streak_days=streak,
                    )
                    conn.execute(
                        """
                        INSERT INTO node_leaderboard_stats (
                            node_id, user_id, public_opt_in, display_handle, region_label, receiver_type,
                            total_uptime_seconds, current_streak_days, total_aircraft_tracked,
                            total_passes_detected, total_rare_passes, total_alerts_delivered,
                            score, last_heartbeat_at, updated_at
                        ) VALUES (?, ?, 1, '', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            node_id,
                            user_id,
                            receiver_type or "adsb",
                            tot_u,
                            streak,
                            tot_a,
                            tot_p,
                            tot_r,
                            tot_al,
                            score,
                            now,
                            now,
                        ),
                    )
                    return score

                tot_u = int(cur["total_uptime_seconds"]) + uptime_delta
                tot_a = int(cur["total_aircraft_tracked"]) + aircraft_delta
                tot_p = int(cur["total_passes_detected"]) + passes_delta
                tot_r = int(cur["total_rare_passes"]) + rare_delta
                tot_al = int(cur["total_alerts_delivered"]) + alerts_delta
                streak = max(int(cur["current_streak_days"]), streak_days)
                score = compute_hoster_score(
                    total_uptime_seconds=tot_u,
                    total_passes_detected=tot_p,
                    total_rare_passes=tot_r,
                    total_aircraft_tracked=tot_a,
                    current_streak_days=streak,
                )
                conn.execute(
                    """
                    UPDATE node_leaderboard_stats
                    SET receiver_type = CASE WHEN ? != '' THEN ? ELSE receiver_type END,
                        total_uptime_seconds = ?,
                        current_streak_days = ?,
                        total_aircraft_tracked = ?,
                        total_passes_detected = ?,
                        total_rare_passes = ?,
                        total_alerts_delivered = ?,
                        score = ?,
                        last_heartbeat_at = ?,
                        updated_at = ?
                    WHERE node_id = ?
                    """,
                    (
                        receiver_type,
                        receiver_type,
                        tot_u,
                        streak,
                        tot_a,
                        tot_p,
                        tot_r,
                        tot_al,
                        score,
                        now,
                        now,
                        node_id,
                    ),
                )
                return score

            new_score = await self._db.awrite(_apply_heartbeat)
            await ws.send_json({"type": "heartbeat_ack", "score": new_score, "server_time": now})
            return

        if msg_type == "flight_alert":
            raw = frame.get("payload") or {}
            title = str(raw.get("title") or "Aircraft Approaching").strip()[:120]
            body = str(raw.get("body") or "Spotted by your paired Plane Alerts node.").strip()[:280]
            alert = FlightAlertPayload(
                title=title,
                body=body,
                kind="flight_alert",
                callsign=str(raw.get("callsign") or "")[:24],
                icao_hex=str(raw.get("icao_hex") or "")[:16],
                aircraft_type=str(raw.get("aircraft_type") or "")[:24],
                registration=str(raw.get("registration") or "")[:24],
                category=str(raw.get("category") or "")[:40],
                cpa_km=float(raw["cpa_km"]) if raw.get("cpa_km") is not None else None,
                eta_seconds=float(raw["eta_seconds"]) if raw.get("eta_seconds") is not None else None,
                altitude_ft=int(raw["altitude_ft"]) if raw.get("altitude_ft") is not None else None,
                rarity_score=int(raw["rarity_score"]) if raw.get("rarity_score") is not None else None,
                rarity_reasons=[str(x)[:60] for x in (raw.get("rarity_reasons") or [])[:4]],
                url=str(raw.get("url") or "/")[:200],
                adsb_url=str(raw.get("adsb_url") or "")[:256],
                extra={"source_node_id": node_id},
            )
            dispatch_res = await notification_dispatcher.dispatch_to_user(user_id, alert)
            # Record pass for user's daily rare-planes summary (non-blocking best-effort)
            if alert.icao_hex or alert.aircraft_type:
                try:
                    await asyncio.to_thread(
                        record_spotted_pass,
                        user_id=user_id,
                        node_id=node_id,
                        icao_hex=alert.icao_hex or "000000",
                        callsign=alert.callsign,
                        registration=alert.registration,
                        aircraft_type=alert.aircraft_type,
                        category=alert.category,
                        cpa_km=alert.cpa_km,
                        min_alt_ft=alert.altitude_ft,
                        db=self._db,
                    )
                except Exception:
                    pass
            if dispatch_res["total_delivered"] > 0:
                await self._db.aexecute(
                    "UPDATE node_leaderboard_stats SET total_alerts_delivered = total_alerts_delivered + 1, updated_at = ? WHERE node_id = ?",
                    (now, node_id),
                )
            await ws.send_json(
                {
                    "type": "alert_ack",
                    "delivered": dispatch_res["total_delivered"],
                    "failed": dispatch_res["total_failed"],
                }
            )
            return

        if msg_type == "command_response":
            req_id = str(frame.get("request_id") or "")
            with self._lock:
                fut = self._pending_commands.get(req_id)
            if fut is not None and not fut.done():
                fut.set_result(
                    {
                        "ok": bool(frame.get("ok", True)),
                        "data": frame.get("data"),
                        "error": frame.get("error"),
                    }
                )
            return

        if msg_type == "ping":
            await ws.send_json({"type": "pong", "server_time": now})
            return

        await ws.send_json({"type": "error", "detail": f"Unsupported relay frame type: {msg_type}"})


relay_hub = NodeRelayHub(v7_db)
