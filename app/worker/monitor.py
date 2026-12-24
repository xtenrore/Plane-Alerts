"""Plane Alerts deterministic spotting-intelligence monitoring loop."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
import hashlib
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.aircraft.ai_judge import ai_judge
from app.aircraft.categories import AIRCRAFT_CATEGORIES, resolve_match_prefixes
from app.aircraft.learner import provider_learner
from app.aircraft.providers import ProviderManager
from app.config import settings
from app.database import get_db, locations_col, preferences_col, system_status_col, users_col
from app.intelligence.camera import recommend_camera
from app.intelligence.lifecycle import (
    INITIAL_ALERT_CONFIRMATIONS_REQUIRED,
    cancelled_latch_allows_reactivation,
    decide_lifecycle,
    prediction_changed,
    resolve_cancellation_confirmation,
    resolve_initial_alert_confirmation,
    should_cancel_active_alert,
    should_finalize_observed_pass,
)
from app.intelligence.celestial import positions as celestial_positions
from app.intelligence.elevation_v51 import resolve_observer_elevation
from app.intelligence.environment import detect_crossing, estimate_atmosphere, estimate_contrail, interpolate_flight_level
from app.intelligence.route_history import route_history_service
from app.intelligence.route_oracle_client_v68 import route_oracle_client
from app.route_oracle.models import LiveSampleInput, RouteOracleQuery
from app.intelligence.trajectory import HistorySample, TrajectoryHistoryStore, predict_trajectory
from app.intelligence.contrails_v61 import (
    estimate_contrail_sac,
    merge_google_and_sac_contrail,
    query_google_contrails_severity,
)
from app.intelligence.terrain_horizon_v61 import (
    evaluate_low_horizon_building_advisory,
    schedule_horizon_mask_warmup,
)
from app.intelligence.upper_air import (
    get_cached_upper_air_layers,
    get_upper_air_profile,
    prefetch_upper_air_cell,
)
from app.intelligence.weather_visibility_v61 import (
    evaluate_spotting_sky_advisory,
    get_cell_sky_snapshot,
)
from app.photography.conditions import get_current_conditions
from app.photography.solar import get_solar_context
from app.intelligence.diagnostics_v6 import is_diagnostics_v6_enabled
from app.intelligence.terrain_visibility_v6 import (
    evaluate_cached_terrain_los,
    evaluate_pass_terrain_visibility,
)
from app.worker.diagnostics_runtime_v6 import (
    classify_suppression_reason_code,
    finalize_phase1_decision,
    prepare_phase1_evaluation_context,
    record_missing_coverage_diagnostic,
)
from app.worker.geo import bounding_box, haversine, km_to_nautical_miles, merge_bounding_boxes
from app.worker.notifications import get_last_delivery_suppressed_reason, send_or_update_approach


def _classify_missing_delivery(default_reason: str) -> tuple[str, str]:
    """Distinguish intentional v7 delivery suppressions from real transport failures."""
    reason = get_last_delivery_suppressed_reason()
    if reason == "poor_conditions":
        return "suppress", "SUPPRESSED_POOR_CONDITIONS"
    if reason == "no_active_channel":
        return "suppress", "SUPPRESSED_NO_DELIVERY_CHANNEL"
    if reason == "non_live_stage":
        return "suppress", "SUPPRESSED_STAGE_NOT_PUSH_ELIGIBLE"
    return "delivery_failure", default_reason
from app.intelligence.traffic_flow import live_flow
from app.worker.optional_work import enrichment, terrain_dem_cache
from app.worker.timing import phase
from app.photography.models import WeatherContext
from app.version import PREDICTION_VERSION
from app.prediction_lab_audit import enqueue_snapshot, enqueue_outcome

logger = logging.getLogger(__name__)
_provider_manager = ProviderManager()
_history = TrajectoryHistoryStore(max_age_s=120, max_samples=64)
_DEFAULT_ENRICHMENT = enrichment
terrain_enrichment = terrain_dem_cache
_last_cycle_time = 0.0
_last_cycle_duration = 0.0
_total_cycles = 0


def _resolve_terrain_cache():
    if enrichment is not _DEFAULT_ENRICHMENT and terrain_enrichment is terrain_dem_cache:
        return enrichment
    return terrain_enrichment


def get_provider_manager() -> ProviderManager:
    return _provider_manager


def get_aircraft_history(icao24: str):
    """Expose a copy of recent samples to the photography service."""
    return _history.get(icao24)


async def init_services() -> None:
    ai_judge.initialize()


def get_cycle_stats() -> dict:
    return {
        "last_cycle_time": _last_cycle_time,
        "last_cycle_duration_ms": round(_last_cycle_duration * 1000, 1),
        "total_cycles": _total_cycles,
    }


async def run_monitor_cycle() -> None:
    try:
        await _monitor_cycle()
    except Exception:
        logger.exception("Monitor cycle failed unexpectedly")


async def _record_worker_heartbeat(active_count: int, notifications_sent: int) -> None:
    try:
        await system_status_col().update_one(
            {"_id": "monitor_worker"},
            {"$set": {
                "last_cycle_time": _last_cycle_time,
                "last_cycle_duration_ms": round(_last_cycle_duration * 1000, 1),
                "total_cycles": _total_cycles,
                "active_users": active_count,
                "notifications_sent_last_cycle": notifications_sent,
                "updated_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
    except Exception:
        pass


def _altitude_relevance_enabled(prefs: dict) -> bool:
    raw = prefs.get("proximity_3d") or {}
    if not isinstance(raw, dict):
        return True
    return bool(raw.get("altitude_relevance", True))


def _queue_observer_elevation(uid: int, loc: dict) -> None:
    """Best-effort optional terrain lookup; never blocks the five-second path."""
    if loc.get("elevation_m") is not None:
        return
    try:
        lat = float(loc["latitude"])
        lon = float(loc["longitude"])
    except (KeyError, TypeError, ValueError):
        return
    enrichment.get(
        ("observer_elevation_v51", int(uid), round(lat, 3), round(lon, 3)),
        lambda: resolve_observer_elevation(int(uid), lat, lon),
        ttl=900,
    )


async def _get_active_users() -> list[dict]:
    cursor = users_col().find({"setup_complete": True}, {"user_id": 1})
    ids = [d["user_id"] async for d in cursor]
    out = []
    for uid in ids:
        loc = await locations_col().find_one({"user_id": uid})
        prefs = await preferences_col().find_one({"user_id": uid})
        if loc and prefs:
            _queue_observer_elevation(int(uid), loc)
            out.append({"user_id": uid, "location": loc, "preferences": prefs})
    try:
        from app.v7.live_bridge import load_active_v7_monitor_users

        for v7_user in load_active_v7_monitor_users():
            _queue_observer_elevation(int(v7_user["user_id"]), v7_user["location"])
            out.append(v7_user)
    except Exception:
        logger.debug("v7_active_users_merge_skipped", exc_info=True)
    return out


def _sample(ac, now: float) -> HistorySample:
    raw = getattr(ac, "timestamp", None)
    age = max(0.0, float(getattr(ac, "position_age_s", 0.0) or 0.0))
    try:
        if raw is not None:
            value = float(raw)
            if value > 1_000_000_000:
                age = max(age, max(0.0, now - value))
            elif 0 <= value < 600:
                age = max(age, value)
    except Exception:
        pass
    sample_kwargs = {}
    if "on_ground" in getattr(HistorySample, "__dataclass_fields__", ()):
        sample_kwargs["on_ground"] = getattr(ac, "on_ground", None)
    return HistorySample(
        timestamp=now - age,
        latitude=float(ac.latitude),
        longitude=float(ac.longitude),
        altitude_m=ac.altitude,
        speed_kts=ac.ground_speed,
        heading_deg=ac.heading,
        vertical_rate_mps=getattr(ac, "vertical_rate_mps", None),
        position_age_s=age,
        **sample_kwargs,
    )


def _spotting_settings(prefs: dict) -> dict:
    raw = prefs.get("spotting") or {}
    clean_iso = raw.get("clean_iso_ceiling")
    return {
        "mode": str(raw.get("mode") or "Standard aviation"),
        "max_auto_iso": int(clean_iso or raw.get("max_auto_iso") or 3200),
        "clean_iso_ceiling": int(clean_iso) if clean_iso is not None else None,
        "shutter_floor": int(raw.get("shutter_floor") or 2000),
        "ev_bias": float(raw.get("ev_bias") or 0.0),
        "approach_alerts": bool(raw.get("approach_alerts", True)),
        "camera_ready_alerts": bool(raw.get("camera_ready_alerts", True)),
        "photo_now_alerts": bool(raw.get("photo_now_alerts", True)),
        "contrail_alerts": bool(raw.get("contrail_alerts", True)),
        "moon_crossing_alerts": bool(raw.get("moon_crossing_alerts", True)),
        "solar_crossing_alerts": bool(raw.get("solar_crossing_alerts", False)),
        "min_confidence": str(raw.get("min_confidence") or "Low"),
    }


def _threshold(label: str) -> float:
    return {"High": .78, "Medium": .58, "Low": .36, "Uncertain": 0}.get(label, .36)


def _watched(prefs: dict) -> set[str]:
    base = set(prefs.get("custom_aircraft", []))
    disabled = set(prefs.get("disabled_types", []))
    for cat in prefs.get("selected_categories", []):
        base.update(t for t in AIRCRAFT_CATEGORIES.get(cat, []) if t not in disabled)
    return resolve_match_prefixes(base)


async def _environment(user: dict, ac, pred, spot: dict) -> dict:
    lat = float(user["location"]["latitude"])
    lon = float(user["location"]["longitude"])
    weather = enrichment.get(("weather", round(lat, 1), round(lon, 1)), lambda: get_current_conditions(lat, lon), ttl=900)
    weather = weather or WeatherContext(timezone="UTC", source_errors=["Weather refresh pending or unavailable"])
    sky_snap = enrichment.get(("sky61", round(lat, 1), round(lon, 1)), lambda: get_cell_sky_snapshot(lat, lon), ttl=900)
    solar = get_solar_context(lat, lon, weather.timezone, subject_latitude=ac.latitude, subject_longitude=ac.longitude)
    atm = estimate_atmosphere(
        temperature_c=weather.temperature_c,
        surface_temperature_c=weather.soil_temperature_0cm_c,
        humidity_pct=weather.relative_humidity_pct,
        visibility_m=weather.visibility_m,
        wind_kmh=weather.wind_speed_kmh,
        solar_wm2=weather.shortwave_radiation_wm2,
        sun_elevation_deg=solar.elevation_deg,
        distance_km=pred.current_distance_km,
        pm25=weather.pm2_5_ugm3,
        aerosol_optical_depth=weather.aerosol_optical_depth,
        precipitation_mm=weather.precipitation_mm,
    )
    contrail = None
    upper_error = None
    if ac.altitude is not None and ac.latitude is not None and ac.longitude is not None:
        ac_lat, ac_lon, ac_alt = float(ac.latitude), float(ac.longitude), float(ac.altitude)
        # Prefer warm in-process upper-air cache first to avoid first-alert pending race
        warm_layers = get_cached_upper_air_layers(ac_lat, ac_lon)
        if warm_layers:
            layers, upper_error = warm_layers, None
        else:
            upper = enrichment.get(
                ("upper", round(ac_lat * 2) / 2, round(ac_lon * 2) / 2),
                lambda: get_upper_air_profile(ac_lat, ac_lon, ac_alt),
                ttl=3600,
            )
            layers, upper_error = upper or ([], "Upper-air refresh pending")
        fl = interpolate_flight_level(layers, ac_alt)
        sac_est = estimate_contrail_sac(fl, ac.aircraft_type or "", altitude_m=ac_alt)
        google_sev = None
        if ac_alt >= 6096.0:
            g_res = enrichment.get(
                ("gcontrail", int(ac_lat // 5), int(ac_lon // 5), int(round((ac_alt * 3.28084) / 1000.0)) * 10),
                lambda: query_google_contrails_severity(ac_lat, ac_lon, ac_alt),
                ttl=1800,
            )
            if isinstance(g_res, tuple):
                google_sev = g_res[0]
        contrail = merge_google_and_sac_contrail(sac_est, google_sev)

    raw_obs_elev = user["location"].get("elevation_m")
    if raw_obs_elev is None:
        raw_obs_elev = user["location"].get("altitude_m")
    try:
        obs_elev = float(raw_obs_elev) if raw_obs_elev is not None else None
    except (TypeError, ValueError):
        obs_elev = None
    _, low_horizon_note = evaluate_low_horizon_building_advisory(
        observer_lat=lat,
        observer_lon=lon,
        observer_elevation_m=obs_elev,
        prediction=pred,
        aircraft_altitude_m=ac.altitude,
    )
    sky_advisory = evaluate_spotting_sky_advisory(
        sky=sky_snap,
        aircraft_altitude_m=ac.altitude,
        prediction=pred,
        observer_lat=lat,
        observer_lon=lon,
        observer_elevation_m=obs_elev,
        low_horizon_advisory=low_horizon_note,
    )
    celestial = celestial_positions(lat, lon)
    sun_cross = moon_cross = None
    if spot["solar_crossing_alerts"] and celestial["sun_azimuth_deg"] is not None and celestial["sun_elevation_deg"] is not None:
        sun_cross = detect_crossing(pred.path, lat, lon, celestial["sun_azimuth_deg"], celestial["sun_elevation_deg"], threshold_deg=1.2, solar=True)
    if spot["moon_crossing_alerts"] and celestial["moon_azimuth_deg"] is not None and celestial["moon_elevation_deg"] is not None and celestial["moon_elevation_deg"] > 0:
        moon_cross = detect_crossing(pred.path, lat, lon, celestial["moon_azimuth_deg"], celestial["moon_elevation_deg"], threshold_deg=1.0)
    return {
        "weather": weather,
        "sky_snapshot": sky_snap,
        "sky_advisory": sky_advisory,
        "low_horizon_note": low_horizon_note,
        "solar": solar,
        "atmosphere": atm,
        "contrail": contrail,
        "upper_error": upper_error,
        "sun_crossing": sun_cross,
        "moon_crossing": moon_cross,
    }


async def _camera(user_id: int, ac, pred, user: dict, spot: dict, env: dict | None):
    doc = enrichment.get(("camera", user_id), lambda: get_db()["camera_profiles"].find_one({"user_id": user_id}), ttl=15)
    if not doc or not doc.get("camera"):
        return None
    cam = SimpleNamespace(**doc["camera"])
    lens = SimpleNamespace(**doc["lens"]) if doc.get("lens") else None
    solar = env.get("solar") if env else None
    atmosphere = env.get("atmosphere") if env else None
    weather = env.get("weather") if env else None
    sky_snap = env.get("sky_snapshot") if env else None
    cloud_pct = getattr(sky_snap, "cloud_cover_total_pct", None) if sky_snap else None
    if cloud_pct is None and weather is not None:
        cloud_pct = getattr(weather, "cloud_cover_pct", None)
    precip_mm = getattr(sky_snap, "precipitation_mm", None) if sky_snap else None
    if precip_mm is None and weather is not None:
        precip_mm = getattr(weather, "precipitation_mm", None)
    vis_m = getattr(sky_snap, "visibility_m", None) if sky_snap else None
    if vis_m is None and weather is not None:
        vis_m = getattr(weather, "visibility_m", None)

    rec = recommend_camera(
        camera=cam,
        lens=lens,
        aircraft_type=ac.aircraft_type,
        prediction=pred,
        observer_lat=float(user["location"]["latitude"]),
        observer_lon=float(user["location"]["longitude"]),
        mode=spot["mode"],
        max_auto_iso=spot["max_auto_iso"],
        clean_iso_ceiling=spot.get("clean_iso_ceiling"),
        shutter_floor=spot.get("shutter_floor", 2000),
        ev_bias=spot.get("ev_bias", 0.0),
        cloud_cover_pct=cloud_pct,
        precipitation_mm=precip_mm,
        visibility_m=vis_m,
        light_relationship=getattr(solar, "lighting_relationship", "unknown") if solar else "unknown",
        sun_elevation_deg=getattr(solar, "elevation_deg", None) if solar else None,
        heat_haze_level=getattr(atmosphere, "heat_haze", "Low") if atmosphere else "Low",
    )
    if env is not None and rec.low_light_advisory:
        adv = env.get("sky_advisory")
        if adv is not None and rec.low_light_advisory not in adv.inline_notes:
            adv.inline_notes.append(rec.low_light_advisory)
    return rec


async def _monitor_cycle() -> None:
    global _last_cycle_time, _last_cycle_duration, _total_cycles
    start = time.time()
    users = await _get_active_users()
    if not users:
        _last_cycle_time = time.time()
        _last_cycle_duration = time.time() - start
        _total_cycles += 1
        await _record_worker_heartbeat(0, 0)
        return
    regions = defaultdict(list)
    for user in users:
        regions[user["location"]["geohash"]].append(user)
    notifications = 0
    for gh, group in regions.items():
        try:
            notifications += await _process_region(gh, group)
        except Exception:
            logger.exception("Error processing region %s", gh)
    _history.prune()
    _last_cycle_time = time.time()
    _last_cycle_duration = time.time() - start
    _total_cycles += 1
    await _record_worker_heartbeat(len(users), notifications)


def _accepted_latest(sample: HistorySample, history: list[HistorySample]) -> bool:
    if not history:
        return False
    latest = history[-1]
    return (
        abs(latest.timestamp - sample.timestamp) <= 0.25
        and haversine(latest.latitude, latest.longitude, sample.latitude, sample.longitude) <= 0.25
    )


async def _process_region(geohash_key: str, region_users: list[dict]) -> int:
    boxes = []
    for user in region_users:
        radius = float(user["location"].get("radius_km", settings.default_radius_km)) + 120.0
        boxes.append(bounding_box(user["location"]["latitude"], user["location"]["longitude"], radius))
    merged = merge_bounding_boxes(boxes)
    clat = (merged[0] + merged[1]) / 2
    clon = (merged[2] + merged[3]) / 2
    prefetch_upper_air_cell(clat, clon)
    if enrichment is _DEFAULT_ENRICHMENT:
        for u_item in region_users[:12]:
            schedule_horizon_mask_warmup(float(u_item["location"]["latitude"]), float(u_item["location"]["longitude"]))
    diag = haversine(merged[0], merged[2], merged[1], merged[3])
    radius_nm = min(250, max(70, int(km_to_nautical_miles(diag / 2) + 15)))
    aircraft, by_provider = await _provider_manager.query_providers(latitude=clat, longitude=clon, radius_nm=radius_nm, provider_names=None)
    if not aircraft:
        return 0

    now = time.time()
    accepted_aircraft = []
    for ac in aircraft:
        if not ac.has_position:
            continue
        sample = _sample(ac, now)
        before = _history.get(ac.icao24)
        history = _history.add(ac.icao24, sample)
        if _accepted_latest(sample, history):
            accepted_aircraft.append(ac)
        else:
            previous = before[-1] if before else None
            jump = haversine(previous.latitude, previous.longitude, sample.latitude, sample.longitude) if previous else -1.0
            logger.warning(
                "adsb_outlier_rejected icao=%s jump_km=%.2f sample_age=%.1f",
                ac.icao24,
                jump,
                sample.position_age_s,
            )

    if accepted_aircraft:
        observations = await asyncio.gather(
            *(route_history_service.observe(ac, now=now) for ac in accepted_aircraft),
            return_exceptions=True,
        )
        failures = sum(isinstance(item, Exception) for item in observations)
        if failures:
            logger.warning("flight_route_observation_failures count=%d", failures)
        if enrichment is _DEFAULT_ENRICHMENT:
            from app.intelligence.next60_engine_v61 import record_observed_pass_sync, wind_runway_regime
            from app.intelligence.weather_visibility_v61 import _CELL_CACHE as _SKY_CELL_CACHE

            cell_snap = _SKY_CELL_CACHE.get((round(clat, 1), round(clon, 1)))
            reg_wind = (
                wind_runway_regime(cell_snap[1].wind_direction_deg, cell_snap[1].wind_speed_kmh)
                if cell_snap and cell_snap[1]
                else "CALM"
            )
            near_passes = [
                (ac, d_km)
                for ac in accepted_aircraft
                if getattr(ac, "callsign", None)
                and (d_km := haversine(clat, clon, float(ac.latitude), float(ac.longitude))) <= 35.0
            ]
            if near_passes:
                def _persist_passes() -> None:
                    for p_ac, p_km in near_passes[:40]:
                        record_observed_pass_sync(
                            callsign=str(p_ac.callsign),
                            observer_lat=clat,
                            observer_lon=clon,
                            pass_lat=float(p_ac.latitude),
                            pass_lon=float(p_ac.longitude),
                            closest_km=p_km,
                            observed_at=now,
                            track_deg=getattr(p_ac, "heading", None),
                            altitude_m=getattr(p_ac, "altitude", None),
                            aircraft_type=str(getattr(p_ac, "aircraft_type", "") or ""),
                            wind_regime=reg_wind,
                        )

                asyncio.create_task(asyncio.to_thread(_persist_passes))

    for user in region_users:
        await provider_learner.record_cycle_observation(
            user_id=user["user_id"],
            geohash=geohash_key,
            results_by_provider=by_provider,
            user_lat=user["location"]["latitude"],
            user_lon=user["location"]["longitude"],
            radius_km=user["location"].get("radius_km", settings.default_radius_km),
        )
    count = 0
    from app.intelligence.next60_engine_v61 import route_db_path

    live_flow.keep_fresh(route_db_path())
    for user in region_users:
        count += await _match_user_aircraft(user, accepted_aircraft, by_provider)
    return count


async def _match_user_aircraft(user: dict, aircraft_list: list, results_by_provider: dict[str, list]) -> int:
    uid = user["user_id"]
    prefs = user["preferences"]
    loc = user["location"]
    spot = _spotting_settings(prefs)
    prefixes = _watched(prefs)
    if not prefixes:
        return 0
    radius = float(loc.get("radius_km", settings.default_radius_km))
    lat = float(loc["latitude"])
    lon = float(loc["longitude"])
    try:
        observer_altitude_m = float(loc["elevation_m"]) if loc.get("elevation_m") is not None else None
    except (TypeError, ValueError):
        observer_altitude_m = None
    altitude_relevance = _altitude_relevance_enabled(prefs)
    states = get_db()["approach_states"]
    count = 0
    config_key = hashlib.sha256(json.dumps({"location": {k: loc.get(k) for k in ("latitude", "longitude", "radius_km")},
        "profile": prefs.get("active_profile_id"), "filter": {k: v for k, v in prefs.items() if k not in {"_id", "updated_at", "created_at"}}}, sort_keys=True, default=str).encode()).hexdigest()[:16]

    disabled_upper = {str(t).upper().strip() for t in (prefs.get("disabled_types") or []) if str(t).strip()}
    min_alt_ft = prefs.get("min_alt_ft")
    max_alt_ft = prefs.get("max_alt_ft")
    min_elev_deg = prefs.get("min_elevation_deg")

    for ac in aircraft_list:
        typ = (ac.aircraft_type or "").upper().strip()
        if typ and typ in disabled_upper:
            continue
        if not ac.has_position:
            if typ and any(typ.startswith(p) for p in prefixes):
                record_missing_coverage_diagnostic(
                    user_id=uid,
                    user_lat=lat,
                    user_lon=lon,
                    aircraft=ac,
                    results_by_provider=results_by_provider,
                )
            continue
        if not typ or not any(typ.startswith(p) for p in prefixes):
            continue
        ac_alt = getattr(ac, "altitude", None)
        if ac_alt is not None and (min_alt_ft is not None or max_alt_ft is not None):
            alt_ft = float(ac_alt) * 3.28084
            if min_alt_ft is not None and alt_ft < float(min_alt_ft):
                continue
            if max_alt_ft is not None and alt_ft > float(max_alt_ft):
                continue
        current = haversine(lat, lon, ac.latitude, ac.longitude)
        if current > radius + 120:
            continue
        if min_elev_deg is not None and ac_alt is not None and current > 0:
            import math as _math
            est_elev = _math.degrees(_math.atan2(max(0.0, float(ac_alt)), max(0.05, min(current, radius)) * 1000.0))
            if est_elev < float(min_elev_deg):
                continue
        hist = _history.get(ac.icao24)
        try:
            with phase("prediction"):
                pred = predict_trajectory(
                    hist,
                    lat,
                    lon,
                    radius,
                    now=time.time(),
                    user_altitude_m=observer_altitude_m,
                    altitude_relevance=altitude_relevance,
                )
                pred = live_flow.refine(
                    pred,
                    hist,
                    aircraft_id=ac.icao24,
                    callsign=str(ac.callsign or "").strip().upper(),
                    observer=(uid, config_key),
                    observer_lat=lat,
                    observer_lon=lon,
                    radius_km=radius,
                    observer_altitude_m=observer_altitude_m,
                    altitude_relevance=altitude_relevance,
                )
        except Exception:
            logger.exception("cpa_calculation_failed icao=%s user=%s", ac.icao24, uid)
            continue

        cpa3d = getattr(pred, "projected_closest_3d_km", None)
        cpa3d_lower = getattr(pred, "projected_closest_3d_lower_bound_km", None)
        time_to_3d_cpa = getattr(pred, "time_to_3d_cpa_s", None)
        altitude_confidence = str(getattr(pred, "altitude_confidence", "Unavailable") or "Unavailable")
        altitude_relevance_applied = bool(getattr(pred, "altitude_relevance_applied", False))
        observer_altitude_known = bool(getattr(pred, "observer_altitude_known", False))

        logger.debug(
            "cpa icao=%s user=%s state=%s current=%.2f cpa=%.2f cpa3d=%s t=%.1f confidence=%s altitude_confidence=%s",
            ac.icao24,
            uid,
            pred.state,
            pred.current_distance_km,
            pred.projected_closest_km,
            f"{cpa3d:.2f}" if cpa3d is not None else "na",
            pred.time_to_cpa_s or -1,
            pred.confidence,
            altitude_confidence,
        )
        old = await states.find_one({"user_id": uid, "aircraft_icao24": ac.icao24})
        old_time = (old or {}).get("updated_at")
        if old_time and old_time.tzinfo is None:
            old_time = old_time.replace(tzinfo=timezone.utc)
        if old and ((old.get("config_key") and old["config_key"] != config_key)
                    or (old.get("route_callsign") and ac.callsign and old["route_callsign"] != ac.callsign)
                    or (old_time and (datetime.now(timezone.utc) - old_time).total_seconds() > 1800)):
            old = None
        observed_at = max((sample.timestamp for sample in hist), default=0.0)
        previous_observed_at = float((old or {}).get("last_observation_at") or 0.0)
        fresh_observation = observed_at > previous_observed_at + 0.001
        observation_gap_s = observed_at - previous_observed_at if previous_observed_at > 0 and fresh_observation else None

        if old and not old.get("active") and old.get("stage") == "passed":
            passed_at = old.get("updated_at")
            if isinstance(passed_at, datetime):
                if passed_at.tzinfo is None:
                    passed_at = passed_at.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - passed_at < timedelta(minutes=3):
                    cooldown_ctx = prepare_phase1_evaluation_context(
                        user_id=uid,
                        user_lat=lat,
                        user_lon=lon,
                        observer_elevation_m=observer_altitude_m,
                        alert_radius_km=radius,
                        aircraft=ac,
                        prediction=pred,
                        samples=hist,
                        results_by_provider=results_by_provider,
                        live_qualifies=False,
                        active=False,
                        live_route_suppressed=False,
                        live_route_reason="",
                        terrain_cache=_resolve_terrain_cache(),
                    )
                    finalize_phase1_decision(
                        cooldown_ctx,
                        final_decision="suppress",
                        stable_reason_code="POST_PASS_COOLDOWN_ACTIVE",
                        notification_id=old.get("notification_id"),
                    )
                    continue

        prior_terminal = bool(old and not old.get("active") and old.get("stage") in {"passed", "cancelled"})
        # Preserve the initially/last-notified CPA separately from latest projected CPA
        # so gradual turns do not silently ratchet the baseline upward and defeat
        # prediction_changed / should_cancel_active_alert!
        # Never carry observed_closest_km or notified CPA across a prior terminal
        # ("passed" / "cancelled") encounter into a new pass of the same aircraft.
        if prior_terminal:
            stable_previous_cpa = None
            prev_obs_closest = None
        else:
            stable_previous_cpa = (
                (old or {}).get("notified_projected_closest_km")
                if (old or {}).get("notified_projected_closest_km") is not None
                else (old or {}).get("projected_closest_km")
            )
            prev_obs_closest = (old or {}).get("observed_closest_km")
        observed_closest = min(float(prev_obs_closest), float(current)) if prev_obs_closest is not None else float(current)
        changed = prediction_changed(stable_previous_cpa, pred.projected_closest_km, radius)
        active = bool(old and old.get("message_id") and old.get("active"))
        live_qualifies = pred.enters_alert_radius and pred.confidence_score >= _threshold(spot["min_confidence"])

        route_gate = None
        route_suppressed = False
        if live_qualifies or active:
            try:
                route_gate = await route_history_service.evaluate(
                    ac,
                    pred,
                    user_lat=lat,
                    user_lon=lon,
                    alert_radius_km=radius,
                    current_samples=hist,
                    notification_sent=bool((old or {}).get("message_id")),
                )
                route_suppressed = route_gate.suppress_alert
            except Exception:
                route_suppressed = not active and pred.current_distance_km > radius
                logger.exception("route_gate_failed callsign=%s icao=%s user=%s", ac.callsign, ac.icao24, uid)

        # v6.8 ADSB.lol Cloud-Streamed Route History & Branching Oracle
        # - Cancels any in-flight search immediately when live trajectory turns away
        # - Immediately overrides & notifies when aircraft enters user's alert radius
        # - Holds until Last Turn Point (T_last) when historical branches diverge
        oracle_poll = None
        oracle_decision = None
        oracle_suppressed = False
        oracle_pending_hold = False
        if not live_qualifies and not active:
            route_oracle_client.cancel_search(uid, ac.icao24)
        elif live_qualifies and not active and not route_suppressed:
            try:
                live_eta_radius_s = None
                if pred.current_distance_km > radius and getattr(ac, "ground_speed", None):
                    gs_kms = max(0.05, float(ac.ground_speed) * 0.0005144444444444444)
                    live_eta_radius_s = max(0.0, (pred.current_distance_km - radius) / gs_kms)
                elif pred.time_to_cpa_s is not None:
                    live_eta_radius_s = float(pred.time_to_cpa_s)

                alt_ft = (float(ac.altitude) * 3.28084) if getattr(ac, "altitude", None) is not None else None
                vr_fpm = (
                    (float(ac.vertical_rate_mps) * 196.850394)
                    if getattr(ac, "vertical_rate_mps", None) is not None
                    else None
                )
                o_dest = str(getattr(route_gate, "destination_code", "") or "") if route_gate is not None else ""
                o_samples = [
                    LiveSampleInput(
                        timestamp=float(s.timestamp),
                        latitude=float(s.latitude),
                        longitude=float(s.longitude),
                        altitude_ft=(float(s.altitude_m) * 3.28084) if getattr(s, "altitude_m", None) is not None else None,
                        ground_speed_kt=getattr(s, "ground_speed_kts", None),
                        track_deg=getattr(s, "heading_deg", None),
                    )
                    for s in (hist[-12:] if hist else [])
                ]
                o_query = RouteOracleQuery(
                    callsign=str(ac.callsign or ""),
                    icao24=str(ac.icao24 or ""),
                    now_utc=float(observed_at),
                    latitude=float(ac.latitude),
                    longitude=float(ac.longitude),
                    altitude_ft=alt_ft,
                    ground_speed_kt=getattr(ac, "ground_speed", None),
                    track_deg=getattr(ac, "heading", None),
                    vertical_rate_fpm=vr_fpm,
                    user_lat=float(lat),
                    user_lon=float(lon),
                    alert_radius_km=float(radius),
                    live_eta_to_cpa_s=pred.time_to_cpa_s,
                    live_eta_to_radius_s=live_eta_radius_s,
                    live_projected_cpa_km=pred.projected_closest_km,
                    live_current_distance_km=pred.current_distance_km,
                    dest_icao=o_dest,
                    recent_samples=o_samples,
                )
                oracle_poll = await route_oracle_client.poll_or_start_evaluation(
                    user_id=uid,
                    query=o_query,
                )
                if oracle_poll.status == "PENDING":
                    oracle_pending_hold = True
                    oracle_suppressed = True
                elif oracle_poll.status == "READY" and oracle_poll.decision is not None:
                    oracle_decision = oracle_poll.decision
                    if oracle_decision.action in {"HOLD_UNTIL_LAST_TURN", "SUPPRESS_TURN_EXPECTED"}:
                        oracle_suppressed = True
                        if oracle_decision.action == "HOLD_UNTIL_LAST_TURN":
                            oracle_pending_hold = True
            except Exception:
                logger.debug("route_oracle_eval_failed user=%s icao=%s", uid, ac.icao24, exc_info=True)

        reactivation_allowed = cancelled_latch_allows_reactivation(
            (old or {}).get("stage"),
            bool((old or {}).get("active")),
            pred,
            fresh_observation,
            radius,
        )
        eff_terrain_cache = _resolve_terrain_cache()
        terrain_eval = None
        if live_qualifies or active or is_diagnostics_v6_enabled():
            should_fetch_terrain = bool(
                live_qualifies
                or active
                or (pred.current_distance_km <= radius)
            )
            terrain_eval = evaluate_pass_terrain_visibility(
                observer_lat=lat,
                observer_lon=lon,
                observer_elevation_m=observer_altitude_m,
                aircraft_lat=getattr(ac, "latitude", None),
                aircraft_lon=getattr(ac, "longitude", None),
                aircraft_altitude_m=getattr(ac, "altitude", None),
                prediction=pred,
                alert_radius_km=radius,
                cache=eff_terrain_cache,
                trigger_fetch=should_fetch_terrain,
            )
        terrain_suppressed = bool(
            live_qualifies
            and not active
            and not route_suppressed
            and terrain_eval is not None
            and terrain_eval.status == "blocked"
        )
        route_lookup_pending_hold = bool(
            live_qualifies
            and not active
            and (route_suppressed or oracle_pending_hold)
            and not terrain_suppressed
            and reactivation_allowed
            and (
                oracle_pending_hold
                or (
                    route_gate is not None
                    and "lookup pending" in str(getattr(route_gate, "reason", "") or "").lower()
                )
            )
        )
        qualifies = (
            live_qualifies
            and not route_suppressed
            and not oracle_suppressed
            and not terrain_suppressed
            and reactivation_allowed
        )
        route_state = {
            "config_key": config_key,
            "last_observation_at": observed_at,
            "prediction_version": PREDICTION_VERSION,
            "route_callsign": ac.callsign,
            "horizontal_cpa_km": pred.projected_closest_km,
            "three_d_cpa_km": cpa3d,
            "three_d_cpa_lower_bound_km": cpa3d_lower,
            "time_to_3d_cpa_s": time_to_3d_cpa,
            "altitude_confidence": altitude_confidence,
            "altitude_relevance_applied": altitude_relevance_applied,
            "observer_altitude_known": observer_altitude_known,
        }
        if terrain_eval is not None:
            route_state["terrain_los_status"] = terrain_eval.status
            route_state["terrain_reason_code"] = terrain_eval.reason_code
        if route_gate is not None:
            route_state.update({
                "route_callsign": route_gate.callsign,
                "route_destination": route_gate.destination_code,
                "route_history_days": route_gate.history_days,
                "route_similar_days": route_gate.similar_days,
                "route_similarity_km": route_gate.similarity_km,
                "route_gate_reason": route_gate.reason,
                "route_expected_turn_pending": route_gate.expected_turn_pending,
                **{key: getattr(route_gate, key, None) for key in ("qualification_state", "terminal_arrival_state", "ensemble_pass_score", "live_pass_score", "expected_turn_state", "airport_path_cpa_km")},
            })
        if oracle_decision is not None:
            route_state.update({
                "route_oracle_action": oracle_decision.action,
                "route_oracle_tier": oracle_decision.tier_used,
                "route_oracle_match_mode": oracle_decision.match_mode,
                "route_oracle_matched_legs": oracle_decision.matched_leg_count,
                "route_oracle_hit_prob": oracle_decision.weighted_hit_probability,
                "route_oracle_isolated_go_arounds": oracle_decision.isolated_go_around_count,
                "route_oracle_live_go_around": oracle_decision.live_go_around_detected,
                "route_oracle_reason_code": oracle_decision.reason_code,
                "route_oracle_source": oracle_decision.oracle_source,
                "route_oracle_fused_eta_s": oracle_decision.fused_eta_to_cpa_s,
                "route_oracle_last_turn_km": (
                    oracle_decision.last_turn_point.distance_from_aircraft_km
                    if oracle_decision.last_turn_point is not None
                    else None
                ),
            })
        elif oracle_poll is not None and oracle_poll.status in {"PENDING", "OVERRIDE_RADIUS_ENTRY", "TIMEOUT_FAIL_OPEN"}:
            route_state["route_oracle_poll_status"] = oracle_poll.status

        diag_ctx = prepare_phase1_evaluation_context(
            user_id=uid,
            user_lat=lat,
            user_lon=lon,
            observer_elevation_m=observer_altitude_m,
            alert_radius_km=radius,
            aircraft=ac,
            prediction=pred,
            samples=hist,
            results_by_provider=results_by_provider,
            live_qualifies=live_qualifies,
            active=active,
            live_route_suppressed=route_suppressed,
            live_route_reason=route_gate.reason if route_gate else "",
            initial_confirmations_pending=(
                max(0, INITIAL_ALERT_CONFIRMATIONS_REQUIRED - int((old or {}).get("initial_confirmation_count") or 0))
                if (qualifies or route_lookup_pending_hold) and not active
                else 0
            ),
            terrain_cache=eff_terrain_cache,
            precomputed_terrain_eval=terrain_eval,
        )

        enqueue_snapshot(user_id=uid, aircraft=ac, prediction=pred, alert_radius_km=radius,
            qualifies=qualifies, route_suppressed=route_suppressed,
            route_reason=route_gate.reason if route_gate else "",
            diagnostics={**route_state, "heading": ac.heading, "speed_mps": ac.velocity,
                "turn_rate_deg_s": pred.turn_rate_deg_s, "sample_count": len(hist),
                "sample_age_s": max(0.0, time.time() - observed_at), "fresh_observation": fresh_observation,
                **(diag_ctx.snapshot_fields() if diag_ctx is not None else {})})

        if route_suppressed:
            logger.info(
                "approach_route_veto user=%s callsign=%s icao=%s destination=%s history_days=%d reason=%s",
                uid,
                route_gate.callsign if route_gate else ac.callsign,
                ac.icao24,
                route_gate.destination_code if route_gate else "",
                route_gate.history_days if route_gate else 0,
                route_gate.reason if route_gate else "route gate",
            )
        if terrain_suppressed and terrain_eval is not None:
            logger.info(
                "approach_terrain_veto user=%s icao=%s status=%s reason=%s",
                uid,
                ac.icao24,
                terrain_eval.status,
                terrain_eval.reason_code,
            )
        if live_qualifies and not reactivation_allowed:
            logger.info(
                "approach_cancelled_latch user=%s icao=%s stage=%s current=%.2f radius=%.2f",
                uid,
                ac.icao24,
                (old or {}).get("stage"),
                pred.current_distance_km,
                radius,
            )

        observed_pass = bool(
            old
            and old.get("message_id")
            and old.get("active")
            and fresh_observation
            and should_finalize_observed_pass(pred, observed_closest, radius)
        )
        if observed_pass:
            delivered = await send_or_update_approach(
                uid, ac, pred, "passed", old.get("notification_id", "") or "", old.get("message_id"),
                previous_cpa_km=stable_previous_cpa,
                observed_closest_km=observed_closest,
                prediction_changed=changed,
            )
            if not delivered:
                dec, rc = _classify_missing_delivery("PASS_FINALIZATION_DELIVERY_FAILED")
                finalize_phase1_decision(
                    diag_ctx,
                    final_decision=dec,
                    stable_reason_code=rc,
                    notification_id=old.get("notification_id"),
                )
                continue
            await states.update_one(
                {"_id": old["_id"]},
                {"$set": {
                    "active": False,
                    "stage": "passed",
                    "message_id": delivered,
                    "updated_at": datetime.now(timezone.utc),
                    "projected_closest_km": pred.projected_closest_km,
                    "observed_closest_km": observed_closest,
                    "cancel_confirmation_count": 0,
                    "initial_confirmation_count": 0,
                    **route_state,
                }, "$unset": {
                    "candidate_projected_closest_km": "",
                    "candidate_state": "",
                    "initial_candidate_projected_closest_km": "",
                    "initial_candidate_time_to_cpa_s": "",
                }},
            )
            enqueue_outcome(user_id=uid, aircraft=ac, outcome="passed", observed_closest_km=observed_closest, final_prediction=pred)
            logger.info("approach_passed user=%s icao=%s observed_distance=%.2f", uid, ac.icao24, observed_closest)
            finalize_phase1_decision(
                diag_ctx,
                final_decision="alert",
                stable_reason_code="OBSERVED_IN_RADIUS_PASS_FINALIZED",
                notification_id=old.get("notification_id"),
            )
            continue

        if not qualifies:
            traj_cancel_cand = bool(active and not pred.stale and should_cancel_active_alert(pred, stable_previous_cpa, radius))
            route_cancel_cand = bool(active and not pred.stale and route_suppressed)
            candidate = bool(traj_cancel_cand or route_cancel_cand)
            # Track route-veto and trajectory-miss confirmations separately so 2
            # transient route-veto cycles + 1 later trajectory-miss cannot combine.
            prior_route_cnt = int((old or {}).get("route_cancel_confirmation_count") or 0)
            prior_traj_cnt = int((old or {}).get("traj_cancel_confirmation_count") or 0)
            legacy_cnt = int((old or {}).get("cancel_confirmation_count") or 0)
            if prior_route_cnt == 0 and prior_traj_cnt == 0 and legacy_cnt > 0:
                if route_cancel_cand:
                    prior_route_cnt = legacy_cnt
                else:
                    prior_traj_cnt = legacy_cnt
            route_conf, route_cnt = resolve_cancellation_confirmation(
                prior_route_cnt,
                route_cancel_cand,
                fresh_observation=fresh_observation,
                prediction=pred,
                route_suppressed=True,
            )
            traj_conf, traj_cnt = resolve_cancellation_confirmation(
                prior_traj_cnt,
                traj_cancel_cand,
                fresh_observation=fresh_observation,
                prediction=pred,
                route_suppressed=False,
            )
            confirmed = bool(route_conf or traj_conf)
            confirmation_count = max(route_cnt, traj_cnt)
            if active and confirmed:
                delivered = await send_or_update_approach(
                    uid, ac, pred, "cancelled", old.get("notification_id", "") or "", old.get("message_id"),
                    previous_cpa_km=stable_previous_cpa,
                    observed_closest_km=observed_closest,
                    prediction_changed=True,
                )
                if not delivered:
                    dec, rc = _classify_missing_delivery("CANCELLATION_DELIVERY_FAILED")
                    finalize_phase1_decision(
                        diag_ctx,
                        final_decision=dec,
                        stable_reason_code=rc,
                        notification_id=old.get("notification_id"),
                    )
                    continue
                await states.update_one(
                    {"_id": old["_id"]},
                    {"$set": {
                        "active": False,
                        "stage": "cancelled",
                        "message_id": delivered,
                        "updated_at": datetime.now(timezone.utc),
                        "projected_closest_km": pred.projected_closest_km,
                        "observed_closest_km": observed_closest,
                        "cancel_confirmation_count": 0,
                        "route_cancel_confirmation_count": 0,
                        "traj_cancel_confirmation_count": 0,
                        "initial_confirmation_count": 0,
                        **route_state,
                    }, "$unset": {
                        "candidate_projected_closest_km": "",
                        "candidate_state": "",
                        "initial_candidate_projected_closest_km": "",
                        "initial_candidate_time_to_cpa_s": "",
                    }},
                )
                from app.prediction_lab_audit import enqueue_trajectory_change
                from app.prediction_lab_v66 import attribute_pre_change_mistake

                mistake_attr = attribute_pre_change_mistake(
                    change_kind="trajectory_cancelled",
                    previous_cpa_km=stable_previous_cpa,
                    previous_eta_s=(old or {}).get("notified_time_to_cpa_s") or (old or {}).get("time_to_cpa_s"),
                    previous_heading_deg=(old or {}).get("notified_heading_deg"),
                    previous_source=(old or {}).get("notified_source"),
                    new_prediction=pred,
                    aircraft=ac,
                    samples=hist,
                    route_suppressed=route_suppressed,
                    route_reason=route_gate.reason if route_gate else "",
                ).as_dict()
                enqueue_outcome(
                    user_id=uid,
                    aircraft=ac,
                    outcome="cancelled",
                    observed_closest_km=observed_closest,
                    final_prediction=pred,
                    previous_projected_closest_km=stable_previous_cpa,
                    route_suppressed=route_suppressed,
                    route_reason=route_gate.reason if route_gate else "",
                    notification_id=old.get("notification_id"),
                    pre_change_mistake=mistake_attr,
                )
                enqueue_trajectory_change(
                    user_id=uid,
                    aircraft=ac,
                    prediction=pred,
                    change_kind="trajectory_changed",
                    notification_id=old.get("notification_id"),
                    stage="cancelled",
                    pre_change_mistake=mistake_attr,
                    alert_radius_km=radius,
                )
                try:
                    from app.telemetry_v67 import community_telemetry

                    community_telemetry.bump_counter("trajectory_changes")
                    community_telemetry.emit_background(
                        kind="trajectory_cancelled",
                        stable_reason_code="TRAJECTORY_CANCELLED",
                        pre_change_mistake=mistake_attr,
                        extra={
                            "route_suppressed": bool(route_suppressed),
                            "route_reason": str(route_gate.reason if route_gate else ""),
                            "alert_radius_km": round(float(radius), 2),
                        },
                    )
                except Exception:
                    pass
                logger.info(
                    "approach_alert_cancelled user=%s icao=%s old_cpa=%s new_cpa=%.2f confirmations=%d route_veto=%s",
                    uid,
                    ac.icao24,
                    stable_previous_cpa,
                    pred.projected_closest_km,
                    confirmation_count,
                    route_suppressed,
                )
                finalize_phase1_decision(
                    diag_ctx,
                    final_decision="cancel",
                    stable_reason_code=(
                        "CANCELLED_ROUTE_SUPPRESSED" if route_suppressed else "CANCELLED_TRAJECTORY_LEFT_RADIUS"
                    ),
                    notification_id=old.get("notification_id"),
                )
            elif active:
                await states.update_one(
                    {"_id": old["_id"]},
                    {"$set": {
                        "updated_at": datetime.now(timezone.utc),
                        "observed_closest_km": observed_closest,
                        "cancel_confirmation_count": confirmation_count,
                        "route_cancel_confirmation_count": route_cnt,
                        "traj_cancel_confirmation_count": traj_cnt,
                        "candidate_projected_closest_km": pred.projected_closest_km,
                        "candidate_state": pred.state,
                        "candidate_confidence": pred.confidence,
                        "candidate_time_to_cpa_s": pred.time_to_cpa_s,
                        **route_state,
                    }},
                )
                logger.info(
                    "approach_alert_held user=%s icao=%s stable_cpa=%s candidate_cpa=%.2f state=%s confirmation=%d/3 route_veto=%s",
                    uid,
                    ac.icao24,
                    stable_previous_cpa,
                    pred.projected_closest_km,
                    pred.state,
                    confirmation_count,
                    route_suppressed,
                )
                finalize_phase1_decision(
                    diag_ctx,
                    final_decision="hold",
                    stable_reason_code=(
                        "ACTIVE_ALERT_HELD_STALE_OBSERVATION" if pred.stale else "ACTIVE_ALERT_CANCELLATION_PENDING"
                    ),
                    notification_id=old.get("notification_id"),
                )
            else:
                if old and not old.get("message_id"):
                    if route_lookup_pending_hold:
                        await states.update_one(
                            {"_id": old["_id"]},
                            {"$set": {
                                "active": bool(old.get("active")),
                                "stage": old.get("stage") or "candidate",
                                "aircraft_type": typ,
                                "projected_closest_km": pred.projected_closest_km,
                                "time_to_cpa_s": pred.time_to_cpa_s,
                                "prediction_at": datetime.now(timezone.utc),
                                "confidence": pred.confidence,
                                "updated_at": datetime.now(timezone.utc),
                                "initial_confirmation_count": int(old.get("initial_confirmation_count") or 0),
                                "terrain_cpa_pending_held": int(old.get("terrain_cpa_pending_held") or 0),
                                **route_state,
                            }},
                        )
                    else:
                        await states.update_one(
                            {"_id": old["_id"]},
                            {"$set": {
                                "active": False,
                                "stage": "candidate",
                                "aircraft_type": typ,
                                "projected_closest_km": pred.projected_closest_km,
                                "time_to_cpa_s": pred.time_to_cpa_s,
                                "prediction_at": datetime.now(timezone.utc),
                                "confidence": pred.confidence,
                                "updated_at": datetime.now(timezone.utc),
                                "initial_confirmation_count": 0,
                                "terrain_cpa_pending_held": 0,
                                **route_state,
                            }, "$unset": {
                                "initial_candidate_projected_closest_km": "",
                                "initial_candidate_time_to_cpa_s": "",
                            }},
                        )
                supp_decision, supp_reason = classify_suppression_reason_code(
                    prediction=pred,
                    live_qualifies=live_qualifies,
                    route_suppressed=route_suppressed,
                    route_reason=route_gate.reason if route_gate else "",
                    reactivation_allowed=reactivation_allowed,
                    min_confidence_threshold=_threshold(spot["min_confidence"]),
                    terrain_suppressed=terrain_suppressed,
                )
                finalize_phase1_decision(
                    diag_ctx,
                    final_decision=supp_decision,
                    stable_reason_code=supp_reason,
                    notification_id=(old or {}).get("notification_id"),
                )
            continue

        initial_ready = True
        initial_count = 0
        initial_cpa = None
        initial_eta = None
        if not active:
            prev_init_count = int((old or {}).get("initial_confirmation_count") or 0)
            prev_cpa_pending_held = int((old or {}).get("terrain_cpa_pending_held") or 0)
            initial_ready, initial_count, initial_cpa, initial_eta = resolve_initial_alert_confirmation(
                prev_init_count,
                (old or {}).get("initial_candidate_projected_closest_km"),
                (old or {}).get("initial_candidate_time_to_cpa_s"),
                qualifies=qualifies,
                fresh_observation=fresh_observation,
                prediction=pred,
                alert_radius_km=radius,
                observation_gap_s=observation_gap_s,
                vertical_rate_mps=getattr(ac, "vertical_rate_mps", None),
            )
            if initial_ready and terrain_eval is not None:
                if prev_init_count == 0 and terrain_eval.reason_code in {
                    "TERRAIN_UNKNOWN_PROFILE_PENDING",
                    "TERRAIN_UNKNOWN_CPA_PROFILE_PENDING_AFTER_BLOCKED",
                }:
                    initial_ready = False
                    initial_count = 1
                elif (
                    prev_cpa_pending_held == 0
                    and terrain_eval.reason_code
                    in {
                        "TERRAIN_UNKNOWN_PROFILE_PENDING",
                        "TERRAIN_UNKNOWN_CPA_PROFILE_PENDING_AFTER_BLOCKED",
                    }
                ):
                    prior_blocked = (
                        terrain_eval.reason_code == "TERRAIN_UNKNOWN_CPA_PROFILE_PENDING_AFTER_BLOCKED"
                    )
                    prior_clear = False
                    if not prior_blocked and observer_altitude_m is not None and len(hist) >= 2:
                        for prev_sample in hist[:-1]:
                            cached_prev = evaluate_cached_terrain_los(
                                observer_lat=lat,
                                observer_lon=lon,
                                observer_elevation_m=observer_altitude_m,
                                aircraft_lat=prev_sample.latitude,
                                aircraft_lon=prev_sample.longitude,
                                aircraft_altitude_m=prev_sample.altitude_m,
                                cache=eff_terrain_cache,
                                trigger_fetch=False,
                            )
                            if cached_prev.status == "clear":
                                prior_clear = True
                                break
                            if cached_prev.status == "blocked":
                                prior_blocked = True
                    if prior_blocked and not prior_clear:
                        initial_ready = False
                        initial_count = max(1, initial_count)
                        route_state["terrain_cpa_pending_held"] = 1

        env = None
        cam = None
        try:
            cam = await _camera(uid, ac, pred, user, spot, None)
        except Exception:
            logger.exception("camera_recommendation_failed user=%s icao=%s", uid, ac.icao24)
        decision = decide_lifecycle(pred, cam.best_window_start_s if cam else None, cam.best_window_end_s if cam else None)
        stage = decision.stage
        if stage in {"prepare", "camera_ready", "photo_now"}:
            try:
                env = await _environment(user, ac, pred, spot)
                cam = await _camera(uid, ac, pred, user, spot, env)
                stage = decide_lifecycle(pred, cam.best_window_start_s if cam else None, cam.best_window_end_s if cam else None).stage
            except Exception:
                logger.exception("spotting_environment_failed user=%s icao=%s", uid, ac.icao24)
            if oracle_decision is not None and oracle_decision.telegram_hint:
                if env is None:
                    env = {}
                else:
                    env = dict(env)
                env["route_oracle_hint"] = oracle_decision.telegram_hint
        if active:
            from app.intelligence.lifecycle import stabilize_lifecycle_stage
            stage = stabilize_lifecycle_stage(
                (old or {}).get("stage"),
                stage,
                cam.best_window_start_s if cam else None,
            )

        # If reactivating after a terminal "passed" state (post-cooldown), start a fresh
        # notification_id / message_id instead of reusing the old terminal message!
        prior_stage = str((old or {}).get("stage") or "")
        is_post_pass_reentry = bool(not active and prior_stage == "passed")
        nid = str(uuid.uuid4())[:12] if is_post_pass_reentry else ((old or {}).get("notification_id") or str(uuid.uuid4())[:12])
        msgid = None if is_post_pass_reentry else (old or {}).get("message_id")
        prior_msgid = msgid
        new_msgid = None
        initial_allowed = (
            stage == "prepare"
            or (stage == "camera_ready" and spot["camera_ready_alerts"])
            or (stage == "photo_now" and spot["photo_now_alerts"])
        )
        # Gate updates on `active` (not merely `bool(msgid)`) so cancelled/inactive rows
        # still respect initial_allowed & initial_ready on re-entry!
        should_send = spot["approach_alerts"] and (active or (initial_allowed and initial_ready))
        if not msgid and initial_allowed and not initial_ready:
            logger.info(
                "approach_alert_candidate user=%s icao=%s cpa=%.2f t=%s confirmation=%d/%d",
                uid,
                ac.icao24,
                pred.projected_closest_km,
                f"{pred.time_to_cpa_s:.1f}" if pred.time_to_cpa_s is not None else "na",
                initial_count,
                INITIAL_ALERT_CONFIRMATIONS_REQUIRED,
            )
        if should_send:
            new_msgid = await send_or_update_approach(
                uid, ac, pred, stage, nid, msgid,
                camera=cam,
                environment=env,
                previous_cpa_km=stable_previous_cpa,
                observed_closest_km=observed_closest,
                prediction_changed=changed,
            )
            if new_msgid and not msgid:
                count += 1
            msgid = new_msgid or msgid

        is_now_active = bool(msgid and (active or new_msgid))
        next_notified_cpa = (
            pred.projected_closest_km
            if (new_msgid and (not active or changed))
            else stable_previous_cpa
        )
        if active and changed and new_msgid:
            try:
                from app.prediction_lab_audit import enqueue_trajectory_change
                from app.prediction_lab_v66 import attribute_pre_change_mistake

                mistake_attr = attribute_pre_change_mistake(
                    change_kind="trajectory_updated",
                    previous_cpa_km=stable_previous_cpa,
                    previous_eta_s=(old or {}).get("notified_time_to_cpa_s") or (old or {}).get("time_to_cpa_s"),
                    previous_heading_deg=(old or {}).get("notified_heading_deg"),
                    previous_source=(old or {}).get("notified_source"),
                    new_prediction=pred,
                    aircraft=ac,
                    samples=hist,
                    route_suppressed=route_suppressed,
                    route_reason=route_gate.reason if route_gate else "",
                ).as_dict()
                enqueue_trajectory_change(
                    user_id=uid,
                    aircraft=ac,
                    prediction=pred,
                    change_kind="trajectory_updated",
                    notification_id=nid,
                    stage=stage,
                    pre_change_mistake=mistake_attr,
                    alert_radius_km=radius,
                )
                try:
                    from app.telemetry_v67 import community_telemetry

                    community_telemetry.bump_counter("trajectory_changes")
                    community_telemetry.emit_background(
                        kind="trajectory_updated",
                        stable_reason_code="TRAJECTORY_UPDATED",
                        pre_change_mistake=mistake_attr,
                        extra={
                            "stage": str(stage),
                            "alert_radius_km": round(float(radius), 2),
                        },
                    )
                except Exception:
                    pass
            except Exception:
                logger.debug("trajectory_updated_audit_failed user=%s icao=%s", uid, ac.icao24, exc_info=True)
        elif new_msgid and not active:
            try:
                from app.telemetry_v67 import community_telemetry

                community_telemetry.bump_counter("normal_alerts")
            except Exception:
                pass

        next_notified_eta = pred.time_to_cpa_s if (new_msgid and (not active or changed)) else (old or {}).get("notified_time_to_cpa_s")
        next_notified_hdg = getattr(ac, "heading", None) if (new_msgid and (not active or changed)) else (old or {}).get("notified_heading_deg")
        next_notified_src = getattr(ac, "source", None) if (new_msgid and (not active or changed)) else (old or {}).get("notified_source")

        await states.update_one(
            {"user_id": uid, "aircraft_icao24": ac.icao24},
            {"$set": {
                "user_id": uid,
                "aircraft_icao24": ac.icao24,
                "aircraft_type": typ,
                "notification_id": nid,
                "message_id": msgid,
                "stage": stage,
                "active": is_now_active,
                "projected_closest_km": pred.projected_closest_km,
                "notified_projected_closest_km": next_notified_cpa,
                "notified_time_to_cpa_s": next_notified_eta,
                "notified_heading_deg": next_notified_hdg,
                "notified_source": next_notified_src,
                "observed_closest_km": observed_closest,
                "time_to_cpa_s": pred.time_to_cpa_s,
                "prediction_at": datetime.now(timezone.utc),
                "confidence": pred.confidence,
                "cancel_confirmation_count": 0,
                "route_cancel_confirmation_count": 0,
                "traj_cancel_confirmation_count": 0,
                "initial_confirmation_count": 0 if is_now_active else initial_count,
                "initial_candidate_projected_closest_km": None if is_now_active else initial_cpa,
                "initial_candidate_time_to_cpa_s": None if is_now_active else initial_eta,
                "updated_at": datetime.now(timezone.utc),
                "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
                **route_state,
            }, "$unset": {
                "candidate_projected_closest_km": "",
                "candidate_state": "",
                "candidate_confidence": "",
                "candidate_time_to_cpa_s": "",
            }},
            upsert=True,
        )
        if should_send:
            if new_msgid:
                finalize_phase1_decision(
                    diag_ctx,
                    final_decision="alert",
                    stable_reason_code="ALERT_SENT_INITIAL" if not prior_msgid else "ALERT_UPDATED_ACTIVE_STAGE",
                    notification_id=nid,
                )
            else:
                dec, rc = _classify_missing_delivery("ALERT_TELEGRAM_DELIVERY_FAILED")
                finalize_phase1_decision(
                    diag_ctx,
                    final_decision=dec,
                    stable_reason_code=rc,
                    notification_id=nid,
                )
        elif not prior_msgid and initial_allowed and not initial_ready:
            finalize_phase1_decision(
                diag_ctx,
                final_decision="hold",
                stable_reason_code="INITIAL_CONFIRMATION_PENDING",
                notification_id=nid,
            )
        else:
            finalize_phase1_decision(
                diag_ctx,
                final_decision="suppress",
                stable_reason_code="SUPPRESSED_USER_STAGE_PREFERENCE",
                notification_id=nid,
            )
    return count
