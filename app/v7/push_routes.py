"""Plane Alerts v7.0 Native Web Push subscription, test, legacy Telegram toggle & admin broadcast routes."""
from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.webpush import (
    validate_push_subscription_keys,
    vapid_manager,
    webpush_channel,
)
from app.v7.db import utc_now_iso, v7_db
from app.v7.limits import limit_of
from app.v7.live_bridge import invalidate_live_v7_monitor_cache
from app.v7.security import (
    AuthContext,
    client_ip,
    parse_device_label,
    require_admin_csrf,
    require_auth,
    require_auth_csrf,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/push", tags=["v7-push"])
admin_push_router = APIRouter(prefix="/admin/push-devices", tags=["v7-admin-push"])

_VALID_PLATFORMS = {"ios_pwa", "android", "desktop", "other"}


class PushKeysModel(BaseModel):
    p256dh: str = Field(..., min_length=40, max_length=256)
    auth: str = Field(..., min_length=12, max_length=128)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=12, max_length=1024)
    keys: PushKeysModel
    device_label: str = Field(default="", max_length=80)
    platform: str = Field(default="", max_length=24)
    browser: str = Field(default="", max_length=40)


class PushTestRequest(BaseModel):
    subscription_id: str | None = Field(default=None, max_length=64)
    title: str = Field(default="Plane Alerts — Push Active", max_length=120)
    body: str = Field(
        default="Your device is connected natively for live aircraft & daily rare-plane alerts.",
        max_length=280,
    )


class LegacyTelegramToggleRequest(BaseModel):
    enabled: bool


class AdminBroadcastRequest(BaseModel):
    title: str = Field(..., min_length=2, max_length=120)
    body: str = Field(..., min_length=2, max_length=280)
    url: str = Field(default="/", max_length=256)
    target: str = Field(default="admins", pattern="^(admins|all_active)$")
    dry_run: bool = False


def _infer_platform(requested: str, user_agent: str) -> str:
    norm = str(requested or "").strip().lower()
    if norm in _VALID_PLATFORMS:
        return norm
    ua = (user_agent or "").lower()
    if "iphone" in ua or "ipad" in ua:
        return "ios_pwa"
    if "android" in ua:
        return "android"
    if any(tok in ua for tok in ("macintosh", "mac os", "windows", "linux", "x11")):
        return "desktop"
    return "other"


def _infer_browser(requested: str, user_agent: str) -> str:
    clean = str(requested or "").strip()[:40]
    if clean:
        return clean
    ua = (user_agent or "").lower()
    if "edg/" in ua:
        return "Edge"
    if "firefox/" in ua or "fxios/" in ua:
        return "Firefox"
    if "samsungbrowser/" in ua:
        return "Samsung Internet"
    if "crios/" in ua or "chrome/" in ua:
        return "Chrome"
    if "safari/" in ua:
        return "Safari"
    return "Browser"


@router.get("/vapid-public-key")
async def get_vapid_public_key() -> dict[str, Any]:
    """Return the active URL-safe base64 VAPID public key for browser PushManager.subscribe()."""
    pair = await asyncio.to_thread(vapid_manager.get_or_create)
    return {
        "key_id": pair.key_id,
        "public_key": pair.public_key_b64url,
        "subject": pair.subject,
    }


@router.get("/subscriptions")
async def list_my_push_subscriptions(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    subs = await v7_db.afetch_all(
        """
        SELECT id, device_label, platform, browser, is_active, fail_count,
               last_push_at, last_error, created_at, updated_at
        FROM push_subscriptions
        WHERE user_id = ?
        ORDER BY is_active DESC, updated_at DESC
        """,
        (ctx.user_id,),
    )
    logs = await v7_db.afetch_all(
        """
        SELECT id, subscription_id, platform, title, status, http_status, error_message, created_at
        FROM push_delivery_logs
        WHERE user_id = ?
        ORDER BY created_at DESC LIMIT 20
        """,
        (ctx.user_id,),
    )
    by_platform = {"ios_pwa": 0, "android": 0, "desktop": 0, "other": 0}
    active_count = 0
    for s in subs:
        if bool(s["is_active"]):
            active_count += 1
            plat = str(s["platform"])
            by_platform[plat] = by_platform.get(plat, 0) + 1
    return {
        "subscriptions": subs,
        "active_count": active_count,
        "by_platform": by_platform,
        "recent_deliveries": logs,
    }


@router.post("/subscribe", status_code=status.HTTP_201_CREATED)
async def subscribe_push_device(
    payload: PushSubscribeRequest,
    request: Request,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    try:
        endpoint, p256dh, auth_b64 = validate_push_subscription_keys(
            payload.endpoint, payload.keys.p256dh, payload.keys.auth
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ua = request.headers.get("user-agent", "")
    plat = _infer_platform(payload.platform, ua)
    browser = _infer_browser(payload.browser, ua)
    device_label = payload.device_label.strip()[:80] or parse_device_label(ua)
    now = utc_now_iso()

    existing = await v7_db.afetch_one("SELECT * FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
    is_mine = existing is not None and str(existing["user_id"]) == ctx.user_id
    if existing is not None and not is_mine and not (
        hmac.compare_digest(str(existing["p256dh"]), p256dh) and hmac.compare_digest(str(existing["auth"]), auth_b64)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This browser push endpoint is already bound to another account.",
        )
    if not is_mine:
        max_devices = limit_of(ctx.user.get("max_push_devices_override"), await v7_db.aget_setting("max_push_devices_per_user", 10), 10)
        current_count = int(
            await v7_db.afetch_scalar(
                "SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ? AND is_active = 1",
                (ctx.user_id,),
                0,
            )
            or 0
        )
        if max_devices is not None and current_count >= max_devices:
            raise HTTPException(
                status_code=403,
                detail=f"Maximum active push device limit ({max_devices}) reached. Remove an old device first.",
            )
    if existing is not None:
        # A browser has one push address per site. Whoever signs in on it now gets the alerts there, and the
        # account before no longer does. Its secret keys have shown that the request comes from that browser.
        await v7_db.aexecute(
            """
            UPDATE push_subscriptions
            SET user_id = ?, p256dh = ?, auth = ?, device_label = ?, platform = ?, browser = ?,
                is_active = 1, fail_count = 0, last_error = '', updated_at = ?
            WHERE id = ?
            """,
            (ctx.user_id, p256dh, auth_b64, device_label, plat, browser, now, existing["id"]),
        )
        sub_id = str(existing["id"])
    else:
        sub_id = uuid4().hex
        await v7_db.aexecute(
            """
            INSERT INTO push_subscriptions (
                id, user_id, device_label, platform, browser, endpoint, p256dh, auth,
                is_active, fail_count, last_push_at, last_error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, '', ?, ?)
            """,
            (sub_id, ctx.user_id, device_label, plat, browser, endpoint, p256dh, auth_b64, now, now),
        )

    row = await v7_db.afetch_one(
        """
        SELECT id, device_label, platform, browser, is_active, fail_count,
               last_push_at, last_error, created_at, updated_at
        FROM push_subscriptions WHERE id = ?
        """,
        (sub_id,),
    )
    invalidate_live_v7_monitor_cache()
    return {"subscription": row}


@router.delete("/subscriptions/{sub_id}")
async def delete_push_subscription(
    sub_id: str,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    removed = await v7_db.aexecute(
        "DELETE FROM push_subscriptions WHERE id = ? AND user_id = ?",
        (sub_id, ctx.user_id),
    )
    if removed == 0:
        raise HTTPException(status_code=404, detail="Push subscription not found.")
    invalidate_live_v7_monitor_cache()
    return {"ok": True, "deleted_subscription_id": sub_id}


@router.post("/test")
async def send_test_push(
    payload: PushTestRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    alert = FlightAlertPayload(
        title=payload.title.strip() or "Plane Alerts — Push Active",
        body=payload.body.strip() or "Your device is ready for native aircraft push alerts.",
        kind="test",
        url="/settings/push",
        tag="pa-test-push",
        urgency="high",
        ttl_seconds=120,
    )
    result = await webpush_channel.send_to_user(
        ctx.user_id,
        alert,
        target_subscription_id=payload.subscription_id,
    )
    return {"ok": result.delivered > 0, "result": result.to_dict()}


@router.get("/legacy-telegram")
async def get_my_legacy_telegram(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    link = await v7_db.afetch_one(
        "SELECT telegram_user_id, telegram_username, enabled, linked_at, updated_at FROM legacy_telegram_links WHERE user_id = ?",
        (ctx.user_id,),
    )
    return {
        "linked": link is not None,
        "enabled": bool(link["enabled"]) if link else False,
        "link": link,
    }


@router.patch("/legacy-telegram")
async def toggle_my_legacy_telegram(
    payload: LegacyTelegramToggleRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    updated = await v7_db.aexecute(
        "UPDATE legacy_telegram_links SET enabled = ?, updated_at = ? WHERE user_id = ?",
        (1 if payload.enabled else 0, utc_now_iso(), ctx.user_id),
    )
    if updated == 0:
        raise HTTPException(
            status_code=404,
            detail="No Legacy Telegram account is linked to your profile yet.",
        )
    invalidate_live_v7_monitor_cache()
    return {"ok": True, "enabled": payload.enabled}


@admin_push_router.post("/broadcast")
async def admin_broadcast_push(
    payload: AdminBroadcastRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    """Send (or dry-run preview) an admin announcement push to admins or all active devices."""
    if payload.target == "admins":
        subs = await v7_db.afetch_all(
            """
            SELECT p.* FROM push_subscriptions p
            JOIN users u ON u.id = p.user_id
            WHERE p.is_active = 1 AND u.is_suspended = 0 AND u.role IN ('owner', 'admin')
            """
        )
    else:
        subs = await v7_db.afetch_all(
            """
            SELECT p.* FROM push_subscriptions p
            JOIN users u ON u.id = p.user_id
            WHERE p.is_active = 1 AND u.is_suspended = 0
            """
        )

    by_platform = {"ios_pwa": 0, "android": 0, "desktop": 0, "other": 0}
    for s in subs:
        plat = str(s.get("platform") or "other")
        by_platform[plat] = by_platform.get(plat, 0) + 1

    if payload.dry_run:
        return {
            "dry_run": True,
            "target": payload.target,
            "target_devices": len(subs),
            "by_platform": by_platform,
        }

    alert = FlightAlertPayload(
        title=payload.title.strip(),
        body=payload.body.strip(),
        kind="broadcast",
        url=payload.url.strip() or "/",
        tag=f"pa-broadcast-{uuid4().hex[:8]}",
        urgency="normal",
        ttl_seconds=3600,
    )
    # A dozen at a time, so that aircraft alerts still find room at the push services.
    room = asyncio.Semaphore(12)

    async def send(sub: dict[str, Any]) -> str:
        async with room:
            return (await webpush_channel.send_to_subscription(sub, alert))["status"]

    statuses = await asyncio.gather(*(send(sub) for sub in subs))
    delivered, expired = statuses.count("sent"), statuses.count("expired")
    failed = len(statuses) - delivered - expired

    await v7_db.awrite_audit(
        action="admin_broadcast_push",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="push_subscriptions",
        target_id=payload.target,
        ip_address=client_ip(request),
        details={
            "title": alert.title,
            "attempted": len(subs),
            "delivered": delivered,
            "expired": expired,
            "failed": failed,
        },
    )
    return {
        "dry_run": False,
        "target": payload.target,
        "attempted": len(subs),
        "delivered": delivered,
        "expired": expired,
        "failed": failed,
        "by_platform": by_platform,
    }
