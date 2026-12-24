"""Self-service user routes for Profiles, Rarity Rules, Daily Summaries, Passes & Custom Email."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import re
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from app.aircraft.categories import AIRCRAFT_CATEGORIES, CATEGORY_ORDER
from app.bot.flight_links import adsb_fi_url, adsb_lol_url, flightradar24_url
from app.v7.daily_summary import generate_and_deliver_summary_for_user, run_due_daily_summaries
from app.v7.db import utc_now_iso, v7_db
from app.v7.email.manager import email_manager
from app.v7.email.providers import DEFAULT_SUMMARY_FROM, EmailMessagePayload
from app.v7.live_bridge import (
    invalidate_live_v7_monitor_cache,
    normalize_profile_filter,
    v7_synthetic_user_id,
)
from app.v7.profile_rules import validate_profile_rules
from app.v7.rarity import get_user_rarity_config, infer_category, record_spotted_pass
from app.v7.security import (
    AuthContext,
    client_ip,
    require_admin_csrf,
    require_auth,
    require_auth_csrf,
    secret_vault,
    validate_timezone,
)

router = APIRouter(prefix="/me", tags=["v7-user-settings"])
admin_phase3_router = APIRouter(prefix="/admin", tags=["v7-admin-email-summary"])

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?$")
_VALID_PRESETS = {"ultra_rare", "military_heavy", "rare_and_first_time", "custom"}
_VALID_USER_EMAIL_TYPES = {"custom_smtp", "resend", "brevo", "local_smtp"}


class ProfileCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    radius_km: float = Field(default=15.0, ge=1.0, le=250.0)
    min_alt_ft: int | None = Field(default=None, ge=0, le=65000)
    max_alt_ft: int | None = Field(default=None, ge=0, le=65000)
    min_elevation_deg: float | None = Field(default=None, ge=0.0, le=90.0)
    filter: dict[str, Any] = Field(default_factory=dict)
    rules: dict[str, Any] = Field(default_factory=dict)
    notifications_enabled: bool = True
    activate: bool = True

    @field_validator("rules")
    @classmethod
    def _check_rules(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if value is None else validate_profile_rules(value)



class ProfilePatchRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    radius_km: float | None = Field(default=None, ge=1.0, le=250.0)
    min_alt_ft: int | None = Field(default=None, ge=0, le=65000)
    max_alt_ft: int | None = Field(default=None, ge=0, le=65000)
    min_elevation_deg: float | None = Field(default=None, ge=0.0, le=90.0)
    filter: dict[str, Any] | None = None
    rules: dict[str, Any] | None = None
    notifications_enabled: bool | None = None

    @field_validator("rules")
    @classmethod
    def _check_rules(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if value is None else validate_profile_rules(value)



class RarityPatchRequest(BaseModel):
    preset: str | None = None
    min_rarity_score: int | None = Field(default=None, ge=0, le=100)
    categories: list[str] | None = None
    always_rare_types: list[str] | None = None
    always_rare_prefixes: list[str] | None = None
    ignore_types: list[str] | None = None
    novelty_window_days: int | None = Field(default=None, ge=1, le=365)


class DailySummaryPatchRequest(BaseModel):
    enabled: bool | None = None
    send_local_time: str | None = None
    timezone: str | None = Field(default=None, max_length=64)
    deliver_push: bool | None = None
    deliver_email: bool | None = None
    max_planes: int | None = Field(default=None, ge=1, le=25)
    include_ai_narrative: bool | None = None


class DailySummaryPreviewRequest(BaseModel):
    deliver: bool = False


class RecordPassRequest(BaseModel):
    icao_hex: str = Field(..., min_length=4, max_length=16)
    callsign: str = Field(default="", max_length=24)
    registration: str = Field(default="", max_length=24)
    aircraft_type: str = Field(default="", max_length=24)
    operator: str = Field(default="", max_length=80)
    category: str = Field(default="", max_length=40)
    is_military: bool = False
    is_gov: bool = False
    cpa_km: float | None = Field(default=None, ge=0.0, le=500.0)
    min_alt_ft: int | None = Field(default=None, ge=0, le=100000)
    max_elevation_deg: float | None = Field(default=None, ge=0.0, le=90.0)


class UserEmailProviderCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    provider_type: str = Field(..., pattern="^(custom_smtp|resend|brevo|local_smtp)$")
    from_email: str = Field(..., min_length=5, max_length=254)
    from_name: str = Field(default="Plane Alerts", max_length=80)
    config: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class AdminEmailDiagnoseRequest(BaseModel):
    domain: str = Field(default="mail.xtenrore.com", max_length=128)
    send_test: bool = False
    test_recipient: str = Field(default="", max_length=254)


_CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "All Aircraft": "Alert on every qualifying overhead pass (apply Excluded Types below to mute common jets).",
    "Military": "Fighters, tankers, AWACS, bombers, heavy airlifters & military transports.",
    "Large Airliners": "A380, 747, 777-300ER/9, 787-9/10, A350 & A340-600 widebodies.",
    "Cargo": "An-124, 747F, 777F, MD-11F, A330F & Beluga freighters.",
    "Business Jets": "Global Express/7500, Gulfstream G650/G700, Falcon 7X/8X & Challenger jets.",
    "Helicopters": "Black Hawk, Chinook, AW139, EC135/145, Bell & Robinson rotorcraft.",
    "Government": "Air Force One/Two, C-32, C-40 & state executive fleets.",
    "Experimental": "NASA WB-57, ER-2, U-2 & test/research platforms.",
    "VIP Aircraft": "Airbus ACJ & Boeing BBJ private airliners.",
}


def _build_category_catalog() -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for name in CATEGORY_ORDER:
        codes = AIRCRAFT_CATEGORIES.get(name, [])
        catalog.append(
            {
                "name": name,
                "description": _CATEGORY_DESCRIPTIONS.get(name, ""),
                "sample_codes": [] if name == "All Aircraft" else codes[:6],
                "total_codes": 0 if name == "All Aircraft" else len(codes),
            }
        )
    return catalog


def _decode_profile(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["is_active"] = bool(out.get("is_active"))
    out["notifications_enabled"] = bool(out.get("notifications_enabled", 1))
    try:
        raw_filter = json.loads(out.pop("filter_json") or "{}")
    except Exception:
        raw_filter = {}
    out["filter"] = normalize_profile_filter(raw_filter, default_all=False)
    try:
        out["rules"] = json.loads(out.pop("rules_json") or "{}")
    except Exception:
        out["rules"] = {}
    return out


# ── Profiles & Map Locations ─────────────────────────────────────────────────


@router.get("/profiles")
async def list_my_profiles(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    rows = await v7_db.afetch_all(
        "SELECT * FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC",
        (ctx.user_id,),
    )
    return {
        "profiles": [_decode_profile(r) for r in rows],
        "available_categories": [k for k in AIRCRAFT_CATEGORIES.keys() if k != "All Aircraft"],
        "category_catalog": _build_category_catalog(),
    }


@router.post("/profiles", status_code=status.HTTP_201_CREATED)
async def create_my_profile(
    payload: ProfileCreateRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    max_profiles = int(ctx.user.get("max_profiles_override") or v7_db.get_setting("max_profiles_per_user", 10) or 10)
    current = int(await v7_db.afetch_scalar("SELECT COUNT(*) FROM user_profiles WHERE user_id = ?", (ctx.user_id,), 0) or 0)
    if current >= max_profiles:
        raise HTTPException(status_code=403, detail=f"Maximum profile limit ({max_profiles}) reached.")

    pid = uuid4().hex
    now = utc_now_iso()
    make_active = payload.activate or current == 0
    with v7_db.connection(write=True) as conn:
        if make_active:
            conn.execute("UPDATE user_profiles SET is_active = 0 WHERE user_id = ?", (ctx.user_id,))
        conn.execute(
            """
            INSERT INTO user_profiles (
                id, user_id, name, is_active, latitude, longitude, radius_km,
                min_alt_ft, max_alt_ft, min_elevation_deg, filter_json, rules_json,
                notifications_enabled, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pid,
                ctx.user_id,
                payload.name.strip()[:40],
                1 if make_active else 0,
                payload.latitude,
                payload.longitude,
                payload.radius_km,
                payload.min_alt_ft,
                payload.max_alt_ft,
                payload.min_elevation_deg,
                json.dumps(normalize_profile_filter(payload.filter, default_all=True), separators=(",", ":")),
                json.dumps(payload.rules, separators=(",", ":")),
                1 if payload.notifications_enabled else 0,
                now,
                now,
            ),
        )
    row = await v7_db.afetch_one("SELECT * FROM user_profiles WHERE id = ?", (pid,))
    assert row is not None
    invalidate_live_v7_monitor_cache()
    return {"profile": _decode_profile(row)}


@router.patch("/profiles/{profile_id}")
async def update_my_profile(
    profile_id: str,
    payload: ProfilePatchRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    existing = await v7_db.afetch_one("SELECT * FROM user_profiles WHERE id = ? AND user_id = ?", (profile_id, ctx.user_id))
    if not existing:
        raise HTTPException(status_code=404, detail="Profile not found.")

    values = payload.model_dump(exclude_unset=True)
    sets: list[str] = []
    params: list[Any] = []
    for col in ("name", "latitude", "longitude", "radius_km", "min_alt_ft", "max_alt_ft", "min_elevation_deg"):
        if col in values:
            sets.append(f"{col} = ?")
            params.append(values[col].strip()[:40] if col == "name" and values[col] else values[col])
    coords_changed = (
        ("latitude" in values and values["latitude"] != existing.get("latitude"))
        or ("longitude" in values and values["longitude"] != existing.get("longitude"))
    )
    if coords_changed:
        sets.extend(["elevation_m = NULL", "elevation_source = NULL", "elevation_updated_at = NULL"])
    if "filter" in values and values["filter"] is not None:
        sets.append("filter_json = ?")
        params.append(json.dumps(normalize_profile_filter(values["filter"], default_all=False), separators=(",", ":")))
    if "rules" in values and values["rules"] is not None:
        sets.append("rules_json = ?")
        params.append(json.dumps(values["rules"], separators=(",", ":")))
    if "notifications_enabled" in values and values["notifications_enabled"] is not None:
        sets.append("notifications_enabled = ?")
        params.append(1 if values["notifications_enabled"] else 0)

    if sets:
        sets.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(profile_id)
        await v7_db.aexecute(f"UPDATE user_profiles SET {', '.join(sets)} WHERE id = ?", tuple(params))

    row = await v7_db.afetch_one("SELECT * FROM user_profiles WHERE id = ?", (profile_id,))
    assert row is not None
    invalidate_live_v7_monitor_cache()
    return {"profile": _decode_profile(row)}


@router.post("/profiles/{profile_id}/activate")
async def activate_my_profile(
    profile_id: str,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    existing = await v7_db.afetch_one("SELECT id FROM user_profiles WHERE id = ? AND user_id = ?", (profile_id, ctx.user_id))
    if not existing:
        raise HTTPException(status_code=404, detail="Profile not found.")
    with v7_db.connection(write=True) as conn:
        conn.execute("UPDATE user_profiles SET is_active = 0 WHERE user_id = ?", (ctx.user_id,))
        conn.execute("UPDATE user_profiles SET is_active = 1, updated_at = ? WHERE id = ?", (utc_now_iso(), profile_id))
    invalidate_live_v7_monitor_cache()
    return {"ok": True, "active_profile_id": profile_id}


@router.delete("/profiles/{profile_id}")
async def delete_my_profile(
    profile_id: str,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    with v7_db.connection(write=True) as conn:
        removed = conn.execute(
            "DELETE FROM user_profiles WHERE id = ? AND user_id = ?", (profile_id, ctx.user_id)
        ).rowcount
        # Without an active profile nothing is watched, so the most recent one takes over.
        conn.execute(
            """
            UPDATE user_profiles SET is_active = 1, updated_at = ?
            WHERE id = (SELECT id FROM user_profiles WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1)
              AND NOT EXISTS (SELECT 1 FROM user_profiles WHERE user_id = ? AND is_active = 1)
            """,
            (utc_now_iso(), ctx.user_id, ctx.user_id),
        )
    if removed == 0:
        raise HTTPException(status_code=404, detail="Profile not found.")
    invalidate_live_v7_monitor_cache()
    active = await v7_db.afetch_one("SELECT id FROM user_profiles WHERE user_id = ? AND is_active = 1", (ctx.user_id,))
    return {"ok": True, "deleted_profile_id": profile_id, "active_profile_id": active["id"] if active else None}


# ── Rarity Settings & Spotted Passes ─────────────────────────────────────────


@router.get("/rarity")
async def get_my_rarity_settings(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    return {
        "rarity": get_user_rarity_config(ctx.user_id, db=v7_db),
        "available_presets": sorted(_VALID_PRESETS),
        "available_categories": [k for k in AIRCRAFT_CATEGORIES.keys() if k != "All Aircraft"],
    }


@router.patch("/rarity")
async def update_my_rarity_settings(
    payload: RarityPatchRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    cur = get_user_rarity_config(ctx.user_id, db=v7_db)
    preset = payload.preset if payload.preset is not None else cur["preset"]
    if preset not in _VALID_PRESETS:
        raise HTTPException(status_code=400, detail=f"Invalid rarity preset: {preset}")

    min_score = payload.min_rarity_score if payload.min_rarity_score is not None else cur["min_rarity_score"]
    cats = payload.categories if payload.categories is not None else cur["categories"]
    always_types = [x.strip().upper()[:16] for x in (payload.always_rare_types if payload.always_rare_types is not None else cur["always_rare_types"]) if x.strip()]
    always_pref = [x.strip().upper()[:16] for x in (payload.always_rare_prefixes if payload.always_rare_prefixes is not None else cur["always_rare_prefixes"]) if x.strip()]
    ignore_types = [x.strip().upper()[:16] for x in (payload.ignore_types if payload.ignore_types is not None else cur["ignore_types"]) if x.strip()]
    novelty_days = payload.novelty_window_days if payload.novelty_window_days is not None else cur["novelty_window_days"]

    await v7_db.aexecute(
        """
        INSERT INTO user_rarity_settings (
            user_id, preset, min_rarity_score, categories_json,
            always_rare_types_json, always_rare_prefixes_json, ignore_types_json,
            novelty_window_days, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            preset = excluded.preset,
            min_rarity_score = excluded.min_rarity_score,
            categories_json = excluded.categories_json,
            always_rare_types_json = excluded.always_rare_types_json,
            always_rare_prefixes_json = excluded.always_rare_prefixes_json,
            ignore_types_json = excluded.ignore_types_json,
            novelty_window_days = excluded.novelty_window_days,
            updated_at = excluded.updated_at
        """,
        (
            ctx.user_id,
            preset,
            min_score,
            json.dumps(cats, separators=(",", ":")),
            json.dumps(always_types, separators=(",", ":")),
            json.dumps(always_pref, separators=(",", ":")),
            json.dumps(ignore_types, separators=(",", ":")),
            novelty_days,
            utc_now_iso(),
        ),
    )
    return {"rarity": get_user_rarity_config(ctx.user_id, db=v7_db)}


def _build_plane_links(
    *,
    callsign: str = "",
    icao_hex: str = "",
    registration: str = "",
) -> dict[str, str]:
    return {
        "flightradar24": flightradar24_url(callsign=callsign, icao24=icao_hex, registration=registration) or "",
        "adsb_fi": adsb_fi_url(callsign=callsign, icao24=icao_hex) or "",
        "adsb_lol": adsb_lol_url(callsign=callsign, icao24=icao_hex) or "",
    }


def _find_cached_live_aircraft(icao_hex: str = "", callsign: str = "") -> dict[str, Any] | None:
    """Best-effort lookup in the regional Next60 ADS-B cache for live telemetry."""
    target_hex = str(icao_hex or "").strip().lower()
    target_cs = str(callsign or "").strip().upper()
    if not target_hex and not target_cs:
        return None
    try:
        from app.intelligence.next60_engine_v61 import recent_live_aircraft

        for aircraft_list in (recent_live_aircraft(),):
            for ac in aircraft_list:
                ac_hex = str(getattr(ac, "icao24", "") or "").strip().lower()
                ac_cs = str(getattr(ac, "callsign", "") or "").strip().upper()
                if (target_hex and ac_hex == target_hex) or (target_cs and ac_cs == target_cs):
                    alt_m = getattr(ac, "altitude", None)
                    alt_ft = int(round(float(alt_m) * 3.28084)) if alt_m is not None else None
                    gs_raw = getattr(ac, "ground_speed", None)
                    gs_kt = int(round(float(gs_raw))) if gs_raw is not None else None
                    hdg_raw = getattr(ac, "heading", None)
                    if hdg_raw is None:
                        hdg_raw = getattr(ac, "track", None)
                    hdg_deg = int(round(float(hdg_raw))) % 360 if hdg_raw is not None else None
                    return {
                        "icao_hex": ac_hex.upper(),
                        "callsign": ac_cs,
                        "aircraft_type": str(getattr(ac, "aircraft_type", "") or getattr(ac, "display_type", "") or "").strip().upper(),
                        "registration": str(getattr(ac, "registration", "") or "").strip().upper(),
                        "operator": str(getattr(ac, "operator", "") or "").strip(),
                        "altitude_ft": alt_ft,
                        "ground_speed_kt": gs_kt,
                        "heading_deg": hdg_deg,
                        "latitude": getattr(ac, "latitude", None),
                        "longitude": getattr(ac, "longitude", None),
                    }
    except Exception:
        return None
    return None


@router.get("/passes")
async def list_my_spotted_passes(
    min_rarity: int = Query(default=0, ge=0, le=100),
    limit: int = Query(default=40, ge=1, le=200),
    max_age_minutes: int = Query(default=0, ge=0, le=10080),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    if max_age_minutes > 0:
        from datetime import timedelta

        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = await v7_db.afetch_all(
            """
            SELECT * FROM spotted_passes
            WHERE user_id = ? AND rarity_score >= ? AND spotted_at_utc >= ?
            ORDER BY spotted_at_utc DESC LIMIT ?
            """,
            (ctx.user_id, min_rarity, cutoff, limit),
        )
    else:
        rows = await v7_db.afetch_all(
            """
            SELECT * FROM spotted_passes
            WHERE user_id = ? AND rarity_score >= ?
            ORDER BY spotted_at_utc DESC LIMIT ?
            """,
            (ctx.user_id, min_rarity, limit),
        )
    items = []
    for r in rows:
        item = dict(r)
        try:
            item["rarity_reasons"] = json.loads(item.pop("rarity_reasons_json") or "[]")
        except Exception:
            item["rarity_reasons"] = []
        item["links"] = _build_plane_links(
            callsign=str(item.get("callsign") or ""),
            icao_hex=str(item.get("icao_hex") or ""),
            registration=str(item.get("registration") or ""),
        )
        items.append(item)
    return {"items": items, "max_age_minutes": max_age_minutes}


@router.get("/next60")
async def get_my_next60(
    profile_id: str | None = Query(default=None),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Return planes predicted to pass the user's active profile in the next 60 minutes."""
    now = datetime.now(timezone.utc)
    if profile_id:
        prof = await v7_db.afetch_one(
            "SELECT * FROM user_profiles WHERE id = ? AND user_id = ?",
            (profile_id, ctx.user_id),
        )
    else:
        prof = await v7_db.afetch_one(
            "SELECT * FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC LIMIT 1",
            (ctx.user_id,),
        )
    if not prof or prof.get("latitude") is None or prof.get("longitude") is None:
        return {
            "generated_at": now.isoformat(),
            "profile": None,
            "rows": [],
            "count": 0,
        }

    decoded = _decode_profile(prof)
    flt = decoded.get("filter") or {}
    prefs = {
        "selected_categories": flt.get("selected_categories") or ["All Aircraft"],
        "custom_aircraft": flt.get("custom_aircraft") or [],
        "disabled_types": flt.get("disabled_types") or [],
    }
    disabled_set = {str(x).upper() for x in prefs["disabled_types"]}
    synth_uid = v7_synthetic_user_id(ctx.user_id)

    async def _fetch_live() -> list[dict[str, Any]]:
        try:
            from app.bot.next60 import _live_docs

            return await _live_docs(synth_uid, now)
        except Exception:
            return []

    async def _fetch_engine() -> list[dict[str, Any]]:
        try:
            from app.intelligence.next60_engine_v61 import build_next60_engine_docs_for_location

            return await build_next60_engine_docs_for_location(
                ulat=float(decoded["latitude"]),
                ulon=float(decoded["longitude"]),
                radius=float(decoded.get("radius_km") or 15.0),
                prefs=prefs,
                now=now,
            )
        except Exception:
            return []

    from app.bot.next60 import flights_not_coming, without_flights_not_coming

    raw_engine, raw_live, raw_not_coming = await asyncio.gather(
        _fetch_engine(), _fetch_live(), flights_not_coming(synth_uid, now), return_exceptions=True
    )
    engine_docs = without_flights_not_coming(
        raw_engine if isinstance(raw_engine, list) else [],
        raw_not_coming if isinstance(raw_not_coming, set) else set(),
    )
    live_docs = raw_live if isinstance(raw_live, list) else []

    merged: dict[str, dict[str, Any]] = {}
    anon = 0
    for doc in engine_docs:
        key = str(doc.get("callsign") or doc.get("aircraft_icao24") or "").strip().upper()
        if not key:
            anon += 1
            key = f"eng-{anon}"
        merged[key] = doc
    for doc in live_docs:
        key = str(doc.get("callsign") or doc.get("aircraft_icao24") or "").strip().upper()
        if not key:
            anon += 1
            key = f"live-{anon}"
        merged[key] = doc

    # Cross-check recently spotted passes (last 10 min) so already-passed planes never linger in Next 60
    from datetime import timedelta

    recent_cutoff = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_pass_rows = await v7_db.afetch_all(
        "SELECT icao_hex, callsign FROM spotted_passes WHERE user_id = ? AND spotted_at_utc >= ?",
        (ctx.user_id, recent_cutoff),
    )
    recently_passed_hex = {str(r.get("icao_hex") or "").strip().upper() for r in recent_pass_rows if r.get("icao_hex")}
    recently_passed_cs = {str(r.get("callsign") or "").strip().upper() for r in recent_pass_rows if r.get("callsign")}
    _passed_stages = {"passed", "completed", "cancelled", "canceled", "departed", "receding_passed"}

    rows: list[dict[str, Any]] = []
    for doc in merged.values():
        stage_norm = str(doc.get("stage") or "").strip().lower()
        if stage_norm in _passed_stages:
            continue
        cpa_at = doc.get("predicted_cpa_at")
        if not isinstance(cpa_at, datetime):
            continue
        cpa_utc = cpa_at.replace(tzinfo=timezone.utc) if cpa_at.tzinfo is None else cpa_at.astimezone(timezone.utc)
        raw_eta_s = (cpa_utc - now).total_seconds()
        if raw_eta_s <= 0.0 or raw_eta_s > 3600.0:
            continue
        eta_s = raw_eta_s
        minutes = max(1, int(round(eta_s / 60.0)))
        if minutes > 60:
            continue
        ac_type = str(doc.get("aircraft_type") or "").strip().upper()
        if ac_type and ac_type in disabled_set:
            continue
        callsign = str(doc.get("callsign") or doc.get("aircraft_icao24") or "Unknown").strip().upper()
        icao_hex = str(doc.get("aircraft_icao24") or "").strip().upper()
        if (icao_hex and icao_hex in recently_passed_hex) or (callsign and callsign in recently_passed_cs):
            continue
        cached_live = _find_cached_live_aircraft(icao_hex=icao_hex, callsign=callsign)
        if cached_live:
            if not icao_hex:
                icao_hex = cached_live.get("icao_hex", "")
            if not ac_type:
                ac_type = cached_live.get("aircraft_type", "")
        registration = str(doc.get("registration") or (cached_live or {}).get("registration") or "").strip().upper()
        operator = str(doc.get("operator") or (cached_live or {}).get("operator") or "").strip()
        try:
            closest_km = round(float(doc.get("predicted_closest_km")), 1)
        except (TypeError, ValueError):
            closest_km = None
        if minutes <= 15:
            bucket = "0–15"
        elif minutes <= 30:
            bucket = "15–30"
        else:
            bucket = "30–60"
        src = str(doc.get("source") or "history")
        rows.append(
            {
                "id": f"n60:{icao_hex or callsign}:{minutes}",
                "callsign": callsign,
                "icao_hex": icao_hex,
                "aircraft_type": ac_type or "Aircraft",
                "registration": registration,
                "operator": operator,
                "category": infer_category(ac_type) if ac_type else "Commercial",
                "minutes": minutes,
                "eta_seconds": int(round(eta_s)),
                "bucket": bucket,
                "closest_km": closest_km,
                "altitude_ft": (cached_live or {}).get("altitude_ft"),
                "ground_speed_kt": (cached_live or {}).get("ground_speed_kt"),
                "heading_deg": (cached_live or {}).get("heading_deg"),
                "confidence": str(doc.get("confidence") or "Low").title(),
                "source": src,
                "source_detail": str(doc.get("source_detail") or ""),
                "stage": str(doc.get("stage") or ""),
                "history_days": int(doc.get("historical_days") or 0),
                "predicted_cpa_at": cpa_utc.isoformat(),
                "links": _build_plane_links(callsign=callsign, icao_hex=icao_hex, registration=registration),
            }
        )

    rows.sort(key=lambda r: (r["eta_seconds"], r["closest_km"] if r["closest_km"] is not None else 999.0))
    return {
        "generated_at": now.isoformat(),
        "profile": {
            "id": decoded["id"],
            "name": decoded["name"],
            "latitude": decoded["latitude"],
            "longitude": decoded["longitude"],
            "radius_km": decoded["radius_km"],
        },
        "rows": rows[:30],
        "count": len(rows[:30]),
    }


@router.get("/sky")
async def get_my_pass_sky(
    at: datetime = Query(description="Moment of the pass, with time zone."),
    altitude_ft: float | None = Query(default=None, ge=-2000, le=100000),
    pass_id: str = Query(default="", max_length=64),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Return light and weather at the user's own place for one pass."""
    from app.intelligence.pass_sky import describe_pass_sky

    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    place: dict[str, Any] | None = None
    if pass_id.strip():
        place = await v7_db.afetch_one(
            """
            SELECT p.latitude, p.longitude FROM spotted_passes s
            JOIN user_profiles p ON p.id = s.profile_id AND p.user_id = s.user_id
            WHERE s.id = ? AND s.user_id = ?
            """,
            (pass_id.strip(), ctx.user_id),
        )
    if place is None:
        place = await v7_db.afetch_one(
            "SELECT latitude, longitude FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC LIMIT 1",
            (ctx.user_id,),
        )
    if not place or place.get("latitude") is None or place.get("longitude") is None:
        return {"light": "", "dark": False, "weather": ""}
    return await describe_pass_sky(
        float(place["latitude"]), float(place["longitude"]), at.astimezone(timezone.utc), altitude_ft=altitude_ft
    )


@router.get("/estimated-path")
async def get_my_estimated_path(
    callsign: str = Query(default="", max_length=24),
    icao_hex: str = Query(default="", max_length=16),
    at: datetime | None = Query(default=None, description="Expected moment of the pass, with time zone."),
    closest_km: float | None = Query(default=None, ge=0.0, le=300.0),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Return the way a Next 60 flight is expected to take past the user's own place."""
    from app.intelligence.estimated_path import estimate_path

    if not callsign.strip() and not icao_hex.strip():
        raise HTTPException(status_code=400, detail="Provide callsign or icao_hex.")
    place = await v7_db.afetch_one(
        "SELECT latitude, longitude, radius_km FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC LIMIT 1",
        (ctx.user_id,),
    )
    if not place or place.get("latitude") is None or place.get("longitude") is None:
        raise HTTPException(status_code=404, detail="Set your place first.")
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return await estimate_path(
        callsign=callsign.strip().upper(),
        icao_hex=icao_hex.strip(),
        latitude=float(place["latitude"]),
        longitude=float(place["longitude"]),
        radius_km=float(place.get("radius_km") or 15.0),
        expected_at=at,
        expected_km=closest_km,
        now=datetime.now(timezone.utc),
    )


@router.get("/plane-info")
async def get_my_plane_info(
    pass_id: str = Query(default="", max_length=64),
    icao_hex: str = Query(default="", max_length=16),
    callsign: str = Query(default="", max_length=24),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Return unified live + spotted pass details and FR24/ADSB.fi/ADSB.lol links for a plane."""
    clean_pass_id = pass_id.strip()
    clean_hex = icao_hex.strip().upper()
    clean_cs = callsign.strip().upper()
    if not clean_pass_id and not clean_hex and not clean_cs:
        raise HTTPException(status_code=400, detail="Provide pass_id, icao_hex, or callsign.")

    spotted: dict[str, Any] | None = None
    if clean_pass_id:
        spotted = await v7_db.afetch_one(
            "SELECT * FROM spotted_passes WHERE id = ? AND user_id = ?",
            (clean_pass_id, ctx.user_id),
        )
    if spotted is None and clean_hex:
        spotted = await v7_db.afetch_one(
            "SELECT * FROM spotted_passes WHERE user_id = ? AND UPPER(icao_hex) = ? ORDER BY spotted_at_utc DESC LIMIT 1",
            (ctx.user_id, clean_hex),
        )
    if spotted is None and clean_cs:
        spotted = await v7_db.afetch_one(
            "SELECT * FROM spotted_passes WHERE user_id = ? AND UPPER(callsign) = ? ORDER BY spotted_at_utc DESC LIMIT 1",
            (ctx.user_id, clean_cs),
        )

    resolved_hex = str((spotted or {}).get("icao_hex") or clean_hex or "").strip().upper()
    resolved_cs = str((spotted or {}).get("callsign") or clean_cs or "").strip().upper()

    # Check live approach_states for this user's synthetic ID
    live_state: dict[str, Any] | None = None
    try:
        from app.database import get_db

        synth_uid = v7_synthetic_user_id(ctx.user_id)
        db = get_db()
        if resolved_hex:
            live_state = await db["approach_states"].find_one(
                {"user_id": synth_uid, "aircraft_icao24": resolved_hex.lower()},
                {"_id": 0},
            )
        if live_state is None and resolved_cs:
            live_state = await db["approach_states"].find_one(
                {"user_id": synth_uid, "route_callsign": resolved_cs},
                {"_id": 0},
            )
    except Exception:
        live_state = None

    cached_live = _find_cached_live_aircraft(icao_hex=resolved_hex, callsign=resolved_cs)
    if cached_live:
        if not resolved_hex:
            resolved_hex = cached_live.get("icao_hex", "")
        if not resolved_cs:
            resolved_cs = cached_live.get("callsign", "")

    ac_type = str(
        (cached_live or {}).get("aircraft_type")
        or (live_state or {}).get("aircraft_type")
        or (spotted or {}).get("aircraft_type")
        or ""
    ).strip().upper()
    registration = str(
        (cached_live or {}).get("registration")
        or (spotted or {}).get("registration")
        or ""
    ).strip().upper()
    operator = str(
        (cached_live or {}).get("operator")
        or (spotted or {}).get("operator")
        or ""
    ).strip()
    category = str((spotted or {}).get("category") or (infer_category(ac_type) if ac_type else "")).strip()

    rarity_reasons: list[str] = []
    if spotted:
        try:
            rarity_reasons = json.loads(spotted.get("rarity_reasons_json") or "[]")
        except Exception:
            rarity_reasons = []

    sighting_count = 0
    if resolved_hex:
        sighting_count = int(
            await v7_db.afetch_scalar(
                "SELECT COUNT(*) FROM spotted_passes WHERE user_id = ? AND UPPER(icao_hex) = ?",
                (ctx.user_id, resolved_hex),
                0,
            )
            or 0
        )
    elif resolved_cs:
        sighting_count = int(
            await v7_db.afetch_scalar(
                "SELECT COUNT(*) FROM spotted_passes WHERE user_id = ? AND UPPER(callsign) = ?",
                (ctx.user_id, resolved_cs),
                0,
            )
            or 0
        )

    is_live = bool(
        cached_live
        or (live_state and bool(live_state.get("active")))
    )
    cpa_km = None
    if live_state and live_state.get("projected_closest_km") is not None:
        try:
            cpa_km = round(float(live_state["projected_closest_km"]), 2)
        except (TypeError, ValueError):
            cpa_km = None
    if cpa_km is None and spotted and spotted.get("cpa_km") is not None:
        try:
            cpa_km = round(float(spotted["cpa_km"]), 2)
        except (TypeError, ValueError):
            cpa_km = None

    eta_seconds = None
    if live_state and live_state.get("active") and live_state.get("time_to_cpa_s") is not None:
        try:
            eta_seconds = max(0, int(round(float(live_state["time_to_cpa_s"]))))
        except (TypeError, ValueError):
            eta_seconds = None

    plane_payload = {
        "pass_id": str((spotted or {}).get("id") or clean_pass_id or ""),
        "icao_hex": resolved_hex,
        "callsign": resolved_cs or resolved_hex or "Unknown",
        "aircraft_type": ac_type or "Unknown",
        "registration": registration,
        "operator": operator,
        "category": category or "Commercial",
        "is_military": bool((spotted or {}).get("is_military")),
        "is_gov": bool((spotted or {}).get("is_gov")),
        "is_live": is_live,
        "stage": str((live_state or {}).get("stage") or ("spotted" if spotted else "forecast")),
        "confidence": str((live_state or {}).get("confidence") or ""),
        "cpa_km": cpa_km,
        "eta_seconds": eta_seconds,
        "altitude_ft": (cached_live or {}).get("altitude_ft") if (cached_live or {}).get("altitude_ft") is not None else (spotted or {}).get("min_alt_ft"),
        "min_alt_ft": (spotted or {}).get("min_alt_ft"),
        "ground_speed_kt": (cached_live or {}).get("ground_speed_kt"),
        "heading_deg": (cached_live or {}).get("heading_deg"),
        "max_elevation_deg": (spotted or {}).get("max_elevation_deg"),
        "rarity_score": (spotted or {}).get("rarity_score"),
        "rarity_reasons": rarity_reasons,
        "spotted_at_utc": (spotted or {}).get("spotted_at_utc"),
        "user_sighting_count": sighting_count,
        "links": _build_plane_links(callsign=resolved_cs, icao_hex=resolved_hex, registration=registration),
    }
    return {
        "plane": plane_payload,
        "found_in_db": spotted is not None,
        "is_live": is_live,
    }


@router.post("/passes", status_code=status.HTTP_201_CREATED)
async def record_my_pass(
    payload: RecordPassRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    """Record and rarity-score an aircraft pass for the current user."""
    res = record_spotted_pass(
        user_id=ctx.user_id,
        icao_hex=payload.icao_hex,
        callsign=payload.callsign,
        registration=payload.registration,
        aircraft_type=payload.aircraft_type,
        operator=payload.operator,
        category=payload.category,
        is_military=payload.is_military,
        is_gov=payload.is_gov,
        cpa_km=payload.cpa_km,
        min_alt_ft=payload.min_alt_ft,
        max_elevation_deg=payload.max_elevation_deg,
        db=v7_db,
    )
    return {"pass": res}


# ── Daily Rare-Planes Summary Settings & Archive ─────────────────────────────


@router.get("/daily-summary")
async def get_my_daily_summary_settings(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    row = await v7_db.afetch_one("SELECT * FROM daily_summary_settings WHERE user_id = ?", (ctx.user_id,))
    if not row:
        cfg = {
            "enabled": False,
            "send_local_time": "08:00",
            "timezone": str(ctx.user.get("timezone") or "UTC"),
            "deliver_push": True,
            "deliver_email": True,
            "max_planes": 8,
            "include_ai_narrative": True,
            "last_sent_local_date": None,
        }
    else:
        cfg = {
            "enabled": bool(row["enabled"]),
            "send_local_time": str(row["send_local_time"]),
            "timezone": str(row["timezone"]),
            "deliver_push": bool(row["deliver_push"]),
            "deliver_email": bool(row["deliver_email"]),
            "max_planes": int(row["max_planes"]),
            "include_ai_narrative": bool(row["include_ai_narrative"]),
            "last_sent_local_date": row.get("last_sent_local_date"),
        }
    return {"settings": cfg}


@router.patch("/daily-summary")
async def update_my_daily_summary_settings(
    payload: DailySummaryPatchRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    cur = (await get_my_daily_summary_settings(ctx))["settings"]
    enabled = payload.enabled if payload.enabled is not None else cur["enabled"]
    send_time_raw = payload.send_local_time.strip() if payload.send_local_time is not None else cur["send_local_time"]
    m_time = _HHMM_RE.fullmatch(send_time_raw)
    if not m_time:
        raise HTTPException(status_code=400, detail="send_local_time must be in 24-hour HH:MM format (e.g. 08:00).")
    send_time = f"{m_time.group(1)}:{m_time.group(2)}"
    tz_raw = payload.timezone if payload.timezone is not None else cur["timezone"]
    try:
        tz = validate_timezone(tz_raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    deliver_push = payload.deliver_push if payload.deliver_push is not None else cur["deliver_push"]
    deliver_email = payload.deliver_email if payload.deliver_email is not None else cur["deliver_email"]
    max_planes = payload.max_planes if payload.max_planes is not None else cur["max_planes"]
    include_ai = payload.include_ai_narrative if payload.include_ai_narrative is not None else cur["include_ai_narrative"]

    await v7_db.aexecute(
        """
        INSERT INTO daily_summary_settings (
            user_id, enabled, send_local_time, timezone,
            deliver_push, deliver_email, max_planes, include_ai_narrative, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            enabled = excluded.enabled,
            send_local_time = excluded.send_local_time,
            timezone = excluded.timezone,
            deliver_push = excluded.deliver_push,
            deliver_email = excluded.deliver_email,
            max_planes = excluded.max_planes,
            include_ai_narrative = excluded.include_ai_narrative,
            updated_at = excluded.updated_at
        """,
        (
            ctx.user_id,
            1 if enabled else 0,
            send_time,
            tz,
            1 if deliver_push else 0,
            1 if deliver_email else 0,
            max_planes,
            1 if include_ai else 0,
            utc_now_iso(),
        ),
    )
    invalidate_live_v7_monitor_cache()
    return await get_my_daily_summary_settings(ctx)


@router.get("/daily-summary/history")
async def list_my_daily_summaries(
    limit: int = Query(default=14, ge=1, le=60),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    rows = await v7_db.afetch_all(
        """
        SELECT id, local_date, plane_count, top_planes_json, ai_narrative,
               push_status, email_status, email_provider_used, created_at
        FROM daily_summaries
        WHERE user_id = ?
        ORDER BY local_date DESC LIMIT ?
        """,
        (ctx.user_id, limit),
    )
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["top_planes"] = json.loads(item.pop("top_planes_json") or "[]")
        except Exception:
            item["top_planes"] = []
        items.append(item)
    return {"items": items}


@router.post("/daily-summary/preview")
async def preview_or_send_my_daily_summary(
    payload: DailySummaryPreviewRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    res = await generate_and_deliver_summary_for_user(
        ctx.user_id,
        force=payload.deliver,
        dry_run=not payload.deliver,
        db=v7_db,
        mailer=email_manager,
    )
    return {"summary": res}


# ── Per-User / Self-Hoster Email Provider Selection (Provided vs Own SMTP/API)


@router.get("/email-providers")
async def list_my_email_providers(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    rows = await v7_db.afetch_all(
        "SELECT * FROM email_providers WHERE owner_user_id = ? ORDER BY priority ASC, created_at ASC",
        (ctx.user_id,),
    )
    safe = []
    for r in rows:
        try:
            cfg = json.loads(r.get("config_json") or "{}")
        except Exception:
            cfg = {}
        safe.append(
            {
                "id": r["id"],
                "name": r["name"],
                "provider_type": r["provider_type"],
                "enabled": bool(r["enabled"]),
                "from_email": r["from_email"],
                "from_name": r["from_name"],
                "config": cfg,
                "has_secrets": bool(r.get("encrypted_secrets")),
                "last_error": r.get("last_error") or "",
                "last_success_at": r.get("last_success_at"),
            }
        )
    return {
        "using_custom_provider": any(p["enabled"] for p in safe),
        "providers": safe,
        "hosted_default_from": DEFAULT_SUMMARY_FROM,
    }


@router.post("/email-providers", status_code=status.HTTP_201_CREATED)
async def create_my_email_provider(
    payload: UserEmailProviderCreate,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    if payload.provider_type not in _VALID_USER_EMAIL_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported email provider type.")
    pid = uuid4().hex
    now = utc_now_iso()
    enc = secret_vault.encrypt_dict(payload.secrets, aad=f"email_provider:{pid}") if payload.secrets else ""
    await v7_db.aexecute(
        """
        INSERT INTO email_providers (
            id, owner_user_id, name, provider_type, priority, enabled,
            from_email, from_name, config_json, encrypted_secrets,
            daily_limit, sent_today, sent_today_date, last_error, last_success_at,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, 5, ?, ?, ?, ?, ?, 0, 0, '', '', NULL, ?, ?)
        """,
        (
            pid,
            ctx.user_id,
            payload.name.strip()[:80],
            payload.provider_type,
            1 if payload.enabled else 0,
            payload.from_email.strip(),
            payload.from_name.strip() or "Plane Alerts",
            json.dumps(payload.config, separators=(",", ":")),
            enc,
            now,
            now,
        ),
    )
    return {"id": pid, "ok": True, "has_secrets": bool(enc)}


@router.delete("/email-providers/{provider_id}")
async def delete_my_email_provider(
    provider_id: str,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    removed = await v7_db.aexecute(
        "DELETE FROM email_providers WHERE id = ? AND owner_user_id = ?",
        (provider_id, ctx.user_id),
    )
    if removed == 0:
        raise HTTPException(status_code=404, detail="Custom email provider not found.")
    return {"ok": True}


@router.post("/email-providers/test")
async def test_my_email_delivery(ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    res = await email_manager.send_email(
        EmailMessagePayload(
            to=str(ctx.user["email"]),
            subject="Plane Alerts — Email Delivery Test",
            text="Your Plane Alerts email delivery is working cleanly.",
            html="<p><strong>Plane Alerts</strong> — your email delivery test succeeded.</p>",
            from_email=DEFAULT_SUMMARY_FROM,
            purpose="diagnostic",
            user_id=ctx.user_id,
        ),
        owner_user_id=ctx.user_id,
    )
    return {
        "ok": res.ok,
        "provider_type": res.provider_type,
        "provider_name": res.provider_name,
        "message_id": res.message_id,
        "error": res.error,
    }


# ── Admin Phase 3 Endpoints (Email Diagnostics & Summary Triggers) ───────────


@admin_phase3_router.post("/email/diagnose")
async def admin_email_diagnose(
    payload: AdminEmailDiagnoseRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    recipient = payload.test_recipient.strip() or str(ctx.user["email"])
    report = await email_manager.diagnose(
        domain=payload.domain.strip() or "mail.xtenrore.com",
        test_recipient=recipient if payload.send_test else None,
        send_test=payload.send_test,
    )
    v7_db.write_audit(
        action="admin_email_diagnose",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="email",
        target_id=payload.domain,
        ip_address=client_ip(request),
        details={"send_test": payload.send_test},
    )
    return report


@admin_phase3_router.post("/summaries/run-due")
async def admin_run_due_summaries(
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    res = await run_due_daily_summaries(db=v7_db, mailer=email_manager)
    v7_db.write_audit(
        action="admin_run_due_summaries",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="daily_summaries",
        target_id="due",
        ip_address=client_ip(request),
        details={"processed": res.get("processed", 0)},
    )
    return res


@admin_phase3_router.post("/users/{user_id}/run-summary")
async def admin_run_user_summary(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_csrf),
) -> dict[str, Any]:
    try:
        res = await generate_and_deliver_summary_for_user(
            user_id,
            force=True,
            dry_run=False,
            db=v7_db,
            mailer=email_manager,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    v7_db.write_audit(
        action="admin_run_user_summary",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=user_id,
        ip_address=client_ip(request),
        details={"plane_count": res.get("plane_count", 0)},
    )
    return {"summary": res}
