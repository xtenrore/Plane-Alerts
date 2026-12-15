"""Safe, non-destructive bridge & inspection helpers for v6 legacy Telegram data."""
from __future__ import annotations

import json
import logging
from typing import Any
from uuid import uuid4

from app.config import settings
from app.database import locations_col, preferences_col, profiles_col, users_col
from app.v7.db import V7Database, utc_now_iso, v7_db

logger = logging.getLogger(__name__)


async def inspect_v6_legacy_summary() -> dict[str, Any]:
    """Read-only summary of legacy v6 Telegram collections without altering them."""
    try:
        total_users = await users_col().count_documents({})
        active_users = await users_col().count_documents({"setup_complete": True})
        priority_users = await users_col().count_documents({"admin_controls.priority_enabled": True})
        delegated_admins = await users_col().count_documents({"is_admin": True})
        paused_users = await users_col().count_documents({"admin_controls.notifications_enabled": False})
        custom_delay = await users_col().count_documents(
            {"admin_controls.delay_seconds": {"$exists": True, "$ne": float(settings.poll_interval_seconds)}}
        )
        return {
            "available": True,
            "telegram_total_users": int(total_users),
            "telegram_active_users": int(active_users),
            "telegram_priority_users": int(priority_users),
            "telegram_delegated_admins": int(delegated_admins),
            "telegram_notifications_paused": int(paused_users),
            "telegram_custom_delay_users": int(custom_delay),
        }
    except Exception as exc:
        logger.debug("Legacy v6 storage unavailable for summary: %s", exc)
        return {
            "available": False,
            "telegram_total_users": 0,
            "telegram_active_users": 0,
            "telegram_priority_users": 0,
            "telegram_delegated_admins": 0,
            "telegram_notifications_paused": 0,
            "telegram_custom_delay_users": 0,
        }


async def import_telegram_profiles_to_v7_user(
    *,
    v7_user_id: str,
    telegram_user_id: int,
    db: V7Database = v7_db,
) -> dict[str, Any]:
    """Non-destructively copy a legacy Telegram user's saved profiles/location into a v7 user."""
    now = utc_now_iso()
    imported = 0
    skipped = 0

    existing_names = {
        str(row["name"]).strip().lower()
        for row in await db.afetch_all(
            "SELECT name FROM user_profiles WHERE user_id = ?",
            (v7_user_id,),
        )
    }

    legacy_profiles: list[dict[str, Any]] = []
    try:
        cursor = profiles_col().find({"user_id": int(telegram_user_id)})
        legacy_profiles = [doc async for doc in cursor]
    except Exception as exc:
        logger.debug("Could not read legacy profiles for telegram user %s: %s", telegram_user_id, exc)

    if not legacy_profiles:
        try:
            loc = await locations_col().find_one({"user_id": int(telegram_user_id)})
            pref = await preferences_col().find_one({"user_id": int(telegram_user_id)})
            if loc or pref:
                legacy_profiles = [
                    {
                        "name": "Telegram Imported",
                        "location": loc or {},
                        "preferences": pref or {},
                    }
                ]
        except Exception as exc:
            logger.debug("Could not read legacy location/prefs for telegram user %s: %s", telegram_user_id, exc)

    has_any_active = bool(
        await db.afetch_scalar(
            "SELECT COUNT(*) FROM user_profiles WHERE user_id = ? AND is_active = 1",
            (v7_user_id,),
            0,
        )
    )

    for idx, prof in enumerate(legacy_profiles):
        name = str(prof.get("name") or f"Telegram Profile {idx + 1}").strip()[:40]
        if name.lower() in existing_names:
            skipped += 1
            continue
        loc = prof.get("location") or {}
        prefs = prof.get("preferences") or {}
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        radius_km = float(loc.get("radius_km") or settings.default_radius_km)
        filter_cfg = prefs.get("aircraft_filter") or {
            "selected_categories": prefs.get("selected_categories", []),
            "custom_aircraft": prefs.get("custom_aircraft", []),
        }
        rules_cfg = prefs.get("filter_rules") or {}
        is_active = 1 if (not has_any_active and imported == 0) else 0
        await db.aexecute(
            """
            INSERT INTO user_profiles (
                id, user_id, name, is_active, latitude, longitude, radius_km,
                filter_json, rules_json, notifications_enabled, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                uuid4().hex,
                v7_user_id,
                name,
                is_active,
                float(lat) if lat is not None else None,
                float(lon) if lon is not None else None,
                radius_km,
                json.dumps(filter_cfg, separators=(",", ":"), default=str),
                json.dumps(rules_cfg, separators=(",", ":"), default=str),
                now,
                now,
            ),
        )
        existing_names.add(name.lower())
        imported += 1

    return {"imported_profiles": imported, "skipped_duplicates": skipped}
