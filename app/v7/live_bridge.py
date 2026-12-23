"""Bridge connecting Plane Alerts v7 user_profiles to the live deterministic ADS-B monitor.

Maps active v7 user profiles (location, radius, chosen aircraft categories,
custom ICAO types, disabled types, and altitude/elevation bounds) into the
proven shared-region deterministic 3D CPA & Route Oracle monitor loop without
requiring Telegram, then dispatches qualifying alerts to Native Web Push
(plus opt-in Legacy Telegram) and records passes into `spotted_passes`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from typing import Any
from urllib.parse import urlencode

from app.aircraft.categories import AIRCRAFT_CATEGORIES, validate_icao_code
from app.bot.flight_links import adsb_fi_url, adsb_lol_url, flightradar24_url
from app.intelligence.solar_conditions import cached_cloud_cover_pct, evaluate_spotting_conditions
from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import notification_dispatcher
from app.v7.db import V7Database, utc_now_iso, v7_db
from app.v7.profile_rules import coerce_profile_rules
from app.v7.rarity import infer_category, record_spotted_pass

logger = logging.getLogger(__name__)

# Deterministic negative synthetic user IDs never collide with positive Telegram user IDs.
_synthetic_to_v7: dict[int, dict[str, Any]] = {}
_recorded_pass_keys: set[tuple[str, str]] = set()
_dispatched_push_keys: dict[tuple[str, str], float] = {}
_dispatched_icao_cooldown: dict[tuple[str, str], float] = {}
_suppressed_push_keys: dict[tuple[str, str], tuple[float, str]] = {}
_MAX_RECORDED_KEYS = 4096
_PER_AIRCRAFT_PUSH_COOLDOWN_S = 600.0
_LIVE_ALERT_STAGES = frozenset({"prepare", "camera_ready", "photo_now"})


def v7_synthetic_user_id(v7_user_id: str) -> int:
    digest = hashlib.blake2b(str(v7_user_id).encode("utf-8"), digest_size=6).hexdigest()
    return -(int(digest, 16) + 10_000)


def is_v7_synthetic_user(user_id: int) -> bool:
    return int(user_id) < 0 and int(user_id) in _synthetic_to_v7


def get_v7_binding(user_id: int) -> dict[str, Any] | None:
    return _synthetic_to_v7.get(int(user_id))


def invalidate_live_v7_monitor_cache() -> None:
    """Trigger immediate refresh of the in-process v4.8 storage runtime when v7 profiles change."""
    try:
        from app.storage_runtime_v48 import storage_runtime

        storage_runtime.invalidate_user_config()
    except Exception:
        logger.debug("v7_storage_runtime_invalidate_skipped", exc_info=True)


def persist_v7_observer_elevation(
    synthetic_user_id: int,
    expected_lat: float,
    expected_lon: float,
    elevation_m: float,
    *,
    source: str = "open-meteo-terrain",
    db: V7Database | None = None,
) -> bool:
    """Persist resolved terrain elevation on the active v7 profile with coordinate guard."""
    target_db = db if db is not None else v7_db
    binding = get_v7_binding(synthetic_user_id)
    if not binding:
        return False
    profile_id = str(binding.get("profile_id") or "")
    if not profile_id or not target_db.path.is_file():
        return False
    try:
        updated = target_db.execute(
            """
            UPDATE user_profiles
            SET elevation_m = ?, elevation_source = ?, elevation_updated_at = ?
            WHERE id = ?
              AND latitude IS NOT NULL
              AND longitude IS NOT NULL
              AND ABS(latitude - ?) <= 1e-6
              AND ABS(longitude - ?) <= 1e-6
            """,
            (
                float(elevation_m),
                str(source),
                utc_now_iso(),
                profile_id,
                float(expected_lat),
                float(expected_lon),
            ),
        )
    except Exception:
        logger.debug("v7_observer_elevation_persist_failed profile=%s", profile_id, exc_info=True)
        return False
    if int(updated or 0) <= 0:
        return False
    invalidate_live_v7_monitor_cache()
    return True


def normalize_profile_filter(raw: dict[str, Any] | None, *, default_all: bool = False) -> dict[str, list[str]]:
    """Normalize a v7 profile aircraft filter into canonical categories/custom/disabled lists."""
    src = raw if isinstance(raw, dict) else {}
    valid_cats = set(AIRCRAFT_CATEGORIES.keys())

    raw_cats = src.get("selected_categories")
    if not isinstance(raw_cats, list):
        raw_cats = src.get("categories") if isinstance(src.get("categories"), list) else []
    selected_categories: list[str] = []
    seen_cats: set[str] = set()
    for item in raw_cats:
        name = str(item or "").strip()
        if name in valid_cats and name not in seen_cats:
            selected_categories.append(name)
            seen_cats.add(name)

    raw_custom = src.get("custom_aircraft")
    if not isinstance(raw_custom, list):
        raw_custom = []
    custom_aircraft: list[str] = []
    seen_custom: set[str] = set()
    for item in raw_custom:
        code = str(item or "").strip().upper()
        if validate_icao_code(code) and code not in seen_custom:
            custom_aircraft.append(code)
            seen_custom.add(code)

    raw_disabled = src.get("disabled_types")
    if not isinstance(raw_disabled, list):
        raw_disabled = []
    disabled_types: list[str] = []
    seen_disabled: set[str] = set()
    for item in raw_disabled:
        code = str(item or "").strip().upper()
        if validate_icao_code(code) and code not in seen_disabled:
            disabled_types.append(code)
            seen_disabled.add(code)

    if "All Aircraft" in seen_cats:
        selected_categories = ["All Aircraft"]
    elif default_all and not selected_categories and not custom_aircraft:
        selected_categories = ["All Aircraft"]

    return {
        "selected_categories": selected_categories,
        "custom_aircraft": custom_aircraft,
        "disabled_types": disabled_types,
    }


def _monitor_user_from_row(row: dict[str, Any]) -> dict[str, Any] | None:
    """Turn one stored profile into the worker's user record, or None when it has no channel."""
    has_channel = (
        int(row.get("active_push_count") or 0) > 0
        or int(row.get("active_tg_count") or 0) > 0
        or int(row.get("summary_enabled") or 0) > 0
    )
    if not has_channel:
        return None
    try:
        raw_filter = json.loads(row.get("filter_json") or "{}")
    except Exception:
        raw_filter = {}
    # A profile saved with nothing selected means "nothing". Only a profile that never
    # stored a selection falls back to every aircraft.
    chose = isinstance(raw_filter, dict) and "selected_categories" in raw_filter
    flt = normalize_profile_filter(raw_filter, default_all=not chose)
    if not flt["selected_categories"] and not flt["custom_aircraft"]:
        return None

    try:
        raw_rules = coerce_profile_rules(json.loads(row.get("rules_json") or "{}"))
    except ValueError:
        raw_rules = coerce_profile_rules({})
    poor_mode = raw_rules["poor_conditions_mode"]
    poor_cloud_pct = float(raw_rules.get("poor_cloud_threshold_pct", 80.0))

    v7_uid = str(row["user_id"])
    synth_uid = v7_synthetic_user_id(v7_uid)
    _synthetic_to_v7[synth_uid] = {
        "v7_user_id": v7_uid,
        "profile_id": str(row["profile_id"]),
        "profile_name": str(row["profile_name"] or "Default"),
        "latitude": float(row["latitude"]),
        "longitude": float(row["longitude"]),
        "min_alt_ft": row.get("min_alt_ft"),
        "max_alt_ft": row.get("max_alt_ft"),
        "min_elevation_deg": row.get("min_elevation_deg"),
        "poor_conditions_mode": poor_mode,
        "poor_cloud_threshold_pct": poor_cloud_pct,
    }

    rev = str(row.get("updated_at") or "v7")
    is_all = "All Aircraft" in flt["selected_categories"]
    disabled_set = {c.upper() for c in flt["disabled_types"]}
    expanded_selected_types: set[str] = set()
    if not is_all:
        for code in flt["custom_aircraft"]:
            expanded_selected_types.add(code.upper())
        for cat_name in flt["selected_categories"]:
            for code in AIRCRAFT_CATEGORIES.get(cat_name, []):
                expanded_selected_types.add(str(code).upper())
        expanded_selected_types -= disabled_set
    explicit_filter = {
        "mode": "all" if is_all else "selected",
        "selected_categories": [],
        "selected_types": sorted(expanded_selected_types),
        "excluded_types": sorted(disabled_set),
    }
    filter_rules: dict[str, Any] = {
        "profile": {
            "min_altitude_ft": row.get("min_alt_ft"),
            "max_altitude_ft": row.get("max_alt_ft"),
        },
        "categories": {},
        "aircraft": {},
        "excluded_airlines": list(raw_rules.get("excluded_airlines") or []),
        "excluded_airlines_by_type": dict(raw_rules.get("excluded_airlines_by_type") or {}),
        "custom_predicates": list(raw_rules.get("custom_predicates") or []),
    }
    loc_payload: dict[str, Any] = {
        "user_id": synth_uid,
        "latitude": float(row["latitude"]),
        "longitude": float(row["longitude"]),
        "radius_km": float(row.get("radius_km") or 15.0),
        "config_revision": rev,
    }
    if row.get("elevation_m") is not None:
        try:
            loc_payload["elevation_m"] = float(row["elevation_m"])
        except (TypeError, ValueError):
            pass
    return (
        {
            "user_id": synth_uid,
            "v7_user_id": v7_uid,
            "location": loc_payload,
            "preferences": {
                "user_id": synth_uid,
                "active_profile_id": str(row["profile_id"]),
                "selected_categories": flt["selected_categories"],
                "custom_aircraft": flt["custom_aircraft"],
                "disabled_types": flt["disabled_types"],
                "aircraft_filter": explicit_filter,
                "filter_rules": filter_rules,
                "min_alt_ft": row.get("min_alt_ft"),
                "max_alt_ft": row.get("max_alt_ft"),
                "min_elevation_deg": row.get("min_elevation_deg"),
                "config_revision": rev,
            },
            "admin_control": {},
        }
    )


def load_active_v7_monitor_users(db: V7Database = v7_db) -> list[dict[str, Any]]:
    """Return active v7 profiles formatted for the deterministic monitor worker."""
    try:
        if not db.path.is_file():
            return []
        rows = db.fetch_all(
            """
            SELECT p.id AS profile_id, p.user_id, p.name AS profile_name,
                   p.latitude, p.longitude, p.radius_km, p.elevation_m,
                   p.min_alt_ft, p.max_alt_ft, p.min_elevation_deg,
                   p.filter_json, p.rules_json, p.notifications_enabled, p.updated_at,
                   u.username, u.timezone,
                   (SELECT COUNT(*) FROM push_subscriptions ps WHERE ps.user_id = u.id AND ps.is_active = 1) AS active_push_count,
                   (SELECT COUNT(*) FROM legacy_telegram_links tg WHERE tg.user_id = u.id AND tg.enabled = 1) AS active_tg_count,
                   (SELECT COALESCE(ds.enabled, 0) FROM daily_summary_settings ds WHERE ds.user_id = u.id) AS summary_enabled
            FROM user_profiles p
            JOIN users u ON u.id = p.user_id
            WHERE u.is_suspended = 0
              AND p.is_active = 1
              AND p.notifications_enabled = 1
              AND p.latitude IS NOT NULL
              AND p.longitude IS NOT NULL
            """
        )
    except Exception:
        logger.exception("v7_live_bridge_load_failed action=keep_previous_users")
        raise

    out: list[dict[str, Any]] = []
    active_uids: set[int] = set()
    for row in rows:
        # One unreadable profile must never silence everybody else's alerts.
        try:
            user = _monitor_user_from_row(row)
        except Exception:
            logger.exception("v7_live_bridge_profile_skipped profile=%s", row.get("profile_id"))
            continue
        if user is not None:
            active_uids.add(user["user_id"])
            out.append(user)

    # Prune bindings for removed/deactivated v7 profiles
    for existing_uid in list(_synthetic_to_v7):
        if existing_uid not in active_uids:
            _synthetic_to_v7.pop(existing_uid, None)

    return out


def _fmt_eta(seconds: float | None) -> str:
    if seconds is None:
        return "now"
    s = max(0, int(round(seconds)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _stage_title(stage: str, callsign: str, ac_type: str) -> str:
    ident = f"{callsign} ({ac_type})" if callsign and ac_type and callsign != ac_type else (callsign or ac_type or "Aircraft")
    return {
        "prepare": f"{ident} approaching",
        "camera_ready": f"{ident} nearby",
        "photo_now": f"{ident} overhead",
        "passed": f"{ident} passed",
        "cancelled": f"{ident} turned away",
    }.get(stage, f"{ident}")[:48]


def _infer_category(aircraft_type: str) -> str:
    """Category label for a type, or an empty string for an ordinary airliner."""
    category = infer_category(aircraft_type) if aircraft_type else ""
    return "" if category == "Commercial" else category


async def dispatch_v7_approach_notification(
    synthetic_user_id: int,
    aircraft: Any,
    prediction: Any,
    stage: str,
    notification_id: str,
    message_id: int | None = None,
    *,
    db: V7Database = v7_db,
) -> int | None:
    """Deliver a deterministic approach/pass alert to a v7 user via Web Push + optional Legacy Telegram."""
    binding = get_v7_binding(synthetic_user_id)
    if not binding:
        return None

    v7_user_id = str(binding["v7_user_id"])
    callsign = str(getattr(aircraft, "callsign", "") or "").strip().upper()
    ac_type = str(getattr(aircraft, "aircraft_type", "") or getattr(aircraft, "display_type", "") or "Aircraft").strip().upper()
    icao_hex = str(getattr(aircraft, "icao24", "") or "").strip().upper()
    alt_m = getattr(aircraft, "altitude", None)
    alt_ft = int(round(float(alt_m) * 3.28084)) if alt_m is not None else None
    gs_kt = int(round(float(aircraft.ground_speed))) if getattr(aircraft, "ground_speed", None) is not None else None
    cpa_km = getattr(prediction, "projected_closest_km", None)
    eta_s = getattr(prediction, "time_to_cpa_s", None)

    # Evaluate local solar + cloud spotting conditions (nighttime / heavy clouds)
    cond_assessment = None
    if binding.get("latitude") is not None and binding.get("longitude") is not None:
        obs_lat = float(binding["latitude"])
        obs_lon = float(binding["longitude"])
        cloud_pct = cached_cloud_cover_pct(obs_lat, obs_lon)
        cond_assessment = evaluate_spotting_conditions(
            obs_lat,
            obs_lon,
            cloud_cover_pct=cloud_pct,
            cloud_threshold_pct=float(binding.get("poor_cloud_threshold_pct") or 80.0),
        )
        if cond_assessment.conditions_poor and binding.get("poor_conditions_mode") == "suppress":
            from app.worker.notifications import set_last_delivery_suppressed_reason

            set_last_delivery_suppressed_reason("poor_conditions")
            if len(_suppressed_push_keys) >= _MAX_RECORDED_KEYS:
                _suppressed_push_keys.clear()
            _suppressed_push_keys[(v7_user_id, notification_id or f"{icao_hex}:{stage}")] = (time.monotonic(), "poor_conditions")
            logger.info(
                "v7_alert_suppressed_poor_conditions user=%s callsign=%s reasons=%s",
                v7_user_id,
                callsign,
                cond_assessment.reasons,
            )
            return None

    parts: list[str] = []
    if cpa_km is not None:
        parts.append(f"CPA {float(cpa_km):.1f} km")
    if stage in {"prepare", "camera_ready", "photo_now"} and eta_s is not None:
        parts.append(f"ETA {_fmt_eta(float(eta_s))}")
    if alt_ft is not None:
        parts.append(f"{alt_ft:,} ft")
    if gs_kt is not None:
        parts.append(f"{gs_kt} kt")
    parts.append(f"Profile: {binding['profile_name']}")
    if cond_assessment is not None and cond_assessment.conditions_poor:
        parts.append(f"Warning: {cond_assessment.badge_text}")

    title = _stage_title(stage, callsign, ac_type)
    body = " · ".join(parts)

    # Record spotted pass into v7 SQLite (once per notification_id) so Flight Feed & Daily AI Summary stay live
    cat = _infer_category(ac_type)
    registration = str(getattr(aircraft, "registration", "") or "").strip().upper()
    operator = str(getattr(aircraft, "operator", "") or "").strip()
    rarity_score: int | None = None
    rarity_reasons: list[str] = []
    recorded_pass_id: str = ""
    pass_key = (v7_user_id, notification_id or f"{icao_hex}:{stage}")
    if stage in {"prepare", "camera_ready", "photo_now", "passed"} and pass_key not in _recorded_pass_keys:
        try:
            if len(_recorded_pass_keys) >= _MAX_RECORDED_KEYS:
                _recorded_pass_keys.clear()
            _recorded_pass_keys.add(pass_key)
            max_elev = None
            if alt_m is not None and cpa_km is not None and cpa_km > 0:
                max_elev = round(math.degrees(math.atan2(max(0.0, float(alt_m)), float(cpa_km) * 1000.0)), 1)
            rec = record_spotted_pass(
                user_id=v7_user_id,
                icao_hex=icao_hex or "000000",
                callsign=callsign,
                registration=registration,
                aircraft_type=ac_type,
                operator=operator,
                category=cat,
                is_military=(cat == "Military"),
                is_gov=(cat == "Government"),
                cpa_km=float(cpa_km) if cpa_km is not None else None,
                min_alt_ft=alt_ft,
                max_elevation_deg=max_elev,
                profile_id=binding.get("profile_id"),
                notification_id=notification_id,
                same_pass_window_s=_PER_AIRCRAFT_PUSH_COOLDOWN_S,
                db=db,
            )
            if isinstance(rec, dict):
                recorded_pass_id = str(rec.get("id") or "")
                rarity_score = rec.get("rarity_score")
                rarity_reasons = list(rec.get("rarity_reasons") or [])
        except Exception:
            logger.debug("v7_record_spotted_pass_failed user=%s", v7_user_id, exc_info=True)

    # Web Push (Apple APNs / Android FCM) cannot silently edit lock-screen messages every 5s.
    # Only send ONE crisp notification per aircraft pass (initial arrival), never re-push
    # Telegram live-countdown edits (`message_id is not None`) or passed/cancelled updates.
    if message_id is not None:
        return int(message_id)
    if stage not in _LIVE_ALERT_STAGES:
        from app.worker.notifications import set_last_delivery_suppressed_reason

        set_last_delivery_suppressed_reason("non_live_stage")
        return None

    now_mono = time.monotonic()
    push_key = (v7_user_id, notification_id or f"{icao_hex}:{stage}")
    suppressed_entry = _suppressed_push_keys.get(push_key)
    if suppressed_entry is not None and (now_mono - suppressed_entry[0]) < _PER_AIRCRAFT_PUSH_COOLDOWN_S:
        from app.worker.notifications import set_last_delivery_suppressed_reason

        set_last_delivery_suppressed_reason(suppressed_entry[1])
        return None
    if push_key in _dispatched_push_keys and (now_mono - _dispatched_push_keys[push_key]) < _PER_AIRCRAFT_PUSH_COOLDOWN_S:
        return abs(hash(notification_id or icao_hex)) % 2_000_000_000 + 1
    if icao_hex:
        icao_key = (v7_user_id, icao_hex)
        last_sent = _dispatched_icao_cooldown.get(icao_key)
        if last_sent is not None and (now_mono - last_sent) < _PER_AIRCRAFT_PUSH_COOLDOWN_S:
            return abs(hash(notification_id or icao_hex)) % 2_000_000_000 + 1

    deep_link_params: dict[str, str] = {"plane": "1"}
    if recorded_pass_id:
        deep_link_params["pass_id"] = recorded_pass_id
    if icao_hex:
        deep_link_params["icao"] = icao_hex
    if callsign:
        deep_link_params["callsign"] = callsign
    if ac_type:
        deep_link_params["type"] = ac_type
    if registration:
        deep_link_params["reg"] = registration
    if cpa_km is not None:
        deep_link_params["cpa"] = f"{float(cpa_km):.1f}"
    if alt_ft is not None:
        deep_link_params["alt"] = str(alt_ft)
    if gs_kt is not None:
        deep_link_params["gs"] = str(gs_kt)
    if eta_s is not None:
        deep_link_params["eta"] = str(max(0, int(round(float(eta_s)))))
    plane_deep_link = f"/app?{urlencode(deep_link_params)}"

    fi_url = adsb_fi_url(callsign=callsign, icao24=icao_hex) or ""
    lol_url = adsb_lol_url(callsign=callsign, icao24=icao_hex) or ""
    fr24 = flightradar24_url(callsign=callsign, icao24=icao_hex, registration=registration) or ""

    payload = FlightAlertPayload(
        title=title,
        body=body,
        kind="flight_alert",
        callsign=callsign,
        icao_hex=icao_hex,
        aircraft_type=ac_type,
        registration=registration,
        category=cat,
        state=str(getattr(prediction, "state", "") or stage),
        confidence=str(getattr(prediction, "confidence", "") or ""),
        eta_seconds=float(eta_s) if eta_s is not None else None,
        cpa_km=float(cpa_km) if cpa_km is not None else None,
        altitude_ft=alt_ft,
        rarity_score=rarity_score,
        rarity_reasons=rarity_reasons,
        url=plane_deep_link,
        adsb_url=fi_url,
        tag=f"plane-pass-{icao_hex or notification_id}",
        urgency="high",
        ttl_seconds=60,
        renotify=False,
        extra={
            "stage": stage,
            "notification_id": notification_id,
            "pass_id": recorded_pass_id,
            "registration": registration,
            "operator": operator,
            "ground_speed_kt": gs_kt,
            "fr24_url": fr24,
            "adsb_fi_url": fi_url,
            "adsb_lol_url": lol_url,
            "spotting_conditions": cond_assessment.to_dict() if cond_assessment is not None else None,
        },
    )
    try:
        res = await notification_dispatcher.dispatch_to_user(v7_user_id, payload)
        total_delivered = int(res.get("total_delivered") or 0)
        total_failed = int(res.get("total_failed") or 0)
        total_expired = int(res.get("total_expired") or 0)
        delivered = total_delivered > 0 or bool(res.get("ok"))
        no_active_channel = (not delivered) and total_failed == 0 and total_expired == 0
    except Exception:
        logger.debug("v7_push_dispatch_failed user=%s", v7_user_id, exc_info=True)
        delivered = False
        no_active_channel = False

    if delivered:
        if len(_dispatched_push_keys) >= _MAX_RECORDED_KEYS:
            _dispatched_push_keys.clear()
        if len(_dispatched_icao_cooldown) >= _MAX_RECORDED_KEYS:
            _dispatched_icao_cooldown.clear()
        _dispatched_push_keys[push_key] = now_mono
        if icao_hex:
            _dispatched_icao_cooldown[(v7_user_id, icao_hex)] = now_mono
        return abs(hash(notification_id or icao_hex)) % 2_000_000_000 + 1
    if no_active_channel:
        from app.worker.notifications import set_last_delivery_suppressed_reason

        set_last_delivery_suppressed_reason("no_active_channel")
        if len(_suppressed_push_keys) >= _MAX_RECORDED_KEYS:
            _suppressed_push_keys.clear()
        _suppressed_push_keys[push_key] = (now_mono, "no_active_channel")
    return None


async def dispatch_v7_basic_notification(
    synthetic_user_id: int,
    aircraft: Any,
    distance_km: float,
    notification_id: str = "",
    eta_seconds: float | None = None,
    *,
    db: V7Database = v7_db,
) -> bool:
    """Fallback v7 Web Push dispatch when basic send_aircraft_notification is invoked."""
    from types import SimpleNamespace

    pred = SimpleNamespace(
        projected_closest_km=float(distance_km),
        current_distance_km=float(distance_km),
        time_to_cpa_s=eta_seconds,
        state="Approaching",
        confidence="High",
    )
    msg_id = await dispatch_v7_approach_notification(
        synthetic_user_id,
        aircraft,
        pred,
        "prepare",
        notification_id or f"basic-{getattr(aircraft, 'icao24', '')}",
        None,
        db=db,
    )
    return msg_id is not None
