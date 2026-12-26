"""Onboarding state, Setting Requests (-> Prediction Lab), AI Profile Builder & Smart r=15km Location routes."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.aircraft.filtering import compile_filter
from app.intelligence.solar_conditions import cached_cloud_cover_pct, evaluate_spotting_conditions
from app.intelligence.trajectory import haversine_km
from app.v7.ai_profile_builder import add_to_profile, as_an_addition, build_ai_profile_draft, find_target_profile
from app.v7.db import OneConnection, utc_now_iso, v7_db
from app.v7.profile_rules import coerce_profile_rules
from app.v7.live_bridge import invalidate_live_v7_monitor_cache, normalize_profile_filter
from app.v7.security import AuthContext, require_auth, require_auth_csrf
from app.v7.user_routes import check_room_for_profile

router = APIRouter(prefix="/me", tags=["v7-smart-onboarding"])

# Smart location circle radius (yarıçap r = 15 km), covering worst-case ~150 km/h ground movement.
SMART_CIRCLE_RADIUS_KM = 15.0
SMART_MAX_GROUND_SPEED_KMH = 150.0
BACKGROUND_GPS_NOTICE = (
    "Live and Smart location updates will not run while the app is closed in the background "
    "(mobile browsers pause background GPS). Keep Plane Alerts open for the best experience."
)


class OnboardingPatchRequest(BaseModel):
    step: str | None = Field(default=None, max_length=48)
    pwa_acknowledged: bool | None = None
    location_choice: str | None = Field(default=None, max_length=32)
    profile_preset: str | None = Field(default=None, max_length=48)
    daily_summary_enabled: bool | None = None
    completed: bool | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class SettingRequestCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=120)
    description: str = Field(default="", max_length=2000)
    context: dict[str, Any] = Field(default_factory=dict)


class AiProfileDraftRequest(BaseModel):
    prompt: str = Field(..., min_length=2, max_length=1000)
    profile_name: str | None = Field(default=None, max_length=40)
    use_remote_ai: bool = True
    # A saved profile the rules go into, "new" for a new one, nothing: the words decide.
    profile_id: str | None = Field(default=None, max_length=64)


class AiProfileApplyRequest(BaseModel):
    draft: dict[str, Any]
    profile_id: str | None = Field(default=None, max_length=64)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    activate: bool = True


class LocationModePatchRequest(BaseModel):
    profile_id: str | None = None
    location_mode: str = Field(..., pattern="^(fixed|live|smart_15km)$")
    location_interval_minutes: int = Field(default=5, ge=1, le=60)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)


class LocationPingRequest(BaseModel):
    profile_id: str | None = None
    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)
    accuracy_m: float | None = Field(default=None, ge=0.0, le=100000.0)


def ray_closest_distance_to_point_km(
    obs_lat: float,
    obs_lon: float,
    ac_lat: float,
    ac_lon: float,
    heading_deg: float | None,
    ground_speed_kt: float | None,
    *,
    horizon_s: float = 900.0,
) -> tuple[float, float]:
    """Compute (closest_distance_km, time_to_cpa_s) of an aircraft ray to (obs_lat, obs_lon)."""
    current_dist = haversine_km(obs_lat, obs_lon, ac_lat, ac_lon)
    if heading_deg is None or ground_speed_kt is None or ground_speed_kt < 25.0:
        return current_dist, 0.0

    # Local East-North tangent plane centered at observer (km)
    cos_lat = max(0.05, math.cos(math.radians(obs_lat)))
    dx = (ac_lon - obs_lon) * 111.320 * cos_lat
    dy = (ac_lat - obs_lat) * 110.574

    speed_kms = (float(ground_speed_kt) * 1.852) / 3600.0
    hdg_rad = math.radians(float(heading_deg) % 360.0)
    vx = speed_kms * math.sin(hdg_rad)
    vy = speed_kms * math.cos(hdg_rad)
    v2 = vx * vx + vy * vy
    if v2 <= 1e-12:
        return current_dist, 0.0

    t_cpa = -(dx * vx + dy * vy) / v2
    t_clamped = max(0.0, min(float(horizon_s), t_cpa))
    cx = dx + vx * t_clamped
    cy = dy + vy * t_clamped
    return math.hypot(cx, cy), t_clamped


def evaluate_smart_15km_circle_threats(
    *,
    anchor_lat: float,
    anchor_lon: float,
    profile_radius_km: float,
    preferences: dict[str, Any],
    aircraft_list: list[Any],
    circle_radius_km: float = SMART_CIRCLE_RADIUS_KM,
    horizon_s: float = 900.0,
) -> dict[str, Any]:
    """Check if any profile-matching aircraft is projected to enter the r=15km user circle.

    Only aircraft matching the user's active profile filter are evaluated.
    When any matching aircraft's projected ray intersects the r=15km circle (plus
    profile alert radius), returns `should_pull_gps=True` so the client refreshes
    the user's live position to verify whether the plane is heading directly over them.
    """
    compiled = compile_filter(preferences)
    # Any point inside circle r=15km is threatened if ray passes within r + effective_radius
    threats: list[dict[str, Any]] = []

    for ac in aircraft_list:
        ac_lat = getattr(ac, "latitude", None)
        ac_lon = getattr(ac, "longitude", None)
        if ac_lat is None or ac_lon is None:
            continue
        decision = compiled.evaluate(ac, profile_radius_km)
        if not decision.matched:
            continue
        hdg = getattr(ac, "heading", None)
        if hdg is None:
            hdg = getattr(ac, "track", None)
        gs = getattr(ac, "ground_speed", None)
        cpa_to_center_km, t_cpa_s = ray_closest_distance_to_point_km(
            anchor_lat,
            anchor_lon,
            float(ac_lat),
            float(ac_lon),
            float(hdg) if hdg is not None else None,
            float(gs) if gs is not None else None,
            horizon_s=horizon_s,
        )
        # Distance from trajectory to the nearest point ON or INSIDE the r=15km circle
        dist_to_circle_edge_km = max(0.0, cpa_to_center_km - float(circle_radius_km))
        if dist_to_circle_edge_km <= float(decision.radius_km):
            threats.append(
                {
                    "icao_hex": str(getattr(ac, "icao24", "") or "").upper(),
                    "callsign": str(getattr(ac, "callsign", "") or "").strip().upper(),
                    "aircraft_type": str(getattr(ac, "aircraft_type", "") or "").strip().upper(),
                    "cpa_to_circle_center_km": round(cpa_to_center_km, 2),
                    "cpa_to_circle_edge_km": round(dist_to_circle_edge_km, 2),
                    "eta_seconds": int(round(t_cpa_s)),
                }
            )

    threats.sort(key=lambda t: (t["eta_seconds"], t["cpa_to_circle_edge_km"]))
    return {
        "should_pull_gps": len(threats) > 0,
        "circle_radius_km": float(circle_radius_km),
        "max_assumed_speed_kmh": SMART_MAX_GROUND_SPEED_KMH,
        "threat_count": len(threats),
        "matching_threats": threats[:10],
        "background_notice": BACKGROUND_GPS_NOTICE,
    }


async def _append_setting_request_to_prediction_lab(record: dict[str, Any]) -> None:
    """Persist user 'Request a Setting' entries into Prediction Lab evidence queue."""
    try:
        import inspect
        from app.prediction_lab_files_v55 import append_evidence

        res = append_evidence(
            {
                "kind": "user_setting_request",
                "captured_at": datetime.now(timezone.utc),
                **record,
            }
        )
        if inspect.isawaitable(res):
            await res
    except Exception:
        pass

    # Also drop a copy in ops-data/research-findings if present on CT100 SSD
    try:
        inbox = Path("/home/Plane Alerts/ops-data/research-findings/setting_requests.ndjson")
        if inbox.parent.exists():
            with inbox.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        pass


# ── Onboarding State & Setting Requests ──────────────────────────────────────


@router.get("/onboarding")
async def get_my_onboarding(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    user_row = await v7_db.afetch_one(
        "SELECT onboarding_state_json, onboarding_completed_at FROM users WHERE id = ?",
        (ctx.user_id,),
    ) or {}
    profile_count_row = await v7_db.afetch_one(
        "SELECT COUNT(*) AS c FROM user_profiles WHERE user_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL",
        (ctx.user_id,),
    ) or {"c": 0}
    has_location_profile = int(profile_count_row.get("c") or 0) > 0
    try:
        state = json.loads(user_row.get("onboarding_state_json") or "{}")
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    completed_at = user_row.get("onboarding_completed_at")
    # Show onboarding ONLY when not completed AND essential setup (location/profile) is missing
    needs_onboarding = (not bool(completed_at)) and (not has_location_profile)
    return {
        "needs_onboarding": needs_onboarding,
        "completed": bool(completed_at) or has_location_profile,
        "completed_at": completed_at,
        "has_location_profile": has_location_profile,
        "state": state,
    }


@router.patch("/onboarding")
async def update_my_onboarding(
    payload: OnboardingPatchRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    row = await v7_db.afetch_one(
        "SELECT onboarding_state_json, onboarding_completed_at FROM users WHERE id = ?",
        (ctx.user_id,),
    ) or {}
    try:
        state = json.loads(row.get("onboarding_state_json") or "{}")
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}

    if payload.step is not None:
        state["step"] = payload.step
    if payload.pwa_acknowledged is not None:
        state["pwa_acknowledged"] = bool(payload.pwa_acknowledged)
    if payload.location_choice is not None:
        state["location_choice"] = payload.location_choice
    if payload.profile_preset is not None:
        state["profile_preset"] = payload.profile_preset
    if payload.daily_summary_enabled is not None:
        state["daily_summary_enabled"] = bool(payload.daily_summary_enabled)
    if payload.extra:
        state.update(payload.extra)

    now = utc_now_iso()
    completed_at = row.get("onboarding_completed_at")
    if payload.completed is True:
        completed_at = now
    elif payload.completed is False:
        completed_at = None

    await v7_db.aexecute(
        "UPDATE users SET onboarding_state_json = ?, onboarding_completed_at = ?, updated_at = ? WHERE id = ?",
        (json.dumps(state, separators=(",", ":")), completed_at, now, ctx.user_id),
    )
    return {
        "ok": True,
        "completed": bool(completed_at),
        "completed_at": completed_at,
        "state": state,
    }


@router.post("/setting-requests")
async def create_setting_request(
    payload: SettingRequestCreate,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    req_id = str(uuid4())
    now = utc_now_iso()
    await v7_db.aexecute(
        """
        INSERT INTO setting_requests (id, user_id, title, description, context_json, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'submitted', ?)
        """,
        (
            req_id,
            ctx.user_id,
            payload.title.strip(),
            payload.description.strip(),
            json.dumps(payload.context or {}, separators=(",", ":")),
            now,
        ),
    )
    await _append_setting_request_to_prediction_lab(
        {
            "request_id": req_id,
            "user_id": ctx.user_id,
            "title": payload.title.strip(),
            "description": payload.description.strip(),
            "context": payload.context or {},
            "created_at": now,
        }
    )
    return {"ok": True, "id": req_id, "status": "submitted"}


# ── AI Profile Builder ───────────────────────────────────────────────────────


@router.post("/profiles/ai-draft")
async def ai_profile_draft(
    payload: AiProfileDraftRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    profiles = [_opened(row) for row in await v7_db.afetch_all("SELECT * FROM user_profiles WHERE user_id = ?", (ctx.user_id,))]
    target, wish = None, payload.prompt
    if payload.profile_id != "new":
        target, wish = find_target_profile(payload.prompt, profiles)
        if payload.profile_id:
            target = next((p for p in profiles if p["id"] == payload.profile_id), None)
            if target is None:
                raise HTTPException(status_code=404, detail="Profile not found.")
    answer = await build_ai_profile_draft(
        wish,
        profile_name=target["name"] if target else payload.profile_name,
        use_remote_ai=payload.use_remote_ai,
    )
    if target is None or answer["status"] != "ready":
        return {**answer, "profile": None}
    draft = as_an_addition({**answer["draft"], "name": target["name"]}, wish)
    _, changes = add_to_profile(target, draft)
    return {
        **answer,
        "draft": draft,
        "message": f"{target['name']} will be changed." if changes else f"{target['name']} already does this. Nothing would change.",
        "profile": {"id": target["id"], "name": target["name"]},
        "changes": changes,
    }


def _opened(row: dict[str, Any]) -> dict[str, Any]:
    def stored(name: str) -> dict[str, Any]:
        try:
            value = json.loads(row[name] or "{}")
        except ValueError:
            value = {}
        return value if isinstance(value, dict) else {}

    return {**row, "filter": stored("filter_json"), "rules": stored("rules_json")}


@router.post("/profiles/ai-apply")
async def ai_profile_apply(
    payload: AiProfileApplyRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    draft = payload.draft or {}
    if payload.profile_id:
        return await _add_to_saved_profile(ctx, payload.profile_id, draft)
    name = str(draft.get("name") or "").strip()[:40]
    if not name:
        raise HTTPException(status_code=400, detail="Profile name is required before saving.")

    # Fall back to the user's active profile coordinates if not provided in request
    lat = payload.latitude
    lon = payload.longitude
    if lat is None or lon is None:
        active_prof = await v7_db.afetch_one(
            "SELECT latitude, longitude, radius_km FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC LIMIT 1",
            (ctx.user_id,),
        )
        if active_prof:
            lat = active_prof.get("latitude")
            lon = active_prof.get("longitude")

    radius_km = float(draft.get("radius_km") or 15.0)
    flt = normalize_profile_filter(draft.get("filter") if isinstance(draft.get("filter"), dict) else {}, default_all=True)
    rules = coerce_profile_rules(draft.get("rules"))
    if rules.get("custom_predicates") or rules.get("excluded_airlines_by_type") or rules.get("excluded_airlines"):
        rules["is_custom_profile"] = True

    prof_id = str(uuid4())
    now = utc_now_iso()

    def save(books: OneConnection) -> None:
        check_room_for_profile(books, ctx)
        if payload.activate:
            books.execute("UPDATE user_profiles SET is_active = 0 WHERE user_id = ?", (ctx.user_id,))
        books.execute(
            """
            INSERT INTO user_profiles (
                id, user_id, name, is_active, latitude, longitude, radius_km,
                min_alt_ft, max_alt_ft, min_elevation_deg,
                filter_json, rules_json, notifications_enabled, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                prof_id,
                ctx.user_id,
                name,
                1 if payload.activate else 0,
                None if lat is None else float(lat),
                None if lon is None else float(lon),
                radius_km,
                draft.get("min_alt_ft"),
                draft.get("max_alt_ft"),
                None,
                json.dumps(flt, separators=(",", ":")),
                json.dumps(rules, separators=(",", ":")),
                now,
                now,
            ),
        )

    await v7_db.awrite(save)
    invalidate_live_v7_monitor_cache()
    return {
        "ok": True,
        "profile_id": prof_id,
        "name": name,
        "is_custom_profile": bool(rules.get("is_custom_profile")),
        "filter": flt,
        "rules": rules,
    }


async def _add_to_saved_profile(ctx: AuthContext, profile_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    def save(books: OneConnection) -> tuple[str, dict[str, Any], list[str]] | None:
        row = books.fetch_one("SELECT * FROM user_profiles WHERE id = ? AND user_id = ?", (profile_id, ctx.user_id))
        if row is None:
            return None
        after, changes = add_to_profile(_opened(row), draft)
        books.execute(
            """
            UPDATE user_profiles
            SET filter_json = ?, rules_json = ?, radius_km = ?, min_alt_ft = ?, max_alt_ft = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                json.dumps(after["filter"], separators=(",", ":")), json.dumps(after["rules"], separators=(",", ":")),
                after["radius_km"], after["min_alt_ft"], after["max_alt_ft"], utc_now_iso(), profile_id,
            ),
        )
        return str(row["name"]), after, changes

    saved = await v7_db.awrite(save)
    if saved is None:
        raise HTTPException(status_code=404, detail="Profile not found.")
    invalidate_live_v7_monitor_cache()
    name, after, changes = saved
    return {
        "ok": True, "profile_id": profile_id, "name": name, "changes": changes,
        "is_custom_profile": bool(after["rules"].get("is_custom_profile")), "filter": after["filter"], "rules": after["rules"],
    }


# ── Live Location & Smart r=15km Circle Endpoints ────────────────────────────


@router.patch("/location/mode")
async def update_location_mode(
    payload: LocationModePatchRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    if payload.profile_id:
        prof = await v7_db.afetch_one(
            "SELECT * FROM user_profiles WHERE id = ? AND user_id = ?",
            (payload.profile_id, ctx.user_id),
        )
    else:
        prof = await v7_db.afetch_one(
            "SELECT * FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC LIMIT 1",
            (ctx.user_id,),
        )
    if not prof:
        raise HTTPException(status_code=404, detail="No spotting profile found.")

    lat = payload.latitude if payload.latitude is not None else prof.get("latitude")
    lon = payload.longitude if payload.longitude is not None else prof.get("longitude")
    now = utc_now_iso()
    await v7_db.aexecute(
        """
        UPDATE user_profiles
        SET location_mode = ?,
            location_interval_minutes = ?,
            smart_anchor_lat = COALESCE(?, smart_anchor_lat, latitude),
            smart_anchor_lon = COALESCE(?, smart_anchor_lon, longitude),
            updated_at = ?
        WHERE id = ?
        """,
        (
            payload.location_mode,
            int(payload.location_interval_minutes),
            lat,
            lon,
            now,
            prof["id"],
        ),
    )
    invalidate_live_v7_monitor_cache()
    return {
        "ok": True,
        "profile_id": prof["id"],
        "location_mode": payload.location_mode,
        "location_interval_minutes": int(payload.location_interval_minutes),
        "smart_circle_radius_km": SMART_CIRCLE_RADIUS_KM,
        "background_notice": BACKGROUND_GPS_NOTICE,
    }


@router.post("/location/ping")
async def ping_live_location(
    payload: LocationPingRequest,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    if payload.profile_id:
        prof = await v7_db.afetch_one(
            "SELECT * FROM user_profiles WHERE id = ? AND user_id = ?",
            (payload.profile_id, ctx.user_id),
        )
    else:
        prof = await v7_db.afetch_one(
            "SELECT * FROM user_profiles WHERE user_id = ? ORDER BY is_active DESC, created_at ASC LIMIT 1",
            (ctx.user_id,),
        )
    if not prof:
        raise HTTPException(status_code=404, detail="No spotting profile found.")

    prev_lat = prof.get("latitude")
    prev_lon = prof.get("longitude")
    moved_km = (
        haversine_km(float(prev_lat), float(prev_lon), payload.latitude, payload.longitude)
        if prev_lat is not None and prev_lon is not None
        else 999.0
    )
    now = utc_now_iso()
    if moved_km >= 0.5:
        await v7_db.aexecute(
            """
            UPDATE user_profiles
            SET latitude = ?, longitude = ?,
                smart_anchor_lat = ?, smart_anchor_lon = ?,
                elevation_m = NULL, elevation_source = NULL, elevation_updated_at = NULL,
                last_gps_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (payload.latitude, payload.longitude, payload.latitude, payload.longitude, now, now, prof["id"]),
        )
        invalidate_live_v7_monitor_cache()
    else:
        await v7_db.aexecute(
            "UPDATE user_profiles SET smart_anchor_lat = ?, smart_anchor_lon = ?, last_gps_at = ? WHERE id = ?",
            (payload.latitude, payload.longitude, now, prof["id"]),
        )
    return {
        "ok": True,
        "profile_id": prof["id"],
        "moved_km": round(moved_km, 3),
        "updated_profile_coords": moved_km >= 0.5,
        "last_gps_at": now,
    }


@router.get("/location/smart-check")
async def smart_location_check(
    profile_id: str | None = Query(default=None),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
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
            "should_pull_gps": False,
            "circle_radius_km": SMART_CIRCLE_RADIUS_KM,
            "threat_count": 0,
            "matching_threats": [],
            "background_notice": BACKGROUND_GPS_NOTICE,
        }

    anchor_lat = float(prof.get("smart_anchor_lat") if prof.get("smart_anchor_lat") is not None else prof["latitude"])
    anchor_lon = float(prof.get("smart_anchor_lon") if prof.get("smart_anchor_lon") is not None else prof["longitude"])
    flt = normalize_profile_filter(json.loads(prof.get("filter_json") or "{}"), default_all=True)
    rules = coerce_profile_rules(json.loads(prof.get("rules_json") or "{}"))
    prefs = {
        "selected_categories": flt["selected_categories"],
        "custom_aircraft": flt["custom_aircraft"],
        "disabled_types": flt["disabled_types"],
        "filter_rules": {
            "profile": {"min_altitude_ft": prof.get("min_alt_ft"), "max_altitude_ft": prof.get("max_alt_ft")},
            "excluded_airlines": rules.get("excluded_airlines") or [],
            "excluded_airlines_by_type": rules.get("excluded_airlines_by_type") or {},
            "custom_predicates": rules.get("custom_predicates") or [],
        },
    }

    aircraft_list: list[Any] = []
    try:
        from app.intelligence.next60_engine_v61 import recent_live_aircraft

        aircraft_list = recent_live_aircraft()
    except Exception:
        aircraft_list = []

    return evaluate_smart_15km_circle_threats(
        anchor_lat=anchor_lat,
        anchor_lon=anchor_lon,
        profile_radius_km=float(prof.get("radius_km") or 15.0),
        preferences=prefs,
        aircraft_list=aircraft_list,
    )


@router.get("/conditions")
async def get_my_spotting_conditions(
    lat: float = Query(..., ge=-90.0, le=90.0),
    lon: float = Query(..., ge=-180.0, le=180.0),
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    del ctx
    cloud = cached_cloud_cover_pct(lat, lon)
    return evaluate_spotting_conditions(lat, lon, cloud_cover_pct=cloud).to_dict()
