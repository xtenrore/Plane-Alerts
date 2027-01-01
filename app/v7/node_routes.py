"""Community LAN Node Pairing, Zero-Port-Forwarding WebSocket Relay & Public Hoster Leaderboard."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import secrets
import sqlite3
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field

from app.blackbox import blackbox
from app.intelligence.next60_desk import Desk
from app.v7.db import OneConnection, utc_now_iso, v7_db
from app.v7.limits import limit_of
from app.v7.relay import relay_hub
from app.v7.security import (
    AuthContext,
    auth_rate_limiter,
    client_ip,
    generate_verification_code,
    require_auth,
    require_auth_csrf,
    sha256_hex,
)
from app.version import VERSION

logger = logging.getLogger(__name__)
router = APIRouter(tags=["v7-nodes-relay-leaderboard"])

_PAIRING_TTL_MINUTES = 15
_ALLOWED_COMMANDS = {"ping", "status", "get_settings", "reload_filters"}


class InitiatePairingRequest(BaseModel):
    node_name: str = Field(..., min_length=1, max_length=64)
    lan_url: str = Field(default="", max_length=200)
    app_version: str = Field(default="7.0.0", max_length=32)
    receiver_type: str = Field(default="adsb", max_length=32)
    region_label: str = Field(default="", max_length=64)


class PairNodeRequest(BaseModel):
    pairing_code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")
    node_name: str | None = Field(default=None, min_length=1, max_length=64)
    display_handle: str | None = Field(default=None, max_length=48)
    region_label: str | None = Field(default=None, max_length=64)
    public_opt_in: bool = True


class ClaimPairingRequest(BaseModel):
    pairing_session_id: str = Field(..., min_length=16, max_length=64)
    poll_secret: str = Field(..., min_length=16, max_length=128)


class UpdateNodeRequest(BaseModel):
    node_name: str | None = Field(default=None, min_length=1, max_length=64)
    display_handle: str | None = Field(default=None, max_length=48)
    region_label: str | None = Field(default=None, max_length=64)
    public_opt_in: bool | None = None
    exposure_mode: str | None = Field(default=None, pattern="^(lan_only|lan_plus_cloud)$")


class NodeCommandRequest(BaseModel):
    command: str = Field(..., min_length=2, max_length=40)
    payload: dict[str, Any] = Field(default_factory=dict)


@router.post("/nodes/initiate-pairing", status_code=status.HTTP_201_CREATED)
async def initiate_node_pairing(payload: InitiatePairingRequest, request: Request) -> dict[str, Any]:
    """Called by a local Raspberry Pi / self-hosted node to get a 6-digit pairing code."""
    if not bool(await v7_db.aget_setting("community_relay_enabled", True)):
        raise HTTPException(status_code=503, detail="Community node relay is currently disabled by the administrator.")

    ip = client_ip(request)
    auth_rate_limiter.enforce(f"node_pair_init:{ip}", limit=15, window_seconds=300)

    node_id = uuid4().hex
    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(minutes=_PAIRING_TTL_MINUTES)
    code = generate_verification_code()
    now_iso = now_dt.isoformat()

    await v7_db.aexecute(
        """
        INSERT INTO linked_nodes (
            id, user_id, node_name, pairing_code_hash, pairing_expires_at,
            node_token_hash, lan_url, exposure_mode, app_version,
            is_online, last_heartbeat_at, created_at, updated_at
        ) VALUES (?, NULL, ?, ?, ?, NULL, ?, 'lan_plus_cloud', ?, 0, NULL, ?, ?)
        """,
        (
            node_id,
            payload.node_name.strip()[:64],
            sha256_hex(code),
            expires_dt.isoformat(),
            payload.lan_url.strip()[:200],
            payload.app_version.strip()[:32],
            now_iso,
            now_iso,
        ),
    )
    session_id, poll_secret = relay_hub.register_pending_pairing(
        node_id=node_id,
        pairing_code=code,
        expires_at=expires_dt,
    )
    return {
        "node_id": node_id,
        "pairing_code": code,
        "pairing_session_id": session_id,
        "poll_secret": poll_secret,
        "expires_at": expires_dt.isoformat(),
        "instructions": "Log into Plane Alerts and enter this 6-digit code under Nodes -> Pair Local Node.",
    }


@router.post("/nodes/pair")
async def pair_node_to_account(
    payload: PairNodeRequest,
    request: Request,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    """Authenticated user enters the 6-digit code displayed on their home LAN node."""
    if not bool(await v7_db.aget_setting("community_relay_enabled", True)):
        raise HTTPException(status_code=503, detail="Community node relay is disabled.")

    # A six-digit code lives for 15 minutes, so guessing has to be slow.
    auth_rate_limiter.enforce(f"node_pair:{ctx.user_id}", limit=10, window_seconds=900)

    max_nodes = limit_of(ctx.user.get("max_nodes_override"), await v7_db.aget_setting("max_nodes_per_user", 5), 5)
    current_nodes = int(
        await v7_db.afetch_scalar("SELECT COUNT(*) FROM linked_nodes WHERE user_id = ?", (ctx.user_id,), 0) or 0
    )
    if max_nodes is not None and current_nodes >= max_nodes:
        raise HTTPException(status_code=403, detail=f"Maximum paired nodes limit ({max_nodes}) reached.")

    code_hash = sha256_hex(payload.pairing_code.strip())
    row = await v7_db.afetch_one(
        """
        SELECT * FROM linked_nodes
        WHERE pairing_code_hash = ? AND user_id IS NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (code_hash,),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Invalid or already-claimed pairing code.")

    now_dt = datetime.now(timezone.utc)
    if row["pairing_expires_at"]:
        exp = datetime.fromisoformat(str(row["pairing_expires_at"]).replace("Z", "+00:00"))
        if exp <= now_dt:
            raise HTTPException(status_code=400, detail="Pairing code has expired. Generate a new code on your node.")

    raw_node_token = f"pa_node_{secrets.token_urlsafe(32)}"
    token_hash = sha256_hex(raw_node_token)
    now_iso = now_dt.isoformat()
    final_name = (payload.node_name or str(row["node_name"])).strip()[:64]
    display_handle = (payload.display_handle or f"@{ctx.user['username']}").strip()[:48]
    region_label = (payload.region_label or "").strip()[:64]

    def save(books: OneConnection) -> bool:
        claimed = books.execute(
            """
            UPDATE linked_nodes
            SET user_id = ?, node_name = ?, pairing_code_hash = NULL, pairing_expires_at = NULL,
                node_token_hash = ?, exposure_mode = 'lan_plus_cloud', updated_at = ?
            WHERE id = ? AND user_id IS NULL
            """,
            (ctx.user_id, final_name, token_hash, now_iso, row["id"]),
        ).rowcount
        if not claimed:
            return False
        books.execute(
            """
            INSERT OR REPLACE INTO node_leaderboard_stats (
                node_id, user_id, public_opt_in, display_handle, region_label, receiver_type,
                total_uptime_seconds, current_streak_days, total_aircraft_tracked,
                total_passes_detected, total_rare_passes, total_alerts_delivered,
                score, last_heartbeat_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'adsb', 0, 1, 0, 0, 0, 0, 25, NULL, ?)
            """,
            (row["id"], ctx.user_id, 1 if payload.public_opt_in else 0, display_handle, region_label, now_iso),
        )
        return True

    if not await v7_db.awrite(save):
        raise HTTPException(status_code=404, detail="Invalid or already-claimed pairing code.")
    _board.clear()
    relay_hub.mark_pairing_completed(node_id=str(row["id"]), raw_node_token=raw_node_token)
    await v7_db.awrite_audit(
        action="node_paired",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="linked_node",
        target_id=str(row["id"]),
        ip_address=client_ip(request),
        details={"node_name": final_name, "public_opt_in": payload.public_opt_in},
    )
    return {
        "ok": True,
        "node_id": row["id"],
        "node_name": final_name,
        "display_handle": display_handle,
        "public_opt_in": payload.public_opt_in,
    }


@router.post("/nodes/claim-pairing")
async def claim_node_pairing(payload: ClaimPairingRequest, request: Request) -> dict[str, Any]:
    """Polled by the community Pi to claim its one-time scoped node_token after user pairs it."""
    ip = client_ip(request)
    auth_rate_limiter.enforce(f"node_claim:{ip}", limit=60, window_seconds=300)
    res = relay_hub.claim_pairing_token(
        pairing_session_id=payload.pairing_session_id.strip(),
        poll_secret=payload.poll_secret.strip(),
    )
    if res["status"] == "unauthorized":
        raise HTTPException(status_code=403, detail="Invalid pairing poll secret.")
    if res["status"] == "expired":
        raise HTTPException(status_code=404, detail="Pairing session expired or already claimed.")
    return res


@router.get("/nodes")
async def list_my_nodes(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    await relay_hub.mark_silent_offline()
    rows = await v7_db.afetch_all(
        """
        SELECT n.id, n.node_name, n.lan_url, n.exposure_mode, n.app_version,
               n.is_online, n.last_heartbeat_at, n.created_at,
               COALESCE(l.public_opt_in, 1) AS public_opt_in,
               COALESCE(l.display_handle, '') AS display_handle,
               COALESCE(l.region_label, '') AS region_label,
               COALESCE(l.receiver_type, 'adsb') AS receiver_type,
               COALESCE(l.total_uptime_seconds, 0) AS total_uptime_seconds,
               COALESCE(l.current_streak_days, 0) AS current_streak_days,
               COALESCE(l.total_aircraft_tracked, 0) AS total_aircraft_tracked,
               COALESCE(l.total_passes_detected, 0) AS total_passes_detected,
               COALESCE(l.total_rare_passes, 0) AS total_rare_passes,
               COALESCE(l.total_alerts_delivered, 0) AS total_alerts_delivered,
               COALESCE(l.score, 0) AS score
        FROM linked_nodes n
        LEFT JOIN node_leaderboard_stats l ON l.node_id = n.id
        WHERE n.user_id = ?
        ORDER BY n.is_online DESC, n.created_at DESC
        """,
        (ctx.user_id,),
    )
    return {"nodes": rows}


@router.patch("/nodes/{node_id}")
async def update_my_node(
    node_id: str,
    payload: UpdateNodeRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    existing = await v7_db.afetch_one("SELECT id FROM linked_nodes WHERE id = ? AND user_id = ?", (node_id, ctx.user_id))
    if not existing:
        raise HTTPException(status_code=404, detail="Paired node not found.")
    now = utc_now_iso()
    def save(books: OneConnection) -> None:
        if payload.node_name is not None or payload.exposure_mode is not None:
            sets: list[str] = ["updated_at = ?"]
            params: list[Any] = [now]
            if payload.node_name is not None:
                sets.append("node_name = ?")
                params.append(payload.node_name.strip()[:64])
            if payload.exposure_mode is not None:
                sets.append("exposure_mode = ?")
                params.append(payload.exposure_mode)
            params.append(node_id)
            books.execute(f"UPDATE linked_nodes SET {', '.join(sets)} WHERE id = ?", tuple(params))

        lb_sets: list[str] = []
        lb_params: list[Any] = []
        if payload.display_handle is not None:
            lb_sets.append("display_handle = ?")
            lb_params.append(payload.display_handle.strip()[:48])
        if payload.region_label is not None:
            lb_sets.append("region_label = ?")
            lb_params.append(payload.region_label.strip()[:64])
        if payload.public_opt_in is not None:
            lb_sets.append("public_opt_in = ?")
            lb_params.append(1 if payload.public_opt_in else 0)
        if lb_sets:
            lb_sets.append("updated_at = ?")
            lb_params.append(now)
            lb_params.append(node_id)
            books.execute(f"UPDATE node_leaderboard_stats SET {', '.join(lb_sets)} WHERE node_id = ?", tuple(lb_params))

    await v7_db.awrite(save)
    _board.clear()  # who leaves the public list is gone at once
    return {"ok": True, "node_id": node_id}


@router.delete("/nodes/{node_id}")
async def unpair_my_node(
    node_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    removed = await v7_db.aexecute("DELETE FROM linked_nodes WHERE id = ? AND user_id = ?", (node_id, ctx.user_id))
    if removed == 0:
        raise HTTPException(status_code=404, detail="Paired node not found.")
    _board.clear()
    await relay_hub.disconnect_node(node_id, reason="Unpaired by owner")
    await v7_db.awrite_audit(
        action="node_unpaired",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="linked_node",
        target_id=node_id,
        ip_address=client_ip(request),
    )
    return {"ok": True, "deleted_node_id": node_id}


@router.post("/nodes/{node_id}/command")
async def send_command_to_my_node(
    node_id: str,
    payload: NodeCommandRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    cmd = payload.command.strip().lower()
    if cmd not in _ALLOWED_COMMANDS:
        raise HTTPException(status_code=400, detail=f"Unsupported node command: {cmd}")
    existing = await v7_db.afetch_one("SELECT id FROM linked_nodes WHERE id = ? AND user_id = ?", (node_id, ctx.user_id))
    if not existing:
        raise HTTPException(status_code=404, detail="Paired node not found.")
    try:
        res = await relay_hub.send_command(node_id, command=cmd, payload=payload.payload)
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Paired node did not respond in time.") from exc
    return {"ok": True, "node_id": node_id, "command": cmd, "response": res}


@router.websocket("/relay/connect")
async def relay_websocket_endpoint(websocket: WebSocket) -> None:
    """Zero-port-forwarding outbound WebSocket tunnel from community self-hosted nodes."""
    if not bool(await v7_db.aget_setting("community_relay_enabled", True)):
        await websocket.close(code=4003, reason="Relay disabled")
        return

    auth_hdr = websocket.headers.get("authorization", "")
    token = ""
    if auth_hdr.lower().startswith("bearer "):
        token = auth_hdr.split(" ", 1)[1].strip()
    if not token:
        token = str(websocket.query_params.get("token") or "").strip()
    if not token:
        await websocket.close(code=4001, reason="Missing node token")
        return

    node = await v7_db.afetch_one(
        """
        SELECT n.id, n.user_id, n.node_name, u.is_suspended
        FROM linked_nodes n
        JOIN users u ON u.id = n.user_id
        WHERE n.node_token_hash = ?
        """,
        (sha256_hex(token),),
    )
    if not node or bool(node["is_suspended"]):
        await websocket.close(code=4003, reason="Invalid or suspended node token")
        return

    node_id = str(node["id"])
    user_id = str(node["user_id"])
    await websocket.accept()
    await relay_hub.attach(node_id, websocket)
    await websocket.send_json({"type": "connected", "node_id": node_id, "server_time": utc_now_iso()})

    try:
        while True:
            frame = await websocket.receive_json()
            if isinstance(frame, dict):
                await relay_hub.handle_frame(node_id=node_id, user_id=user_id, frame=frame, ws=websocket)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("Relay websocket closed for node %s: %s", node_id, exc)
    finally:
        await relay_hub.detach(node_id, websocket)


_SORTS = {
    "score": lambda r: (r["score"], r["total_rare_passes"], r["total_passes_detected"]),
    "passes": lambda r: (r["total_passes_detected"], r["score"]),
    "rare_passes": lambda r: (r["total_rare_passes"], r["score"]),
    "uptime": lambda r: (r["uptime_hours"], r["score"]),
}
_SHOWN = 100
# The start page of every visitor asks for this, so it is worked out once for all of them.
_board = Desk("leaderboard", at_once=1, in_line=4, fresh_s=30.0, usable_s=600.0, kept=4)


@router.get("/leaderboard")
async def public_local_hosters_leaderboard(
    sort: str = Query(default="score", pattern="^(score|passes|rare_passes|uptime)$"),
    limit: int = Query(default=25, ge=1, le=_SHOWN),
) -> dict[str, Any]:
    """The public list of stations, with this server as one of them."""
    board = await _board.get((str(v7_db.path), sort), lambda: _make_board(sort))
    return {**board, "leaders": board["leaders"][:limit], "recent_flights": board["recent_flights"][:limit]}


async def _make_board(sort: str) -> dict[str, Any]:
    order_sql = {
        "score": "l.score DESC, l.total_rare_passes DESC, l.total_passes_detected DESC",
        "passes": "l.total_passes_detected DESC, l.score DESC",
        "rare_passes": "l.total_rare_passes DESC, l.score DESC",
        "uptime": "l.total_uptime_seconds DESC, l.score DESC",
    }[sort]
    await relay_hub.mark_silent_offline()
    summary_row = await v7_db.afetch_one(
        """
        SELECT
            COUNT(*) AS total_hosters,
            COALESCE(SUM(CASE WHEN n.is_online = 1 THEN 1 ELSE 0 END), 0) AS online_nodes,
            COALESCE(SUM(l.total_aircraft_tracked), 0) AS total_aircraft_tracked,
            COALESCE(SUM(l.total_passes_detected), 0) AS total_passes_detected,
            COALESCE(SUM(l.total_rare_passes), 0) AS total_rare_passes,
            COALESCE(SUM(l.total_uptime_seconds), 0) AS total_uptime_seconds
        FROM node_leaderboard_stats l
        JOIN linked_nodes n ON n.id = l.node_id
        JOIN users u ON u.id = l.user_id
        WHERE l.public_opt_in = 1 AND u.is_suspended = 0
        """
    ) or {}

    rows = await v7_db.afetch_all(
        f"""
        SELECT
            l.node_id,
            CASE WHEN l.display_handle != '' THEN l.display_handle ELSE '@' || u.username END AS display_handle,
            n.node_name,
            l.region_label,
            l.receiver_type,
            n.app_version,
            n.is_online,
            l.score,
            l.total_uptime_seconds,
            l.current_streak_days,
            l.total_aircraft_tracked,
            l.total_passes_detected,
            l.total_rare_passes,
            l.total_alerts_delivered,
            l.last_heartbeat_at
        FROM node_leaderboard_stats l
        JOIN linked_nodes n ON n.id = l.node_id
        JOIN users u ON u.id = l.user_id
        WHERE l.public_opt_in = 1 AND u.is_suspended = 0
        ORDER BY {order_sql}
        LIMIT ?
        """,
        (_SHOWN,),
    )

    leaders = []
    for idx, row in enumerate(rows, start=1):
        leaders.append(
            {
                "rank": idx,
                "node_id": row["node_id"][:10],  # Short public fingerprint only
                "display_handle": row["display_handle"],
                "station_name": row["node_name"],
                "region_label": row["region_label"] or "Global",
                "receiver_type": row["receiver_type"] or "adsb",
                "app_version": row["app_version"] or "7.0.0",
                "is_online": bool(row["is_online"]),
                "score": int(row["score"] or 0),
                "uptime_hours": round(int(row["total_uptime_seconds"] or 0) / 3600.0, 1),
                "current_streak_days": int(row["current_streak_days"] or 0),
                "total_aircraft_tracked": int(row["total_aircraft_tracked"] or 0),
                "total_passes_detected": int(row["total_passes_detected"] or 0),
                "total_rare_passes": int(row["total_rare_passes"] or 0),
                "total_alerts_delivered": int(row["total_alerts_delivered"] or 0),
                "last_heartbeat_at": row["last_heartbeat_at"],
            }
        )

    # Also include this main server's own spotted_passes not already attributed to a public remote node
    server_row = await v7_db.afetch_one(
        """
        SELECT
            COUNT(DISTINCT sp.icao_hex) AS server_aircraft_tracked,
            COUNT(*) AS server_passes_detected,
            COALESCE(SUM(CASE WHEN sp.rarity_score >= 60 THEN 1 ELSE 0 END), 0) AS server_rare_passes,
            MIN(sp.spotted_at_utc) AS first_spotted_at
        FROM spotted_passes sp
        WHERE sp.node_id IS NULL
           OR sp.node_id NOT IN (
               SELECT l.node_id
               FROM node_leaderboard_stats l
               JOIN users u ON u.id = l.user_id
               WHERE l.public_opt_in = 1 AND u.is_suspended = 0
           )
        """
    ) or {}

    aircraft, passes, rare = (int(server_row.get(f"server_{name}") or 0) for name in ("aircraft_tracked", "passes_detected", "rare_passes"))
    hours, days = 0.0, 1
    if server_row.get("first_spotted_at"):
        first = datetime.fromisoformat(str(server_row["first_spotted_at"]).replace("Z", "+00:00"))
        since_s = (datetime.now(timezone.utc) - first).total_seconds()
        days = int(max(0.0, since_s) // 86400) + 1
        try:
            since_s -= await asyncio.to_thread(blackbox.away_s, first.timestamp())
        except (OSError, sqlite3.Error):
            logger.warning("leaderboard_without_outages", exc_info=True)
        hours = round(max(0.0, since_s / 3600.0), 1)
    leaders.append(
        {
            "rank": 0,
            "node_id": "main-server",
            "display_handle": "@PlaneAlerts",
            "station_name": "Main Server Node",
            "region_label": "Primary Hub",
            "receiver_type": "adsb",
            "app_version": VERSION,
            "is_online": True,
            "score": passes + rare * 10,
            "uptime_hours": hours,
            "current_streak_days": days,
            "total_aircraft_tracked": aircraft,
            "total_passes_detected": passes,
            "total_rare_passes": rare,
            "total_alerts_delivered": passes,
            "last_heartbeat_at": utc_now_iso(),
        }
    )
    leaders.sort(key=_SORTS[sort], reverse=True)
    for rank, row in enumerate(leaders, start=1):
        row["rank"] = rank

    # Which types came by, and on which day. A callsign or an exact time next to public flight tracks would tell
    # where the people live who saw them.
    types = await v7_db.afetch_all(
        """
        SELECT UPPER(sp.aircraft_type) AS aircraft_type, MAX(sp.rarity_score) AS rarity_score, MAX(sp.spotted_at_utc) AS last_at
        FROM spotted_passes sp
        JOIN users u ON u.id = sp.user_id
        WHERE sp.spotted_at_utc >= ? AND u.is_suspended = 0 AND COALESCE(sp.aircraft_type, '') NOT IN ('', 'Unknown', 'UNKNOWN')
        GROUP BY UPPER(sp.aircraft_type)
        ORDER BY substr(last_at, 1, 10) DESC, rarity_score DESC, aircraft_type
        LIMIT ?
        """,
        ((datetime.now(timezone.utc) - timedelta(days=30)).isoformat(), _SHOWN),
    )
    return {
        "sort": sort,
        "summary": {
            "total_hosters": int(summary_row.get("total_hosters") or 0) + 1,
            "online_nodes": int(summary_row.get("online_nodes") or 0) + 1,
            "total_aircraft_tracked": int(summary_row.get("total_aircraft_tracked") or 0) + aircraft,
            "total_passes_detected": int(summary_row.get("total_passes_detected") or 0) + passes,
            "total_rare_passes": int(summary_row.get("total_rare_passes") or 0) + rare,
            "total_uptime_hours": round(int(summary_row.get("total_uptime_seconds") or 0) / 3600.0 + hours, 1),
            "server_passes_detected": passes,
            "server_rare_passes": rare,
        },
        "leaders": leaders,
        "recent_flights": [
            {"aircraft_type": row["aircraft_type"], "rarity_score": int(row["rarity_score"] or 0), "spotted_on": str(row["last_at"])[:10]}
            for row in types
        ],
    }
