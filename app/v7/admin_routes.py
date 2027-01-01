"""Unified Supercharged Admin & Combined Legacy Telegram Owner Dashboard APIs (v7.0)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import platform
import re
import shutil
import time
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.admin.auth import make_delegated_admin_token
from app.aircraft.ai_judge import ai_judge
from app.aircraft.api_keys import opensky_key_manager
from app.config import settings
from app.database import (
    locations_col,
    notification_history_col,
    preferences_col,
    system_status_col,
    users_col,
)
from app.intelligence.diagnostics_v6 import DEFAULT_DIAGNOSTIC_COLLECTOR_V6
from app.v7.api_access import api_access
from app.v7.auth_routes import _issue_verification_code
from app.v7.db import OneConnection, utc_now_iso, v7_db
from app.v7.live_bridge import invalidate_live_v7_monitor_cache
from app.v7.migration_v6 import import_telegram_profiles_to_v7_user, inspect_v6_legacy_summary
from app.v7.relay import relay_hub
from app.v7.security import (
    AuthContext,
    client_ip,
    generate_invite_code,
    require_admin,
    require_admin_csrf,
    require_owner_csrf,
    sanitize_user,
    secret_vault,
    sha256_hex,
    validate_timezone,
)
from app.version import VERSION
from app.worker.monitor import get_cycle_stats, get_provider_manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["v7-admin"])

_BOOT_TIME = time.time()
_VALID_EMAIL_MODES = {"local_smtp", "resend", "custom_smtp", "auto_failover", "cloudflare_worker"}
_VALID_EXPOSURE_MODES = {"lan_only", "lan_plus_cloud", "hosted"}
_VALID_PROVIDER_TYPES = {"local_smtp", "resend", "custom_smtp", "brevo", "cloudflare_worker"}
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?$")


class AdminSettingsPatch(BaseModel):
    public_signups_enabled: bool | None = None
    require_email_verification: bool | None = None
    invite_only_mode: bool | None = None
    allowed_email_domains: list[str] | None = None
    blocked_email_domains: list[str] | None = None
    max_users_cap: int | None = Field(default=None, ge=0, le=1_000_000)
    max_profiles_per_user: int | None = Field(default=None, ge=0, le=1_000_000)
    max_push_devices_per_user: int | None = Field(default=None, ge=0, le=1_000_000)
    max_nodes_per_user: int | None = Field(default=None, ge=0, le=1_000_000)
    maintenance_mode: bool | None = None
    maintenance_message: str | None = Field(default=None, max_length=300)
    read_only_lockdown: bool | None = None
    daily_summaries_global_enabled: bool | None = None
    community_relay_enabled: bool | None = None
    telegram_legacy_default_enabled: bool | None = None
    active_email_mode: str | None = None
    exposure_mode: str | None = None
    default_summary_local_time: str | None = None
    default_min_rarity_score: int | None = Field(default=None, ge=0, le=100)


class AdminUserPatch(BaseModel):
    role: str | None = Field(default=None, pattern="^(owner|admin|user)$")
    is_verified: bool | None = None
    is_suspended: bool | None = None
    suspended_reason: str | None = Field(default=None, max_length=240)
    display_name: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, max_length=64)
    max_profiles_override: int | None = Field(default=None, ge=0, le=1_000_000)
    max_push_devices_override: int | None = Field(default=None, ge=0, le=1_000_000)
    max_nodes_override: int | None = Field(default=None, ge=0, le=1_000_000)


class CreateInviteRequest(BaseModel):
    label: str = Field(default="", max_length=80)
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_hours: int | None = Field(default=168, ge=1, le=8760)


class TelegramControlsPatch(BaseModel):
    priority_enabled: bool | None = None
    delay_seconds: float | None = Field(default=None, ge=5.0, le=120.0)
    notifications_enabled: bool | None = None
    monitoring_enabled: bool | None = None
    radius_km: float | None = Field(default=None, ge=1.0, le=250.0)


class TelegramAdminAccessPatch(BaseModel):
    enabled: bool


class TelegramLinkRequest(BaseModel):
    v7_user_id: str = Field(..., min_length=8, max_length=64)
    telegram_user_id: int = Field(..., ge=1)
    telegram_username: str = Field(default="", max_length=64)
    enabled: bool = False
    import_profiles: bool = True


class TriageStatusPatch(BaseModel):
    status: str = Field(..., pattern="^(open|reviewed|solved|wont_fix)$")
    note: str = Field(default="", max_length=400)
    last_seen_at: str = Field(default="", max_length=64)


class EmailProviderCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    provider_type: str = Field(..., pattern="^(local_smtp|resend|custom_smtp|brevo|cloudflare_worker)$")
    priority: int = Field(default=10, ge=1, le=1000)
    enabled: bool = True
    from_email: str = Field(default="", max_length=254)
    from_name: str = Field(default="Plane Alerts", max_length=80)
    config: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, Any] = Field(default_factory=dict)
    daily_limit: int = Field(default=0, ge=0, le=1_000_000)


class EmailProviderPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    priority: int | None = Field(default=None, ge=1, le=1000)
    enabled: bool | None = None
    from_email: str | None = Field(default=None, max_length=254)
    from_name: str | None = Field(default=None, max_length=80)
    config: dict[str, Any] | None = None
    secrets: dict[str, Any] | None = None
    daily_limit: int | None = Field(default=None, ge=0, le=1_000_000)


def _clean_domains(domains: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in domains:
        d = str(raw or "").strip().lower().lstrip("@")
        if d and "." in d and d not in seen and len(d) <= 128:
            seen.add(d)
            out.append(d)
    return out


def _tg_controls(doc: dict[str, Any]) -> dict[str, Any]:
    raw = doc.get("admin_controls") or {}
    return {
        "priority_enabled": bool(raw.get("priority_enabled", False)),
        "delay_seconds": float(raw.get("delay_seconds", settings.poll_interval_seconds)),
        "notifications_enabled": bool(raw.get("notifications_enabled", True)),
    }


def _safe_provider_row(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize an email_providers row WITHOUT ever leaking encrypted_secrets."""
    try:
        cfg = json.loads(row.get("config_json") or "{}")
    except Exception:
        cfg = {}
    return {
        "id": row["id"],
        "owner_user_id": row.get("owner_user_id"),
        "name": row["name"],
        "provider_type": row["provider_type"],
        "priority": int(row["priority"]),
        "enabled": bool(row["enabled"]),
        "from_email": row.get("from_email") or "",
        "from_name": row.get("from_name") or "Plane Alerts",
        "config": cfg,
        "has_secrets": bool(row.get("encrypted_secrets")),
        "daily_limit": int(row.get("daily_limit") or 0),
        "sent_today": int(row.get("sent_today") or 0),
        "sent_today_date": row.get("sent_today_date") or "",
        "extras_today": int(row.get("extras_today") or 0),
        "paused_until": row.get("paused_until") or None,
        "last_error": row.get("last_error") or "",
        "last_success_at": row.get("last_success_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


# ── A. Unified Overview & KPIs ───────────────────────────────────────────────


def _midnight(zone: Any) -> str:
    """When today began for the person who looks."""
    try:
        here = ZoneInfo(str(zone or "UTC"))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        here = ZoneInfo("UTC")
    return datetime.now(here).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()


@router.get("/overview")
async def admin_unified_overview(ctx: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    await relay_hub.mark_silent_offline()
    midnight = _midnight(ctx.user.get("timezone"))
    cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()

    def _query_v7_metrics(conn: OneConnection) -> dict[str, Any]:
        u_total = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        u_verified = int(conn.execute("SELECT COUNT(*) FROM users WHERE is_verified = 1").fetchone()[0])
        u_suspended = int(conn.execute("SELECT COUNT(*) FROM users WHERE is_suspended = 1").fetchone()[0])
        u_owners = int(conn.execute("SELECT COUNT(*) FROM users WHERE role = 'owner'").fetchone()[0])
        u_admins = int(conn.execute("SELECT COUNT(*) FROM users WHERE role IN ('owner', 'admin')").fetchone()[0])
        u_active_today = int(
            conn.execute("SELECT COUNT(*) FROM users WHERE last_seen_at >= ?", (midnight,)).fetchone()[0]
        )

        p_total = int(conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0])
        p_active = int(conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE is_active = 1").fetchone()[0])
        p_stale = max(0, p_total - p_active)
        by_plat = {"ios_pwa": 0, "android": 0, "desktop": 0, "other": 0}
        for row in conn.execute(
            "SELECT platform, COUNT(*) AS cnt FROM push_subscriptions WHERE is_active = 1 GROUP BY platform"
        ).fetchall():
            key = str(row["platform"])
            by_plat[key] = int(row["cnt"])

        n_total = int(conn.execute("SELECT COUNT(*) FROM linked_nodes").fetchone()[0])
        n_online = int(conn.execute("SELECT COUNT(*) FROM linked_nodes WHERE is_online = 1").fetchone()[0])

        s_enabled = int(conn.execute("SELECT COUNT(*) FROM daily_summary_settings WHERE enabled = 1").fetchone()[0])
        s_total = int(conn.execute("SELECT COUNT(*) FROM daily_summaries").fetchone()[0])
        s_sent_24h = int(
            conn.execute(
                "SELECT COUNT(*) FROM daily_summaries WHERE created_at >= ? AND (push_status = 'sent' OR email_status = 'sent')",
                (cutoff_24h,),
            ).fetchone()[0]
        )
        s_failed_24h = int(
            conn.execute(
                "SELECT COUNT(*) FROM daily_summaries WHERE created_at >= ? AND (push_status = 'failed' OR email_status = 'failed')",
                (cutoff_24h,),
            ).fetchone()[0]
        )

        e_providers_enabled = int(
            conn.execute(
                "SELECT COUNT(*) FROM email_providers WHERE owner_user_id IS NULL AND enabled = 1"
            ).fetchone()[0]
        )
        e_sent_24h = int(
            conn.execute(
                "SELECT COUNT(*) FROM email_delivery_logs WHERE status = 'sent' AND created_at >= ?",
                (cutoff_24h,),
            ).fetchone()[0]
        )
        e_queued = int(
            conn.execute("SELECT COUNT(*) FROM email_delivery_logs WHERE status = 'queued'").fetchone()[0]
        )
        e_failed_24h = int(
            conn.execute(
                "SELECT COUNT(*) FROM email_delivery_logs WHERE status IN ('failed', 'bounced') AND created_at >= ?",
                (cutoff_24h,),
            ).fetchone()[0]
        )
        tg_linked = int(conn.execute("SELECT COUNT(*) FROM legacy_telegram_links").fetchone()[0])
        active_sessions = int(
            conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE revoked_at IS NULL AND expires_at > ?",
                (utc_now_iso(),),
            ).fetchone()[0]
        )

        return {
            "v7_users": {
                "total": u_total,
                "verified": u_verified,
                "unverified": max(0, u_total - u_verified),
                "suspended": u_suspended,
                "owners": u_owners,
                "admins": u_admins,
                "active_today": u_active_today,
                "active_sessions": active_sessions,
            },
            "push_devices": {
                "total": p_total,
                "active": p_active,
                "stale": p_stale,
                "by_platform": by_plat,
            },
            "linked_nodes": {
                "total": n_total,
                "online": n_online,
                "offline": max(0, n_total - n_online),
            },
            "daily_summaries": {
                "enabled_users": s_enabled,
                "total_generated": s_total,
                "sent_24h": s_sent_24h,
                "failed_24h": s_failed_24h,
            },
            "email": {
                "providers_enabled": e_providers_enabled,
                "sent_24h": e_sent_24h,
                "queued": e_queued,
                "failed_24h": e_failed_24h,
            },
            "telegram_linked_to_v7": tg_linked,
        }

    metrics, sys_cfg, migrations, db_bytes = await v7_db.aread(lambda books: (
        _query_v7_metrics(books),
        books.get_all_settings(),
        books.fetch_all("SELECT version, name, applied_at FROM schema_migrations ORDER BY version ASC"),
        v7_db.db_size_bytes(),
    ))
    metrics["email"]["active_email_mode"] = sys_cfg.get("active_email_mode", "local_smtp")

    # Combine legacy Telegram Owner Dashboard stats non-destructively
    legacy_tg = await inspect_v6_legacy_summary()
    total_notifications = 0
    try:
        total_notifications = int(await notification_history_col().count_documents({}))
    except Exception:
        pass
    legacy_tg["linked_to_v7_users"] = metrics.pop("telegram_linked_to_v7")
    legacy_tg["total_notifications"] = total_notifications

    cycle_stats = get_cycle_stats()
    if int(cycle_stats.get("total_cycles", 0) or 0) == 0:
        try:
            doc = await system_status_col().find_one({"_id": "monitor_worker"})
            if doc:
                cycle_stats = {
                    "last_cycle_time": doc.get("last_cycle_time", 0.0),
                    "last_cycle_duration_ms": doc.get("last_cycle_duration_ms", 0.0),
                    "total_cycles": doc.get("total_cycles", 0),
                }
        except Exception:
            pass

    disk_free_gb = None
    disk_total_gb = None
    try:
        usage = shutil.disk_usage(str(v7_db.path.parent))
        disk_free_gb = round(usage.free / (1024**3), 2)
        disk_total_gb = round(usage.total / (1024**3), 2)
    except OSError:
        pass

    opensky_status = opensky_key_manager.get_status()

    return {
        "actor": sanitize_user(ctx.user),
        "version": VERSION,
        **metrics,
        "legacy_telegram": legacy_tg,
        "system": {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "uptime_seconds": round(time.time() - _BOOT_TIME, 1),
            "v7_db_size_bytes": db_bytes,
            "v7_db_size_mb": round(db_bytes / (1024 * 1024), 3),
            "ssd_free_gb": disk_free_gb,
            "ssd_total_gb": disk_total_gb,
            "applied_migrations": migrations,
            "worker_cycle_stats": cycle_stats,
            "ai_status": ai_judge.get_usage_report(),
            "opensky_keys": {
                "total_keys": opensky_status.total_keys,
                "active_key_index": opensky_status.active_key_index,
                "all_exhausted": opensky_status.all_exhausted,
            },
        },
        "settings_snapshot": {
            "public_signups_enabled": sys_cfg.get("public_signups_enabled", True),
            "require_email_verification": sys_cfg.get("require_email_verification", True),
            "invite_only_mode": sys_cfg.get("invite_only_mode", False),
            "maintenance_mode": sys_cfg.get("maintenance_mode", False),
            "read_only_lockdown": sys_cfg.get("read_only_lockdown", False),
            "exposure_mode": sys_cfg.get("exposure_mode", "lan_only"),
            "community_relay_enabled": sys_cfg.get("community_relay_enabled", True),
            "daily_summaries_global_enabled": sys_cfg.get("daily_summaries_global_enabled", True),
            "active_email_mode": sys_cfg.get("active_email_mode", "local_smtp"),
        },
    }


# ── B. Global Fuzzy Search ───────────────────────────────────────────────────


@router.get("/search")
async def admin_global_search(
    q: str = Query(..., min_length=1, max_length=100),
    scope: str = Query(default="all", pattern="^(all|users|telegram|devices|nodes|emails|audit)$"),
    limit: int = Query(default=20, ge=1, le=50),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    needle = q.strip()
    like = f"%{needle}%"
    results: dict[str, Any] = {"query": needle, "scope": scope}

    if scope in {"all", "users"}:
        rows = await v7_db.afetch_all(
            """
            SELECT * FROM users
            WHERE email LIKE ? OR username LIKE ? OR display_name LIKE ? OR id LIKE ?
            ORDER BY created_at DESC LIMIT ?
            """,
            (like, like, like, like, limit),
        )
        results["users"] = [sanitize_user(r) for r in rows]

    if scope in {"all", "devices"}:
        results["devices"] = await v7_db.afetch_all(
            """
            SELECT p.id, p.user_id, u.username, u.email, p.device_label, p.platform,
                   p.browser, p.is_active, p.fail_count, p.last_push_at, p.created_at
            FROM push_subscriptions p
            JOIN users u ON u.id = p.user_id
            WHERE p.device_label LIKE ? OR p.platform LIKE ? OR p.browser LIKE ?
               OR u.username LIKE ? OR u.email LIKE ?
            ORDER BY p.updated_at DESC LIMIT ?
            """,
            (like, like, like, like, like, limit),
        )

    if scope in {"all", "nodes"}:
        results["nodes"] = await v7_db.afetch_all(
            """
            SELECT n.id, n.user_id, u.username, n.node_name, n.lan_url,
                   n.exposure_mode, n.app_version, n.is_online, n.last_heartbeat_at
            FROM linked_nodes n
            LEFT JOIN users u ON u.id = n.user_id
            WHERE n.node_name LIKE ? OR n.lan_url LIKE ? OR COALESCE(u.username, '') LIKE ?
            ORDER BY n.updated_at DESC LIMIT ?
            """,
            (like, like, like, limit),
        )

    if scope in {"all", "emails"}:
        results["emails"] = await v7_db.afetch_all(
            """
            SELECT id, user_id, recipient_email, purpose, subject, provider_type,
                   status, error_message, attempts, created_at, sent_at
            FROM email_delivery_logs
            WHERE recipient_email LIKE ? OR subject LIKE ? OR purpose LIKE ? OR status LIKE ?
            ORDER BY created_at DESC LIMIT ?
            """,
            (like, like, like, like, limit),
        )

    if scope in {"all", "audit"}:
        results["audit"] = await v7_db.afetch_all(
            """
            SELECT id, actor_user_id, actor_label, action, target_type, target_id,
                   ip_address, details_json, created_at
            FROM audit_logs
            WHERE action LIKE ? OR actor_label LIKE ? OR target_id LIKE ? OR details_json LIKE ?
            ORDER BY created_at DESC LIMIT ?
            """,
            (like, like, like, like, limit),
        )

    if scope in {"all", "telegram"}:
        tg_items: list[dict[str, Any]] = []
        try:
            tg_needle = needle.lstrip("@")
            escaped = re.escape(tg_needle)
            clauses: list[dict[str, Any]] = [
                {"username": {"$regex": escaped, "$options": "i"}},
                {"first_name": {"$regex": escaped, "$options": "i"}},
            ]
            if tg_needle.isdigit():
                clauses.append({"user_id": int(tg_needle)})
            cursor = users_col().find({"$or": clauses}).limit(limit)
            async for doc in cursor:
                tg_items.append(
                    {
                        "user_id": int(doc["user_id"]),
                        "username": doc.get("username", ""),
                        "first_name": doc.get("first_name", ""),
                        "setup_complete": bool(doc.get("setup_complete", False)),
                        "is_admin": bool(doc.get("is_admin", False)),
                        "controls": _tg_controls(doc),
                    }
                )
        except Exception:
            pass
        results["telegram"] = tg_items

    return results


# ── C. Dynamic System Settings & Access Controls ─────────────────────────────


@router.get("/settings")
async def admin_get_settings(_: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    return {"settings": await v7_db.aget_all_settings()}


@router.patch("/settings")
async def admin_patch_settings(
    patch: AdminSettingsPatch,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    raw = patch.model_dump(exclude_none=True)
    if not raw:
        return {"settings": await v7_db.aget_all_settings()}

    if "active_email_mode" in raw and raw["active_email_mode"] not in _VALID_EMAIL_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid active_email_mode: {raw['active_email_mode']}")
    if "exposure_mode" in raw and raw["exposure_mode"] not in _VALID_EXPOSURE_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid exposure_mode: {raw['exposure_mode']}")
    if "default_summary_local_time" in raw:
        m_time = _HHMM_RE.fullmatch(str(raw["default_summary_local_time"]).strip())
        if not m_time:
            raise HTTPException(status_code=400, detail="default_summary_local_time must be HH:MM (24-hour).")
        raw["default_summary_local_time"] = f"{m_time.group(1)}:{m_time.group(2)}"
    if "allowed_email_domains" in raw:
        raw["allowed_email_domains"] = _clean_domains(raw["allowed_email_domains"])
    if "blocked_email_domains" in raw:
        raw["blocked_email_domains"] = _clean_domains(raw["blocked_email_domains"])

    before = await v7_db.aget_all_settings()
    updated = await v7_db.aset_settings(raw, actor_user_id=ctx.user_id)
    diff = {k: {"from": before.get(k), "to": updated.get(k)} for k in raw if before.get(k) != updated.get(k)}
    if diff:
        await v7_db.awrite_audit(
            action="admin_update_settings",
            actor_user_id=ctx.user_id,
            actor_label=ctx.actor_label,
            target_type="system_settings",
            target_id="global",
            ip_address=client_ip(request),
            details={"changes": diff},
        )
    return {"settings": updated, "changed_keys": sorted(diff.keys())}


# ── D. v7 User Management & Inspector ────────────────────────────────────────


@router.get("/users")
async def admin_list_users(
    q: str = Query(default="", max_length=100),
    role: str = Query(default="", max_length=16),
    verified: bool | None = Query(default=None),
    suspended: bool | None = Query(default=None),
    sort: str = Query(default="created_at", pattern="^(created_at|last_login_at|username|email)$"),
    limit: int = Query(default=25, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000_000),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(u.email LIKE ? OR u.username LIKE ? OR u.display_name LIKE ? OR u.id LIKE ?)")
        params.extend([like, like, like, like])
    if role.strip():
        where.append("u.role = ?")
        params.append(role.strip().lower())
    if verified is not None:
        where.append("u.is_verified = ?")
        params.append(1 if verified else 0)
    if suspended is not None:
        where.append("u.is_suspended = ?")
        params.append(1 if suspended else 0)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    order_map = {
        "created_at": "u.created_at DESC",
        "last_login_at": "COALESCE(u.last_login_at, '') DESC",
        "username": "u.username ASC",
        "email": "u.email ASC",
    }
    order_sql = order_map[sort]

    total = int(await v7_db.afetch_scalar(f"SELECT COUNT(*) FROM users u {where_sql}", tuple(params), 0) or 0)
    rows = await v7_db.afetch_all(
        f"""
        SELECT
            u.*,
            (SELECT COUNT(*) FROM push_subscriptions p WHERE p.user_id = u.id AND p.is_active = 1) AS active_push_devices,
            (SELECT COUNT(*) FROM linked_nodes n WHERE n.user_id = u.id) AS linked_nodes_count,
            (SELECT COUNT(*) FROM user_profiles pr WHERE pr.user_id = u.id) AS profiles_count,
            (SELECT telegram_user_id FROM legacy_telegram_links tl WHERE tl.user_id = u.id) AS telegram_user_id
        FROM users u
        {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?
        """,
        tuple(params + [limit, offset]),
    )
    items = []
    for row in rows:
        item = sanitize_user(row)
        item["active_push_devices"] = int(row.get("active_push_devices") or 0)
        item["linked_nodes_count"] = int(row.get("linked_nodes_count") or 0)
        item["profiles_count"] = int(row.get("profiles_count") or 0)
        item["telegram_user_id"] = row.get("telegram_user_id")
        items.append(item)

    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }


@router.get("/users/{user_id}")
async def admin_inspect_user(
    user_id: str,
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    user = await v7_db.afetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    sessions = await v7_db.afetch_all(
        """
        SELECT id, ip_address, device_label, created_at, last_seen_at, expires_at, revoked_at
        FROM sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 20
        """,
        (user_id,),
    )
    devices = await v7_db.afetch_all(
        """
        SELECT id, device_label, platform, browser, is_active, fail_count, last_push_at, last_error, created_at
        FROM push_subscriptions WHERE user_id = ? ORDER BY updated_at DESC
        """,
        (user_id,),
    )
    nodes = await v7_db.afetch_all(
        """
        SELECT id, node_name, lan_url, exposure_mode, app_version, is_online, last_heartbeat_at, created_at
        FROM linked_nodes WHERE user_id = ? ORDER BY updated_at DESC
        """,
        (user_id,),
    )
    profiles = await v7_db.afetch_all(
        "SELECT * FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC",
        (user_id,),
    )
    rarity = await v7_db.afetch_one("SELECT * FROM user_rarity_settings WHERE user_id = ?", (user_id,))
    summary_cfg = await v7_db.afetch_one("SELECT * FROM daily_summary_settings WHERE user_id = ?", (user_id,))
    recent_summaries = await v7_db.afetch_all(
        """
        SELECT id, local_date, plane_count, push_status, email_status, email_provider_used, created_at
        FROM daily_summaries WHERE user_id = ? ORDER BY local_date DESC LIMIT 14
        """,
        (user_id,),
    )
    tg_link = await v7_db.afetch_one(
        "SELECT telegram_user_id, telegram_username, enabled, linked_at FROM legacy_telegram_links WHERE user_id = ?",
        (user_id,),
    )
    return {
        "user": sanitize_user(user),
        "sessions": sessions,
        "push_devices": devices,
        "linked_nodes": nodes,
        "profiles": profiles,
        "rarity_settings": rarity,
        "daily_summary_settings": summary_cfg,
        "recent_summaries": recent_summaries,
        "legacy_telegram": tg_link,
    }


def _keep_an_owner(books: OneConnection, refusal: str) -> None:
    """Raises, which takes the change back, when it would leave the server without an owner."""
    if not books.fetch_scalar("SELECT EXISTS (SELECT 1 FROM users WHERE role = 'owner')"):
        raise HTTPException(status_code=409, detail=refusal)


def _switch_stations_off(books: OneConnection, user_id: str) -> list[str]:
    books.execute("UPDATE linked_nodes SET is_online = 0, updated_at = ? WHERE user_id = ?", (utc_now_iso(), user_id))
    return [str(row["id"]) for row in books.fetch_all("SELECT id FROM linked_nodes WHERE user_id = ?", (user_id,))]


@router.patch("/users/{user_id}")
async def admin_update_user(
    user_id: str,
    patch: AdminUserPatch,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    target = await v7_db.afetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    values = patch.model_dump(exclude_unset=True)
    if not values:
        return {"user": sanitize_user(target)}

    # Protect owner accounts from non-owner edits
    if target["role"] == "owner" and not ctx.is_owner:
        raise HTTPException(status_code=403, detail="Only an owner can modify another owner account.")

    if "role" in values and values["role"] != target["role"]:
        if not ctx.is_owner:
            raise HTTPException(status_code=403, detail="Only an owner can change user roles.")

    if values.get("is_suspended") is True and user_id == ctx.user_id:
        raise HTTPException(status_code=409, detail="You cannot suspend your own account.")

    if "timezone" in values and values["timezone"] is not None:
        try:
            values["timezone"] = validate_timezone(values["timezone"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    now = utc_now_iso()
    sets: list[str] = []
    params: list[Any] = []
    for col in (
        "role",
        "is_verified",
        "is_suspended",
        "suspended_reason",
        "display_name",
        "timezone",
        "max_profiles_override",
        "max_push_devices_override",
        "max_nodes_override",
    ):
        if col in values and (values[col] is not None or col.endswith("_override")):
            val = values[col]
            if col in {"is_verified", "is_suspended"}:
                val = 1 if val else 0
            sets.append(f"{col} = ?")
            params.append(val)

    sets.append("updated_at = ?")
    params.append(now)
    params.append(user_id)

    def save(books: OneConnection) -> list[str]:
        """Returns the stations to disconnect."""
        books.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", tuple(params))
        if target["role"] == "owner":
            _keep_an_owner(books, "Cannot demote the last remaining owner.")
        if values.get("is_suspended") is not True:
            return []
        books.execute("UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL", (now, user_id))
        return _switch_stations_off(books, user_id)

    for node_id in await v7_db.awrite(save):
        await relay_hub.disconnect_node(node_id, reason="Account suspended")
    invalidate_live_v7_monitor_cache()
    api_access.forget(user_id)

    await v7_db.awrite_audit(
        action="admin_update_user",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=user_id,
        ip_address=client_ip(request),
        details={"updates": values},
    )
    refreshed = await v7_db.afetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
    assert refreshed is not None
    return {"user": sanitize_user(refreshed)}


@router.post("/users/{user_id}/revoke-sessions")
async def admin_revoke_user_sessions(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    target = await v7_db.afetch_one("SELECT id, role FROM users WHERE id = ?", (user_id,))
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
    if target["role"] == "owner" and not ctx.is_owner:
        raise HTTPException(status_code=403, detail="Only an owner can revoke owner sessions.")

    revoked = await v7_db.aexecute(
        "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (utc_now_iso(), user_id),
    )
    await v7_db.awrite_audit(
        action="admin_revoke_user_sessions",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=user_id,
        ip_address=client_ip(request),
        details={"revoked_count": revoked},
    )
    return {"ok": True, "revoked_sessions": revoked}


@router.post("/users/{user_id}/trigger-password-reset")
async def admin_trigger_password_reset(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    target = await v7_db.afetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
    _, delivery = await _issue_verification_code(
        user_id=str(target["id"]),
        email=str(target["email"]),
        username=str(target["username"]),
        purpose="password_reset",
    )
    if delivery["status"] == "failed":
        raise HTTPException(status_code=502, detail=f"The code could not be sent: {delivery.get('error') or 'unknown reason'}")
    await v7_db.awrite_audit(
        action="admin_trigger_password_reset",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=user_id,
        ip_address=client_ip(request),
    )
    return {"ok": True, "email_delivery": delivery}


@router.delete("/users/{user_id}")
async def admin_delete_user(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    if user_id == ctx.user_id:
        raise HTTPException(status_code=409, detail="You cannot delete your own account.")
    target = await v7_db.afetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
    if target["role"] in {"owner", "admin"} and not ctx.is_owner:
        raise HTTPException(status_code=403, detail="Only an owner can delete admin or owner accounts.")

    def remove(books: OneConnection) -> list[str]:
        """Returns the stations to disconnect."""
        stations = _switch_stations_off(books, user_id)
        # The logs outlive the account. What happened stays, who it was does not.
        books.execute("DELETE FROM email_delivery_logs WHERE user_id = ? OR lower(recipient_email) = lower(?)", (user_id, target["email"]))
        books.execute("UPDATE audit_logs SET actor_label = 'deleted account', ip_address = '', details_json = '{}' WHERE actor_user_id = ?", (user_id,))
        books.execute("UPDATE audit_logs SET details_json = '{}' WHERE target_id = ?", (user_id,))
        books.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if target["role"] == "owner":
            _keep_an_owner(books, "Cannot delete the last remaining owner.")
        return stations

    for node_id in await v7_db.awrite(remove):
        await relay_hub.disconnect_node(node_id, reason="Account deleted")
    invalidate_live_v7_monitor_cache()
    api_access.forget(user_id)
    await v7_db.awrite_audit(
        action="admin_delete_user",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=user_id,
        ip_address=client_ip(request),  # no name or address: the person asked for them to be gone
    )
    return {"ok": True, "deleted_user_id": user_id}


# ── E. Invite Codes ──────────────────────────────────────────────────────────


@router.get("/invites")
async def admin_list_invites(_: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    rows = await v7_db.afetch_all(
        """
        SELECT i.id, i.code_prefix, i.label, i.max_uses, i.used_count,
               i.created_by_user_id, u.username AS created_by_username,
               i.expires_at, i.revoked_at, i.created_at
        FROM invite_codes i
        LEFT JOIN users u ON u.id = i.created_by_user_id
        ORDER BY i.created_at DESC LIMIT 200
        """
    )
    return {"invites": rows}


@router.post("/invites", status_code=status.HTTP_201_CREATED)
async def admin_create_invite(
    payload: CreateInviteRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    full_code, prefix = generate_invite_code()
    invite_id = uuid4().hex
    now = datetime.now(timezone.utc)
    expires_iso = (now + timedelta(hours=payload.expires_in_hours)).isoformat() if payload.expires_in_hours else None

    await v7_db.aexecute(
        """
        INSERT INTO invite_codes (
            id, code_hash, code_prefix, label, max_uses, used_count,
            created_by_user_id, expires_at, revoked_at, created_at
        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, NULL, ?)
        """,
        (
            invite_id,
            sha256_hex(full_code),
            prefix,
            payload.label.strip(),
            payload.max_uses,
            ctx.user_id,
            expires_iso,
            now.isoformat(),
        ),
    )
    await v7_db.awrite_audit(
        action="admin_create_invite",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="invite_code",
        target_id=invite_id,
        ip_address=client_ip(request),
        details={"prefix": prefix, "max_uses": payload.max_uses, "label": payload.label.strip()},
    )
    return {
        "id": invite_id,
        "code": full_code,  # Returned ONCE at creation time
        "code_prefix": prefix,
        "label": payload.label.strip(),
        "max_uses": payload.max_uses,
        "expires_at": expires_iso,
    }


@router.delete("/invites/{invite_id}")
async def admin_revoke_invite(
    invite_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    updated = await v7_db.aexecute(
        "UPDATE invite_codes SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
        (utc_now_iso(), invite_id),
    )
    if updated == 0:
        raise HTTPException(status_code=404, detail="Active invite code not found.")
    await v7_db.awrite_audit(
        action="admin_revoke_invite",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="invite_code",
        target_id=invite_id,
        ip_address=client_ip(request),
    )
    return {"ok": True, "revoked_invite_id": invite_id}


# ── F. Combined Legacy Telegram Owner Dashboard APIs ─────────────────────────


@router.get("/telegram/users")
async def admin_telegram_users(
    search: str = Query(default="", max_length=80),
    limit: int = Query(default=25, ge=5, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000_000),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    needle = search.strip().lstrip("@")
    query: dict[str, Any] = {}
    if needle:
        escaped = re.escape(needle)
        clauses: list[dict[str, Any]] = [
            {"username": {"$regex": f"^{escaped}", "$options": "i"}},
            {"first_name": {"$regex": escaped, "$options": "i"}},
        ]
        if needle.isdigit():
            clauses.append({"user_id": int(needle)})
        query = {"$or": clauses}

    try:
        total = int(await users_col().count_documents(query))
        cursor = (
            users_col()
            .find(query)
            .sort([("admin_controls.priority_enabled", -1), ("last_active", -1), ("created_at", -1)])
            .skip(offset)
            .limit(limit)
        )
        docs = [doc async for doc in cursor]
    except Exception as exc:
        logger.debug("Legacy Telegram users query failed: %s", exc)
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}

    ids = [int(doc["user_id"]) for doc in docs]
    locations: dict[int, dict[str, Any]] = {}
    preferences: dict[int, dict[str, Any]] = {}
    if ids:
        async for loc in locations_col().find({"user_id": {"$in": ids}}):
            locations[int(loc["user_id"])] = loc
        async for pref in preferences_col().find({"user_id": {"$in": ids}}):
            preferences[int(pref["user_id"])] = pref

    links_by_tg: dict[int, dict[str, Any]] = {}
    if ids:
        placeholders = ",".join("?" for _ in ids)
        for row in await v7_db.afetch_all(
            f"""
            SELECT tl.telegram_user_id, tl.user_id, tl.enabled, u.username, u.email
            FROM legacy_telegram_links tl
            JOIN users u ON u.id = tl.user_id
            WHERE tl.telegram_user_id IN ({placeholders})
            """,
            tuple(ids),
        ):
            links_by_tg[int(row["telegram_user_id"])] = row

    items: list[dict[str, Any]] = []
    for doc in docs:
        uid = int(doc["user_id"])
        loc = locations.get(uid) or {}
        pref = preferences.get(uid) or {}
        items.append(
            {
                "user_id": uid,
                "username": doc.get("username", ""),
                "first_name": doc.get("first_name", ""),
                "setup_complete": bool(doc.get("setup_complete", False)),
                "is_admin": bool(doc.get("is_admin", False)),
                "created_at": str(doc.get("created_at", "")),
                "last_active": str(doc.get("last_active", "")),
                "location": {
                    "latitude": loc.get("latitude"),
                    "longitude": loc.get("longitude"),
                    "radius_km": float(loc.get("radius_km", settings.default_radius_km)),
                },
                "preferences": {
                    "selected_categories": pref.get("selected_categories", []),
                    "custom_aircraft": pref.get("custom_aircraft", []),
                },
                "controls": _tg_controls(doc),
                "v7_link": links_by_tg.get(uid),
            }
        )

    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
        "search": search,
    }


@router.patch("/telegram/users/{tg_user_id}/controls")
async def admin_update_telegram_controls(
    tg_user_id: int,
    patch: TelegramControlsPatch,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    user = await users_col().find_one({"user_id": tg_user_id})
    if not user:
        raise HTTPException(status_code=404, detail="Legacy Telegram user not found.")

    values = patch.model_dump(exclude_none=True)
    user_set: dict[str, Any] = {}
    if "priority_enabled" in values:
        user_set["admin_controls.priority_enabled"] = bool(values["priority_enabled"])
    if "delay_seconds" in values:
        user_set["admin_controls.delay_seconds"] = float(values["delay_seconds"])
    if "notifications_enabled" in values:
        user_set["admin_controls.notifications_enabled"] = bool(values["notifications_enabled"])
    if "monitoring_enabled" in values:
        user_set["setup_complete"] = bool(values["monitoring_enabled"])

    if user_set:
        await users_col().update_one({"user_id": tg_user_id}, {"$set": user_set})

    if "radius_km" in values:
        res = await locations_col().update_one(
            {"user_id": tg_user_id},
            {"$set": {"radius_km": float(values["radius_km"])}},
        )
        if res.matched_count == 0:
            raise HTTPException(status_code=409, detail="Telegram user has no saved location yet.")

    await v7_db.awrite_audit(
        action="telegram_update_controls",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="telegram_user",
        target_id=str(tg_user_id),
        ip_address=client_ip(request),
        details=values,
    )
    updated = await users_col().find_one({"user_id": tg_user_id}) or user
    loc = await locations_col().find_one({"user_id": tg_user_id}) or {}
    return {
        "user_id": tg_user_id,
        "setup_complete": bool(updated.get("setup_complete", False)),
        "controls": _tg_controls(updated),
        "radius_km": float(loc.get("radius_km", settings.default_radius_km)),
    }


@router.post("/telegram/users/{tg_user_id}/reset-controls")
async def admin_reset_telegram_controls(
    tg_user_id: int,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    user = await users_col().find_one({"user_id": tg_user_id})
    if not user:
        raise HTTPException(status_code=404, detail="Legacy Telegram user not found.")
    await users_col().update_one({"user_id": tg_user_id}, {"$unset": {"admin_controls": ""}})
    await v7_db.awrite_audit(
        action="telegram_reset_controls",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="telegram_user",
        target_id=str(tg_user_id),
        ip_address=client_ip(request),
    )
    return {
        "user_id": tg_user_id,
        "controls": {
            "priority_enabled": False,
            "delay_seconds": float(settings.poll_interval_seconds),
            "notifications_enabled": True,
        },
    }


@router.post("/telegram/users/{tg_user_id}/admin-access")
async def admin_set_telegram_delegated_access(
    tg_user_id: int,
    patch: TelegramAdminAccessPatch,
    request: Request,
    ctx: AuthContext = Depends(require_owner_csrf),
) -> dict[str, Any]:
    user = await users_col().find_one({"user_id": tg_user_id})
    if not user:
        raise HTTPException(status_code=404, detail="Legacy Telegram user not found.")
    await users_col().update_one(
        {"user_id": tg_user_id},
        {"$set": {"is_admin": bool(patch.enabled), "admin_access_updated_at": datetime.now(timezone.utc)}},
    )
    token = None
    if patch.enabled and settings.admin_password.strip():
        token = make_delegated_admin_token(tg_user_id)
    await v7_db.awrite_audit(
        action="telegram_grant_admin" if patch.enabled else "telegram_revoke_admin",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="telegram_user",
        target_id=str(tg_user_id),
        ip_address=client_ip(request),
    )
    return {
        "user_id": tg_user_id,
        "username": user.get("username", ""),
        "enabled": bool(patch.enabled),
        "token": token,
    }


@router.post("/telegram/link")
async def admin_link_telegram_user(
    payload: TelegramLinkRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    target = await v7_db.afetch_one("SELECT id, username FROM users WHERE id = ?", (payload.v7_user_id,))
    if not target:
        raise HTTPException(status_code=404, detail="v7 user not found.")

    now = utc_now_iso()
    try:
        await v7_db.aexecute(
            """
            INSERT INTO legacy_telegram_links (
                user_id, telegram_user_id, telegram_username, enabled, linked_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                telegram_user_id = excluded.telegram_user_id,
                telegram_username = excluded.telegram_username,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (
                payload.v7_user_id,
                payload.telegram_user_id,
                payload.telegram_username.strip().lstrip("@"),
                1 if payload.enabled else 0,
                now,
                now,
            ),
        )
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"Could not link Telegram account (may already be linked): {exc}") from exc

    import_result = {"imported_profiles": 0, "skipped_duplicates": 0}
    if payload.import_profiles:
        import_result = await import_telegram_profiles_to_v7_user(
            v7_user_id=payload.v7_user_id,
            telegram_user_id=payload.telegram_user_id,
            db=v7_db,
        )

    await v7_db.awrite_audit(
        action="telegram_link_account",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=payload.v7_user_id,
        ip_address=client_ip(request),
        details={"telegram_user_id": payload.telegram_user_id, **import_result},
    )
    return {"ok": True, "v7_user_id": payload.v7_user_id, "telegram_user_id": payload.telegram_user_id, **import_result}


@router.delete("/telegram/link/{user_id}")
async def admin_unlink_telegram_user(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    removed = await v7_db.aexecute("DELETE FROM legacy_telegram_links WHERE user_id = ?", (user_id,))
    if removed == 0:
        raise HTTPException(status_code=404, detail="No Telegram link found for that user.")
    await v7_db.awrite_audit(
        action="telegram_unlink_account",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=user_id,
        ip_address=client_ip(request),
    )
    return {"ok": True}


@router.get("/telegram/notifications")
async def admin_telegram_notifications(
    limit: int = Query(default=50, ge=1, le=200),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    try:
        cursor = notification_history_col().find({}).sort("notified_at", -1).limit(limit)
        async for doc in cursor:
            results.append(
                {
                    "user_id": doc.get("user_id"),
                    "aircraft_icao24": doc.get("aircraft_icao24", ""),
                    "aircraft_type": doc.get("aircraft_type", ""),
                    "distance_km": doc.get("distance_km"),
                    "notified_at": str(doc.get("notified_at", "")),
                    "cooldown_until": str(doc.get("cooldown_until", "")),
                }
            )
    except Exception:
        pass
    return {"items": results}


# ── G. Combined Flight-Ops, Prediction Lab & Diagnostics ─────────────────────


@router.get("/ops/providers")
async def admin_ops_providers(_: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    pm = get_provider_manager()
    opensky = opensky_key_manager.get_status()
    return {
        "providers": pm.get_all_provider_status(),
        "ai_usage": ai_judge.get_usage_report(),
        "opensky_keys": {
            "total_keys": opensky.total_keys,
            "active_key_index": opensky.active_key_index,
            "all_exhausted": opensky.all_exhausted,
            "keys": opensky.keys,
        },
    }


@router.get("/ops/diagnostics-v6")
async def admin_ops_diagnostics_v6(
    limit: int = Query(default=50, ge=1, le=200),
    final_decision: str = Query(default="", max_length=40),
    terrain_los_status: str = Query(default="", max_length=24),
    airport_classification: str = Query(default="", max_length=32),
    stable_reason_code: str = Query(default="", max_length=80),
    has_feedback: bool | None = Query(default=None),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    collector = DEFAULT_DIAGNOSTIC_COLLECTOR_V6
    dec_f = final_decision.strip().lower()
    ter_f = terrain_los_status.strip().lower()
    apt_f = airport_classification.strip().upper()
    code_f = stable_reason_code.strip().upper()

    matched: list[dict[str, Any]] = []
    for rec in reversed(collector.list_records()):
        if dec_f and rec.final_decision.lower() != dec_f:
            continue
        if ter_f and rec.terrain_los_status.lower() != ter_f:
            continue
        if apt_f and rec.airport_classification.upper() != apt_f:
            continue
        if code_f and rec.stable_reason_code.upper() != code_f:
            continue
        if has_feedback is True and not rec.user_feedback:
            continue
        if has_feedback is False and rec.user_feedback:
            continue
        matched.append(rec.to_dict())

    return {
        "version": VERSION,
        "summary": collector.summary_snapshot(),
        "matched_total": len(matched),
        "limit": limit,
        "items": matched[:limit],
    }


@router.get("/ops/prediction-lab/queue")
async def admin_ops_prediction_lab_queue(
    priority_band: str | None = Query(default=None, max_length=32),
    include_closed: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    from app.prediction_lab_triage_v61 import build_triage_queue
    from app.storage_protocol_v61 import last_protocol_report

    queue = await asyncio.to_thread(build_triage_queue, include_closed=include_closed)
    items = list(queue.get("issues") or [])
    if priority_band:
        band_norm = priority_band.strip().upper()
        items = [it for it in items if str(it.get("priority_band") or "").upper() == band_norm]
    queue["issues"] = items[:limit]
    queue["storage_protocol"] = last_protocol_report()
    queue["version"] = VERSION
    return queue


@router.post("/ops/prediction-lab/issues/{issue_id}/status")
async def admin_ops_prediction_lab_issue_status(
    issue_id: str,
    patch: TriageStatusPatch,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    from app.prediction_lab_triage_v61 import update_issue_triage_status

    if not re.fullmatch(r"iss-[0-9a-f]{8,32}", issue_id.strip()):
        raise HTTPException(status_code=400, detail="Invalid Prediction Lab issue_id.")
    updated = await asyncio.to_thread(
        update_issue_triage_status,
        issue_id.strip(),
        patch.status,
        note=patch.note,
        last_seen_at=patch.last_seen_at,
    )
    await v7_db.awrite_audit(
        action="prediction_lab_triage_status",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="prediction_lab_issue",
        target_id=issue_id,
        ip_address=client_ip(request),
        details={"status": patch.status, "note": patch.note},
    )
    return {"ok": True, "issue_id": issue_id, **updated}


@router.get("/ops/storage-protocol")
async def admin_ops_storage_protocol(_: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    from app.intelligence.contrails_v61 import google_contrails_status
    from app.storage_protocol_v61 import last_protocol_report

    return {
        "version": VERSION,
        "storage_protocol": last_protocol_report(),
        "google_contrails_api": google_contrails_status(),
    }


@router.post("/ops/storage-protocol/run")
async def admin_ops_storage_protocol_run(
    request: Request,
    ctx: AuthContext = Depends(require_owner_csrf),
) -> dict[str, Any]:
    from app.storage_protocol_v61 import enforce_storage_protocol

    report = await asyncio.to_thread(enforce_storage_protocol)
    await v7_db.awrite_audit(
        action="run_storage_protocol",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="storage_protocol",
        target_id="global",
        ip_address=client_ip(request),
        details={"tier": report.get("tier"), "evicted_planes": report.get("evicted_plane_rows")},
    )
    return {"ok": True, "storage_protocol": report}


# ── H. Push Devices, Paired Nodes, Email Providers/Logs & Audit Logs ─────────


@router.get("/push-devices")
async def admin_list_push_devices(
    q: str = Query(default="", max_length=100),
    platform_filter: str = Query(default="", alias="platform", max_length=24),
    active_only: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000_000),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(p.device_label LIKE ? OR p.browser LIKE ? OR u.username LIKE ? OR u.email LIKE ?)")
        params.extend([like, like, like, like])
    if platform_filter.strip():
        where.append("p.platform = ?")
        params.append(platform_filter.strip().lower())
    if active_only is not None:
        where.append("p.is_active = ?")
        params.append(1 if active_only else 0)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    total = int(
        await v7_db.afetch_scalar(
            f"SELECT COUNT(*) FROM push_subscriptions p JOIN users u ON u.id = p.user_id {where_sql}",
            tuple(params),
            0,
        )
        or 0
    )
    rows = await v7_db.afetch_all(
        f"""
        SELECT p.id, p.user_id, u.username, u.email, p.device_label, p.platform, p.browser,
               p.is_active, p.fail_count, p.last_push_at, p.last_error, p.created_at, p.updated_at
        FROM push_subscriptions p
        JOIN users u ON u.id = p.user_id
        {where_sql}
        ORDER BY p.updated_at DESC
        LIMIT ? OFFSET ?
        """,
        tuple(params + [limit, offset]),
    )
    return {"items": rows, "total": total, "limit": limit, "offset": offset}


@router.post("/push-devices/prune-stale")
async def admin_prune_stale_push_devices(
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    removed = await v7_db.aexecute("DELETE FROM push_subscriptions WHERE is_active = 0 OR fail_count >= 5")
    await v7_db.awrite_audit(
        action="admin_prune_push_devices",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="push_subscriptions",
        target_id="stale",
        ip_address=client_ip(request),
        details={"removed": removed},
    )
    return {"ok": True, "removed": removed}


@router.get("/nodes")
async def admin_list_nodes(
    q: str = Query(default="", max_length=100),
    online_only: bool | None = Query(default=None),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    await relay_hub.mark_silent_offline()
    where: list[str] = []
    params: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(n.node_name LIKE ? OR n.lan_url LIKE ? OR COALESCE(u.username, '') LIKE ?)")
        params.extend([like, like, like])
    if online_only is not None:
        where.append("n.is_online = ?")
        params.append(1 if online_only else 0)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    rows = await v7_db.afetch_all(
        f"""
        SELECT n.id, n.user_id, u.username, u.email, n.node_name, n.lan_url,
               n.exposure_mode, n.app_version, n.is_online, n.last_heartbeat_at, n.created_at
        FROM linked_nodes n
        LEFT JOIN users u ON u.id = n.user_id
        {where_sql}
        ORDER BY n.is_online DESC, n.updated_at DESC
        LIMIT 200
        """,
        tuple(params),
    )
    return {"items": rows, "total": len(rows)}


@router.delete("/nodes/{node_id}")
async def admin_delete_node(
    node_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    removed = await v7_db.aexecute("DELETE FROM linked_nodes WHERE id = ?", (node_id,))
    if removed == 0:
        raise HTTPException(status_code=404, detail="Paired node not found.")
    await relay_hub.disconnect_node(node_id, reason="Revoked by administrator")
    await v7_db.awrite_audit(
        action="admin_revoke_node",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="linked_node",
        target_id=node_id,
        ip_address=client_ip(request),
    )
    return {"ok": True, "deleted_node_id": node_id}


@router.get("/email-providers")
async def admin_list_email_providers(_: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    rows = await v7_db.afetch_all(
        "SELECT * FROM email_providers WHERE owner_user_id IS NULL ORDER BY priority ASC, created_at ASC"
    )
    return {
        "active_email_mode": await v7_db.aget_setting("active_email_mode", "local_smtp"),
        "providers": [_safe_provider_row(r) for r in rows],
    }


@router.post("/email-providers", status_code=status.HTTP_201_CREATED)
async def admin_create_email_provider(
    payload: EmailProviderCreate,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    if payload.provider_type not in _VALID_PROVIDER_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported email provider_type.")
    provider_id = uuid4().hex
    now = utc_now_iso()
    enc_secrets = (
        secret_vault.encrypt_dict(payload.secrets, aad=f"email_provider:{provider_id}")
        if payload.secrets
        else ""
    )
    await v7_db.aexecute(
        """
        INSERT INTO email_providers (
            id, owner_user_id, name, provider_type, priority, enabled,
            from_email, from_name, config_json, encrypted_secrets,
            daily_limit, sent_today, sent_today_date, last_error, last_success_at,
            created_at, updated_at
        ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', NULL, ?, ?)
        """,
        (
            provider_id,
            payload.name.strip(),
            payload.provider_type,
            payload.priority,
            1 if payload.enabled else 0,
            payload.from_email.strip(),
            payload.from_name.strip() or "Plane Alerts",
            json.dumps(payload.config, separators=(",", ":")),
            enc_secrets,
            payload.daily_limit,
            now,
            now,
        ),
    )
    await v7_db.awrite_audit(
        action="admin_create_email_provider",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="email_provider",
        target_id=provider_id,
        ip_address=client_ip(request),
        details={"name": payload.name.strip(), "provider_type": payload.provider_type},
    )
    row = await v7_db.afetch_one("SELECT * FROM email_providers WHERE id = ?", (provider_id,))
    assert row is not None
    return {"provider": _safe_provider_row(row)}


@router.patch("/email-providers/{provider_id}")
async def admin_update_email_provider(
    provider_id: str,
    patch: EmailProviderPatch,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    row = await v7_db.afetch_one(
        "SELECT * FROM email_providers WHERE id = ? AND owner_user_id IS NULL",
        (provider_id,),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Global email provider not found.")
    values = patch.model_dump(exclude_unset=True)
    sets: list[str] = []
    params: list[Any] = []
    if "name" in values and values["name"] is not None:
        sets.append("name = ?")
        params.append(values["name"].strip())
    if "priority" in values and values["priority"] is not None:
        sets.append("priority = ?")
        params.append(int(values["priority"]))
    if "enabled" in values and values["enabled"] is not None:
        sets.append("enabled = ?")
        params.append(1 if values["enabled"] else 0)
    if "from_email" in values and values["from_email"] is not None:
        sets.append("from_email = ?")
        params.append(values["from_email"].strip())
    if "from_name" in values and values["from_name"] is not None:
        sets.append("from_name = ?")
        params.append(values["from_name"].strip())
    if "config" in values and values["config"] is not None:
        sets.append("config_json = ?")
        params.append(json.dumps(values["config"], separators=(",", ":")))
    if "secrets" in values and values["secrets"] is not None:
        sets.append("encrypted_secrets = ?")
        params.append(
            secret_vault.encrypt_dict(values["secrets"], aad=f"email_provider:{provider_id}")
            if values["secrets"]
            else ""
        )
    if "daily_limit" in values and values["daily_limit"] is not None:
        sets.append("daily_limit = ?")
        params.append(int(values["daily_limit"]))

    if sets:
        sets.append("paused_until = ''")
        sets.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(provider_id)
        await v7_db.aexecute(f"UPDATE email_providers SET {', '.join(sets)} WHERE id = ?", tuple(params))

    await v7_db.awrite_audit(
        action="admin_update_email_provider",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="email_provider",
        target_id=provider_id,
        ip_address=client_ip(request),
        details={"updated_fields": [k for k in values.keys() if k != "secrets"], "secrets_rotated": "secrets" in values},
    )
    updated = await v7_db.afetch_one("SELECT * FROM email_providers WHERE id = ?", (provider_id,))
    assert updated is not None
    return {"provider": _safe_provider_row(updated)}


@router.delete("/email-providers/{provider_id}")
async def admin_delete_email_provider(
    provider_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    removed = await v7_db.aexecute(
        "DELETE FROM email_providers WHERE id = ? AND owner_user_id IS NULL",
        (provider_id,),
    )
    if removed == 0:
        raise HTTPException(status_code=404, detail="Global email provider not found.")
    await v7_db.awrite_audit(
        action="admin_delete_email_provider",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="email_provider",
        target_id=provider_id,
        ip_address=client_ip(request),
    )
    return {"ok": True, "deleted_provider_id": provider_id}


@router.get("/email-logs")
async def admin_email_logs(
    q: str = Query(default="", max_length=100),
    status_filter: str = Query(default="", alias="status", max_length=20),
    purpose: str = Query(default="", max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000_000),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(recipient_email LIKE ? OR subject LIKE ? OR error_message LIKE ?)")
        params.extend([like, like, like])
    if status_filter.strip():
        where.append("status = ?")
        params.append(status_filter.strip().lower())
    if purpose.strip():
        where.append("purpose = ?")
        params.append(purpose.strip().lower())
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    total = int(await v7_db.afetch_scalar(f"SELECT COUNT(*) FROM email_delivery_logs {where_sql}", tuple(params), 0) or 0)
    rows = await v7_db.afetch_all(
        f"""
        SELECT id, user_id, recipient_email, purpose, subject, provider_id, provider_type,
               status, error_message, attempts, created_at, sent_at
        FROM email_delivery_logs
        {where_sql}
        ORDER BY created_at DESC
        LIMIT ? OFFSET ?
        """,
        tuple(params + [limit, offset]),
    )
    return {"items": rows, "total": total, "limit": limit, "offset": offset}


@router.get("/audit")
async def admin_audit_logs(
    q: str = Query(default="", max_length=100),
    action: str = Query(default="", max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000_000),
    _: AuthContext = Depends(require_admin),
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(actor_label LIKE ? OR action LIKE ? OR target_id LIKE ? OR details_json LIKE ?)")
        params.extend([like, like, like, like])
    if action.strip():
        where.append("action = ?")
        params.append(action.strip())
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    total = int(await v7_db.afetch_scalar(f"SELECT COUNT(*) FROM audit_logs {where_sql}", tuple(params), 0) or 0)
    rows = await v7_db.afetch_all(
        f"""
        SELECT id, actor_user_id, actor_label, action, target_type, target_id,
               ip_address, details_json, created_at
        FROM audit_logs
        {where_sql}
        ORDER BY created_at DESC
        LIMIT ? OFFSET ?
        """,
        tuple(params + [limit, offset]),
    )
    parsed = []
    for row in rows:
        item = dict(row)
        try:
            item["details"] = json.loads(item.pop("details_json") or "{}")
        except Exception:
            item["details"] = {}
        parsed.append(item)
    return {"items": parsed, "total": total, "limit": limit, "offset": offset}


@router.get("/uptime")
async def admin_uptime(days: int = Query(default=7, ge=1, le=90), _: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    from app.blackbox import blackbox
    from app.recovery import caretaker

    return {**await asyncio.to_thread(blackbox.report, days), "parts": caretaker.snapshot(), "running_s": round(time.time() - _BOOT_TIME)}
