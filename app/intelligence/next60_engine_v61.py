"""Plane Alerts v6.1 Standalone `/next60` Departure, Arrival & Seasonal Route Engine.

Replaces the legacy single-query `/next60` bottleneck (which truncated global route
samples at `.limit(3000)` without spatial filtering) with a multi-layer, 100% free
deterministic engine (no paid AeroDataBox dependency):

1. **Layer B — Nearby Airport Ground/Taxi & Early-Climb Departures (10–40 min):**
   Detects aircraft on ground or climbing out of nearby commercial airports via live
   unfiltered ADS-B and matches their callsigns against historical pass corridors and
   free `adsb.lol` origin/destination corridors.
2. **Layer C — Far-Out Inbound Regional Arrivals (15–60 min):**
   Identifies regional traffic 35–380 km out whose inbound corridor toward nearby
   airports or overflight track crosses the user's alert zone within 60 minutes.
3. **Layer D — 28-Day Seasonal & Runway-Config Pass Pattern Store (`next60_passes.sqlite3`):**
   Learns recurring flight passes conditioned on **IATA summer/winter season**,
   **live wind/runway-direction regime**, **weekday cadence**, and **7-day exponential
   half-life decay** so daily runway flips and summer/winter route shifts adapt automatically.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import statistics
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.aircraft.categories import AIRCRAFT_CATEGORIES, resolve_match_prefixes
from app.config import settings
from app.database import get_db
from app.storage_protocol_v61 import STANDARD_PASS_RETENTION_DAYS
from app.intelligence.route_point_index import route_point_index
from app.worker.geo import haversine, km_to_nautical_miles
from .airport_repository import airport_repository
from .flight_positions import flight_positions
from .pass_likelihood import (
    MIN_LINE_PROBABILITY,
    PassHistory,
    PassLikelihood,
    confidence_label,
    learned_confidence_label,
    straight_track_probability,
)
from .route_history import normalize_flight_key, route_history_service
from .route_oracle_client_v68 import route_oracle_client
from .traffic_flow import FlowForecast, forecast as forecast_by_traffic, weighted_median
from .trajectory import bearing_deg

logger = logging.getLogger(__name__)

DEFAULT_ROOT = "/data/prediction_lab"
PASS_LOOKBACK_DAYS = 28
HALF_LIFE_DAYS = 7.0
REGIONAL_ADSB_CACHE_TTL_S = 45.0
MIN_TRAFFIC_PROBABILITY = 0.50  # list a flight when at least half of its forerunners came here
MAX_TRAFFIC_MISS = 0.20  # and drop it from the timetable rows when almost none did
SAME_SERVICE_S = 5400.0  # an earlier pass within this of the usual time was the same service

_db_lock = threading.Lock()
_adsb_cache: dict[tuple[float, float], tuple[float, list[Any]]] = {}
_adsb_lock = asyncio.Lock()


def _root_path() -> Path:
    raw = os.getenv("PREDICTION_LAB_ROOT", DEFAULT_ROOT).strip() or DEFAULT_ROOT
    return Path(raw)


def pass_db_path() -> Path:
    return _root_path() / "runtime" / "next60_passes.sqlite3"


def route_db_path() -> Path:
    return _root_path() / "runtime" / "route_history.sqlite3"


def _region_cell(lat: float, lon: float) -> str:
    return f"{round(float(lat) * 4) / 4:.2f}:{round(float(lon) * 4) / 4:.2f}"


def _last_sunday(year: int, month: int) -> date:
    if month == 12:
        last_day = date(year, 12, 31)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last_day.weekday() + 1) % 7  # Sunday -> 0
    return last_day - timedelta(days=offset)


def iata_season(dt: datetime) -> str:
    """Return `'summer'` or `'winter'` per IATA Northern Hemisphere schedule switch dates."""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    y = utc_dt.year
    summer_start = datetime(y, 3, _last_sunday(y, 3).day, 1, 0, tzinfo=timezone.utc)
    winter_start = datetime(y, 10, _last_sunday(y, 10).day, 1, 0, tzinfo=timezone.utc)
    return "summer" if summer_start <= utc_dt < winter_start else "winter"


def wind_runway_regime(wind_dir_deg: float | None, wind_speed_kmh: float | None) -> str:
    """Bucket surface wind into runway-flow quadrants (`CALM`, `N`, `E`, `S`, `W`)."""
    if wind_dir_deg is None or wind_speed_kmh is None or float(wind_speed_kmh) < 9.0:
        return "CALM"
    d = float(wind_dir_deg) % 360.0
    if d >= 315.0 or d < 45.0:
        return "N"
    if d < 135.0:
        return "E"
    if d < 225.0:
        return "S"
    return "W"


def _connect_pass_db() -> sqlite3.Connection:
    path = pass_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS next60_passes (
            callsign TEXT NOT NULL,
            utc_date TEXT NOT NULL,
            region_cell TEXT NOT NULL,
            observed_at REAL NOT NULL,
            sod_seconds REAL NOT NULL,
            weekday INTEGER NOT NULL,
            iata_season TEXT NOT NULL,
            wind_regime TEXT NOT NULL,
            closest_km REAL NOT NULL,
            pass_lat REAL NOT NULL,
            pass_lon REAL NOT NULL,
            track_deg REAL,
            altitude_m REAL,
            aircraft_type TEXT,
            origin_icao TEXT,
            dest_icao TEXT,
            PRIMARY KEY (callsign, utc_date, region_cell)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS next60_passes_region_idx ON next60_passes(region_cell, observed_at)")
    return conn


def record_observed_pass_sync(
    *,
    callsign: str,
    observer_lat: float,
    observer_lon: float,
    pass_lat: float,
    pass_lon: float,
    closest_km: float,
    observed_at: float,
    track_deg: float | None = None,
    altitude_m: float | None = None,
    aircraft_type: str = "",
    wind_regime: str = "CALM",
    origin_icao: str = "",
    dest_icao: str = "",
) -> None:
    """Upsert compact ~120B pass summary into `next60_passes.sqlite3` (keeps daily minimum CPA)."""
    cs = normalize_flight_key(callsign)
    if not cs or closest_km > 40.0:
        return
    dt = datetime.fromtimestamp(float(observed_at), timezone.utc)
    utc_date = dt.date().isoformat()
    sod = dt.hour * 3600.0 + dt.minute * 60.0 + dt.second
    cell = _region_cell(observer_lat, observer_lon)
    season = iata_season(dt)
    try:
        with _db_lock:
            conn = _connect_pass_db()
            try:
                conn.execute(
                    """
                    INSERT INTO next60_passes(
                        callsign, utc_date, region_cell, observed_at, sod_seconds, weekday,
                        iata_season, wind_regime, closest_km, pass_lat, pass_lon, track_deg,
                        altitude_m, aircraft_type, origin_icao, dest_icao
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(callsign, utc_date, region_cell) DO UPDATE SET
                        observed_at=CASE WHEN excluded.closest_km <= next60_passes.closest_km THEN excluded.observed_at ELSE next60_passes.observed_at END,
                        sod_seconds=CASE WHEN excluded.closest_km <= next60_passes.closest_km THEN excluded.sod_seconds ELSE next60_passes.sod_seconds END,
                        closest_km=MIN(next60_passes.closest_km, excluded.closest_km),
                        pass_lat=CASE WHEN excluded.closest_km <= next60_passes.closest_km THEN excluded.pass_lat ELSE next60_passes.pass_lat END,
                        pass_lon=CASE WHEN excluded.closest_km <= next60_passes.closest_km THEN excluded.pass_lon ELSE next60_passes.pass_lon END,
                        track_deg=COALESCE(excluded.track_deg, next60_passes.track_deg),
                        altitude_m=COALESCE(excluded.altitude_m, next60_passes.altitude_m),
                        aircraft_type=CASE WHEN excluded.aircraft_type <> '' THEN excluded.aircraft_type ELSE next60_passes.aircraft_type END,
                        wind_regime=CASE WHEN excluded.wind_regime <> 'CALM' THEN excluded.wind_regime ELSE next60_passes.wind_regime END,
                        origin_icao=CASE WHEN excluded.origin_icao <> '' THEN excluded.origin_icao ELSE next60_passes.origin_icao END,
                        dest_icao=CASE WHEN excluded.dest_icao <> '' THEN excluded.dest_icao ELSE next60_passes.dest_icao END
                    """,
                    (
                        cs,
                        utc_date,
                        cell,
                        float(observed_at),
                        round(sod, 1),
                        int(dt.weekday()),
                        season,
                        str(wind_regime or "CALM"),
                        round(float(closest_km), 3),
                        round(float(pass_lat), 4),
                        round(float(pass_lon), 4),
                        round(float(track_deg), 1) if track_deg is not None else None,
                        round(float(altitude_m), 0) if altitude_m is not None else None,
                        str(aircraft_type or "").upper().strip(),
                        str(origin_icao or "").upper().strip(),
                        str(dest_icao or "").upper().strip(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
    except sqlite3.Error as exc:
        logger.debug("next60_pass_record_failed error=%s", type(exc).__name__)


def _cross_track_and_along_km(
    orig_lat: float,
    orig_lon: float,
    dest_lat: float,
    dest_lon: float,
    obs_lat: float,
    obs_lon: float,
) -> tuple[float, float, float]:
    """Return `(cross_track_km, along_track_km, total_leg_km)` from origin->dest to observer."""
    r_km = 6371.0
    total_km = haversine(orig_lat, orig_lon, dest_lat, dest_lon)
    if total_km < 1.0:
        return haversine(orig_lat, orig_lon, obs_lat, obs_lon), 0.0, total_km
    d13 = haversine(orig_lat, orig_lon, obs_lat, obs_lon) / r_km
    theta13 = math.radians(bearing_deg(orig_lat, orig_lon, obs_lat, obs_lon))
    theta12 = math.radians(bearing_deg(orig_lat, orig_lon, dest_lat, dest_lon))
    sin_xt = max(-1.0, min(1.0, math.sin(d13) * math.sin(theta13 - theta12)))
    d_xt = math.asin(sin_xt)
    cos_at = max(-1.0, min(1.0, math.cos(d13) / max(1e-6, math.cos(d_xt))))
    d_at = math.acos(cos_at)
    # Sign of along-track
    heading_diff = abs((math.degrees(theta13) - math.degrees(theta12) + 180.0) % 360.0 - 180.0)
    along_km = (-1.0 if heading_diff > 90.0 else 1.0) * d_at * r_km
    return abs(d_xt * r_km), along_km, total_km


def _circular_weighted_sod(samples: list[tuple[float, float]]) -> tuple[float, float]:
    """Compute circular weighted mean time-of-day (seconds) and weighted spread (seconds)."""
    total_w = sum(w for _, w in samples) or 1.0
    sin_sum = sum(w * math.sin(2.0 * math.pi * (sod / 86400.0)) for sod, w in samples)
    cos_sum = sum(w * math.cos(2.0 * math.pi * (sod / 86400.0)) for sod, w in samples)
    angle = math.atan2(sin_sum / total_w, cos_sum / total_w)
    mean_sod = (angle / (2.0 * math.pi)) * 86400.0
    if mean_sod < 0:
        mean_sod += 86400.0

    diffs: list[float] = []
    for sod, _ in samples:
        delta = abs((sod - mean_sod + 43200.0) % 86400.0 - 43200.0)
        diffs.append(delta)
    spread = float(statistics.median(diffs)) if len(diffs) >= 3 else (max(diffs) if diffs else 0.0)
    return mean_sod, spread


def _load_spatial_route_passes_sync(
    observer_lat: float,
    observer_lon: float,
    corridor_km: float,
    cutoff_date: str,
) -> list[dict[str, Any]]:
    """Scan BOTH `next60_passes.sqlite3` and `route_history.sqlite3` with spatial bounding-box filter."""
    results: dict[tuple[str, str], dict[str, Any]] = {}
    cells = {
        f"{(round(observer_lat * 4) / 4) + dlat:.2f}:{(round(observer_lon * 4) / 4) + dlon:.2f}"
        for dlat in (-0.25, 0.0, 0.25)
        for dlon in (-0.25, 0.0, 0.25)
    }

    # 1. Read compact 28-day pass store
    pdb = pass_db_path()
    if pdb.is_file():
        try:
            conn = sqlite3.connect(pdb, timeout=3.0)
            try:
                placeholders = ",".join("?" for _ in cells)
                rows = conn.execute(
                    f"""
                    SELECT callsign, utc_date, sod_seconds, weekday, iata_season, wind_regime,
                           closest_km, pass_lat, pass_lon, aircraft_type
                    FROM next60_passes
                    WHERE region_cell IN ({placeholders}) AND utc_date >= ?
                    ORDER BY observed_at DESC
                    """,
                    (*sorted(cells), cutoff_date),
                ).fetchall()
                for cs, udate, sod, wday, seas, wreg, ckm, plat, plon, actype in rows:
                    true_dist = haversine(observer_lat, observer_lon, float(plat), float(plon))
                    if true_dist <= corridor_km:
                        results[(str(cs), str(udate))] = {
                            "callsign": str(cs),
                            "utc_date": str(udate),
                            "sod_seconds": float(sod),
                            "weekday": int(wday),
                            "iata_season": str(seas),
                            "wind_regime": str(wreg),
                            "closest_km": round(true_dist, 3),
                            "aircraft_type": str(actype or ""),
                        }
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    # 2. Also harvest spatially matching passes from `route_history.sqlite3` (kept in memory by RoutePointIndex)
    rdb = route_db_path()
    if rdb.is_file():
        try:
            for hit in route_point_index.nearest(rdb, observer_lat, observer_lon, corridor_km, cutoff_date):
                key = (hit.callsign, hit.utc_date)
                lead_s = round(hit.observed_at - hit.first_seen_at, 1)
                if key in results:
                    results[key]["lead_s"] = lead_s
                    continue
                dt = datetime.fromtimestamp(hit.observed_at, timezone.utc)
                results[key] = {
                    "callsign": hit.callsign,
                    "utc_date": hit.utc_date,
                    "sod_seconds": dt.hour * 3600.0 + dt.minute * 60.0 + dt.second,
                    "weekday": int(dt.weekday()),
                    "iata_season": iata_season(dt),
                    "wind_regime": "CALM",
                    "closest_km": round(hit.distance_km, 3),
                    "aircraft_type": hit.aircraft_type,
                    "lead_s": lead_s,
                }
        except sqlite3.Error:
            logger.warning("next60_route_history_unavailable", exc_info=True)

    return list(results.values())


def build_seasonal_learned_docs(
    passes: list[dict[str, Any]],
    *,
    now: datetime,
    active_wind_regime: str = "CALM",
    max_horizon_s: float = 3600.0,
    radius_km: float | None = None,
) -> list[dict[str, Any]]:
    """Produce season-, runway-wind-, and recency-weighted 0–60 min schedule forecasts."""
    current_season = iata_season(now)
    current_weekday = now.weekday()
    history = PassHistory(passes, now=now, radius_km=radius_km)
    by_callsign: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in passes:
        cs = str(row.get("callsign") or "").strip().upper()
        if cs:
            by_callsign[cs].append(row)

    docs: list[dict[str, Any]] = []
    for callsign, items in by_callsign.items():
        if history.already_flown(callsign):
            continue  # today's flight has been and gone
        weighted_sod: list[tuple[float, float]] = []
        distances: list[float] = []
        leads: list[float] = []
        distinct_days: set[str] = set()
        ac_type = ""
        season_matches = 0
        wind_matches = 0

        for item in items:
            day_str = str(item.get("utc_date") or "")
            if not day_str or day_str in distinct_days:
                continue
            distinct_days.add(day_str)
            try:
                age_days = max(1.0, float((now.date() - date.fromisoformat(day_str)).days))
            except ValueError:
                age_days = 14.0

            # Exponential recency half-life (7 days) so route shifts adapt rapidly
            weight = 0.5 ** (age_days / HALF_LIFE_DAYS)
            if item.get("iata_season") == current_season:
                weight *= 1.5
                season_matches += 1
            else:
                weight *= 0.45  # Down-weight opposite IATA season!

            item_wind = str(item.get("wind_regime") or "CALM")
            if active_wind_regime != "CALM" and item_wind != "CALM":
                if item_wind == active_wind_regime:
                    weight *= 1.75
                    wind_matches += 1
                else:
                    weight *= 0.55

            if int(item.get("weekday", -1)) == current_weekday:
                weight *= 1.35

            weighted_sod.append((float(item["sod_seconds"]), weight))
            distances.append(float(item["closest_km"]))
            if item.get("lead_s") is not None:
                leads.append(float(item["lead_s"]))
            ac_type = ac_type or str(item.get("aircraft_type") or "")

        if len(distinct_days) < 2:
            continue  # one sighting is not a schedule

        if radius_km is not None and statistics.median(distances) > radius_km:
            continue  # it usually stays just outside the circle

        pred_sod, spread_s = _circular_weighted_sod(weighted_sod)
        if spread_s > 2700.0 and len(distinct_days) < 3:
            continue

        # Evaluate candidate day offsets (-1, 0, +1) around midnight wrap
        midnight = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        best_cpa: datetime | None = None
        best_horizon: float | None = None
        for day_shift in (-1, 0, 1):
            cand = midnight + timedelta(days=day_shift, seconds=pred_sod)
            h_s = (cand - now).total_seconds()
            if 0.0 <= h_s <= max_horizon_s:
                best_cpa = cand
                best_horizon = h_s
                break
        if best_cpa is None or best_horizon is None:
            continue

        likelihood = history.likelihood(callsign, pred_sod)
        if not likelihood.worth_showing:
            continue

        half_window = max(600.0, min(1800.0, spread_s + 300.0))
        detail = f"Usual time · passed on {likelihood.days_passed} of {likelihood.days_covered} recorded days"
        if wind_matches:
            detail += f" · {active_wind_regime}-wind corridor"
        docs.append({
            "callsign": callsign,
            "aircraft_type": ac_type,
            "predicted_cpa_at": best_cpa,
            "window_start": best_cpa - timedelta(seconds=half_window),
            "window_end": best_cpa + timedelta(seconds=half_window),
            "prediction_horizon_s": round(best_horizon, 1),
            "predicted_closest_km": round(float(statistics.median(distances)), 2),
            "historical_days": len(distinct_days),
            "historical_time_spread_s": round(spread_s, 1),
            "confidence": learned_confidence_label(likelihood.probability),
            "pass_probability": round(likelihood.probability, 2),
            "source": "seasonal_pattern",
            "source_detail": detail,
            "usual_lead_s": statistics.median(leads) if leads else None,
        })

    docs.sort(key=lambda d: d["predicted_cpa_at"])
    return docs


async def _regional_live_aircraft(lat: float, lon: float, radius_km: float) -> list[Any]:
    """Query regional ADS-B traffic (ground + airborne) with a 45s shared cache."""
    key = (round(float(lat) * 4) / 4, round(float(lon) * 4) / 4)
    now_m = time.monotonic()
    async with _adsb_lock:
        cached = _adsb_cache.get(key)
        if cached and cached[0] > now_m:
            return list(cached[1])
    try:
        from app.worker.monitor import get_provider_manager

        radius_nm = min(220, max(120, int(km_to_nautical_miles(min(380.0, radius_km + 320.0)))))
        aircraft, _ = await asyncio.wait_for(
            get_provider_manager().query_providers(latitude=lat, longitude=lon, radius_nm=radius_nm, provider_names=None),
            timeout=3.5,
        )
    except Exception:
        aircraft = []
    async with _adsb_lock:
        _adsb_cache[key] = (time.monotonic() + REGIONAL_ADSB_CACHE_TTL_S, list(aircraft))
        while len(_adsb_cache) > 64:
            _adsb_cache.pop(next(iter(_adsb_cache)))
    return list(aircraft)


def recent_live_aircraft(max_age_s: float = 120.0) -> list[Any]:
    """Aircraft from the regional cache no older than ``max_age_s``, newest region first."""
    oldest_expiry = time.monotonic() + REGIONAL_ADSB_CACHE_TTL_S - max_age_s
    out: list[Any] = []
    seen: set[str] = set()
    for expires_at, aircraft in sorted(_adsb_cache.values(), key=lambda entry: entry[0], reverse=True):
        if expires_at < oldest_expiry:
            break
        for ac in aircraft or []:
            icao = str(getattr(ac, "icao24", "") or "").strip().lower()
            if icao and icao not in seen:
                seen.add(icao)
                out.append(ac)
    return out


def _matches_user_watch(ac_type: str, watched_prefixes: set[str]) -> bool:
    if not watched_prefixes:
        return True
    code = (ac_type or "").strip().upper()
    if not code:
        return True  # keep unknown-type ground departures visible until type resolves
    return any(code.startswith(p) for p in watched_prefixes)


def _learned_likelihood(history: PassHistory | None, callsign: str, now: datetime, eta_s: float) -> PassLikelihood | None:
    if history is None or not callsign:
        return None
    at = now + timedelta(seconds=eta_s)
    return history.likelihood(callsign, at.hour * 3600.0 + at.minute * 60.0 + at.second)


def _moved(doc: dict[str, Any], shift_s: float) -> dict[str, Any]:
    """The same row, that many seconds later."""
    moved = {**doc, "prediction_horizon_s": round(float(doc["prediction_horizon_s"]) + shift_s, 1)}
    for field in ("predicted_cpa_at", "window_start", "window_end"):
        moved[field] = doc[field] + timedelta(seconds=shift_s)
    return moved


def usual_time_docs(
    docs: list[dict[str, Any]], archive: dict[str, list[dict[str, Any]]], *, now: datetime
) -> list[dict[str, Any]]:
    """Set the usual time from up to four weeks of earlier passes, given that the flight is not here yet.

    A few local days say little about a flight that leaves ten minutes earlier or later every day.
    Times that can no longer happen, because the flight would be on the radar by now, do not count.
    Checked on 249 passes: the typical error went from 9.7 to 6.6 minutes. Most of what is left is how
    much these flights vary from day to day (about 6 minutes).
    """
    out: list[dict[str, Any]] = []
    for doc in docs:
        usual_s = float(doc["prediction_horizon_s"])
        lead_s = float(doc.get("usual_lead_s") or 0.0)
        times = []
        for item in archive.get(str(doc.get("callsign") or ""), []):
            age_days = max(1, round((now.timestamp() + usual_s - float(item["at"])) / 86400.0))
            horizon_s = float(item["at"]) + age_days * 86400.0 - now.timestamp()
            if abs(horizon_s - usual_s) <= SAME_SERVICE_S:
                times.append((horizon_s, 0.5 ** (age_days / HALF_LIFE_DAYS)))
        if len(times) >= 3:
            possible = [(at, weight) for at, weight in times if at >= lead_s]
            eta_s = weighted_median(possible) if possible else lead_s
            around = [(abs(at - eta_s), weight) for at, weight in possible or times]
            half_window = timedelta(seconds=max(300.0, min(1800.0, 2.0 * weighted_median(around))))
        else:
            eta_s, half_window = max(usual_s, lead_s), None
        if eta_s > 3600.0:
            continue
        doc = _moved(doc, eta_s - usual_s)
        if half_window is not None:
            doc["window_start"], doc["window_end"] = doc["predicted_cpa_at"] - half_window, doc["predicted_cpa_at"] + half_window
        out.append(doc)
    return out


def _forecast_by_traffic(
    live_traffic: list[Any], *, observer_lat: float, observer_lon: float, radius_km: float, now: datetime
) -> dict[int, FlowForecast]:
    """What earlier flights did from where each aircraft is now, by position in ``live_traffic``."""
    found: dict[int, FlowForecast] = {}
    for i, ac in enumerate(live_traffic):
        heading = getattr(ac, "heading", None)
        speed = float(getattr(ac, "ground_speed", None) or getattr(ac, "ground_speed_kts", None) or 0.0)
        if not getattr(ac, "has_position", False) or heading is None or speed < 110.0:
            continue
        altitude = getattr(ac, "altitude", None)
        forecast = forecast_by_traffic(
            latitude=float(ac.latitude),
            longitude=float(ac.longitude),
            heading_deg=float(heading),
            speed_kts=speed,
            altitude_m=float(altitude) if altitude is not None else None,
            observer_lat=observer_lat,
            observer_lon=observer_lon,
            radius_km=radius_km,
            now=now.timestamp(),
            callsign=normalize_flight_key(getattr(ac, "callsign", "")),
            horizon_s=3600.0,
        )
        if forecast is not None and forecast.usable:
            found[i] = forecast
    return found


def reconcile_schedule_with_live(
    docs: list[dict[str, Any]],
    live_traffic: list[Any],
    *,
    observer_lat: float,
    observer_lon: float,
    turned_away: set[str],
    max_horizon_s: float = 3600.0,
) -> list[dict[str, Any]]:
    """Correct usual-time rows with what the same flight is doing right now.

    A flight that is in the air and heading elsewhere is dropped, and one that is still too far
    in the air on its way here gets the time it needs from where it is.
    """
    airborne = {}
    for ac in live_traffic:
        cs = normalize_flight_key(getattr(ac, "callsign", ""))
        speed = float(getattr(ac, "ground_speed", None) or getattr(ac, "ground_speed_kts", None) or 0.0)
        if cs and getattr(ac, "has_position", False) and speed >= 110.0:
            airborne[cs] = (ac, speed)
    out: list[dict[str, Any]] = []
    for doc in docs:
        cs = str(doc.get("callsign") or "")
        if cs in turned_away:
            continue
        entry = airborne.get(cs)
        if entry is None:
            out.append(doc)
            continue
        ac, speed = entry
        distance = haversine(observer_lat, observer_lon, float(ac.latitude), float(ac.longitude))
        heading = getattr(ac, "heading", None)
        if heading is not None:
            to_observer = bearing_deg(float(ac.latitude), float(ac.longitude), observer_lat, observer_lon)
            if abs((float(heading) - to_observer + 180.0) % 360.0 - 180.0) > 90.0:
                continue
        closest = float(doc.get("predicted_closest_km") or 0.0)
        # A little is added because everybody slows down on the way in.
        eta_s = 60.0 + max(0.0, distance - closest) / (speed * 0.514444 / 1000.0)
        if eta_s > max_horizon_s:
            continue
        doc = _moved(doc, eta_s - float(doc["prediction_horizon_s"]))
        margin = timedelta(seconds=max(180.0, 0.12 * eta_s))
        doc["window_start"], doc["window_end"] = doc["predicted_cpa_at"] - margin, doc["predicted_cpa_at"] + margin
        doc["source_detail"] = f"In the air, {distance:.0f} km away · {doc.get('source_detail') or 'usual flight'}"
        out.append({**doc, "aircraft_icao24": str(getattr(ac, "icao24", "") or "").lower()})
    return out


async def build_departure_and_arrival_docs(
    *,
    observer_lat: float,
    observer_lon: float,
    radius_km: float,
    now: datetime,
    known_pass_callsigns: dict[str, float],
    watched_prefixes: set[str],
    history: PassHistory | None = None,
    turned_away: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Discover upcoming passes from ground/taxiing departures at nearby airports & far-out arrivals.

    ``turned_away`` is filled with flights the route history expects to turn off before the observer.
    """
    nearby_airports = airport_repository.nearby_runway_airports(
        observer_lat,
        observer_lon,
        max_distance_km=95.0,
        limit=8,
    )
    live_traffic = await _regional_live_aircraft(observer_lat, observer_lon, radius_km)
    if not live_traffic:
        return []

    corridor_limit_km = radius_km + max(2.5, radius_km * 0.25)
    candidates: list[dict[str, Any]] = []
    route_lookup_budget = 6
    by_traffic = await asyncio.to_thread(
        _forecast_by_traffic, live_traffic, observer_lat=observer_lat, observer_lon=observer_lon, radius_km=radius_km, now=now
    )
    certain: set[str] = set()  # flights that the route archive below has nothing to add to

    for i, ac in enumerate(live_traffic):
        if not getattr(ac, "has_position", False):
            continue
        cs = normalize_flight_key(getattr(ac, "callsign", ""))
        icao = str(getattr(ac, "icao24", "") or "").lower().strip()
        ac_type = str(getattr(ac, "aircraft_type", "") or "").upper().strip()
        if not _matches_user_watch(ac_type, watched_prefixes):
            continue

        ac_lat, ac_lon = float(ac.latitude), float(ac.longitude)
        dist_obs_km = haversine(observer_lat, observer_lon, ac_lat, ac_lon)
        alt_m = getattr(ac, "altitude", None)
        if alt_m is None:
            alt_m = getattr(ac, "altitude_m", None)
        gs_kt = float(getattr(ac, "ground_speed", None) or getattr(ac, "ground_speed_kts", None) or 0.0)
        hdg = getattr(ac, "heading", None)
        vr_mps = getattr(ac, "vertical_rate_mps", None)
        pos_age_s = max(0.0, float(getattr(ac, "position_age_s", 0.0) or 0.0))

        # Check if aircraft is on ground or genuinely climbing (<3,200 m AGL) at a nearby airport.
        # Exclude descending arrivals on final approach (vr_mps < 0)!
        dep_airport = None
        for ap in nearby_airports:
            d_ap = haversine(ap.latitude_deg, ap.longitude_deg, ac_lat, ac_lon)
            ap_elev = float(ap.elevation_m or 0.0)
            is_descending = vr_mps is not None and float(vr_mps) <= -1.0
            is_ground = (
                d_ap <= 6.5
                and not is_descending
                and gs_kt <= 60.0
                and (alt_m is None or float(alt_m) <= ap_elev + 150.0)
            )
            is_climbing = vr_mps is not None and float(vr_mps) >= 1.5
            is_early_climb = (
                d_ap <= 22.0
                and is_climbing
                and alt_m is not None
                and (ap_elev + 150.0) < float(alt_m) <= (ap_elev + 3200.0)
                and gs_kt >= 110.0
            )
            if is_ground or is_early_climb:
                dep_airport = (ap, is_ground, d_ap)
                break

        if cs and history is not None and history.already_flown(cs):
            continue  # it has passed the observer and is now on its way elsewhere

        traffic = by_traffic.get(i)
        if traffic is not None and dist_obs_km > radius_km:
            if cs and (traffic.probability >= MIN_TRAFFIC_PROBABILITY or traffic.probability <= MAX_TRAFFIC_MISS):
                certain.add(cs)
            if traffic.probability >= MIN_TRAFFIC_PROBABILITY and traffic.eta_s is not None:
                eta_s = max(0.0, traffic.eta_s - pos_age_s)
                if 180.0 <= eta_s <= 3600.0:
                    cpa_at = now + timedelta(seconds=eta_s)
                    margin = timedelta(seconds=max(120.0, 0.2 * eta_s))
                    name = cs or icao.upper()
                    candidates.append({
                        "callsign": name,
                        "aircraft_icao24": icao,
                        "aircraft_type": ac_type,
                        "predicted_cpa_at": cpa_at,
                        "window_start": cpa_at - margin,
                        "window_end": cpa_at + margin,
                        "prediction_horizon_s": round(eta_s, 1),
                        "predicted_closest_km": round(traffic.closest_km, 2),
                        "confidence": confidence_label(traffic.probability),
                        "pass_probability": round(traffic.probability, 2),
                        "stage": "inbound",
                        "source": "arrival",
                        "source_detail": f"In the air, {dist_obs_km:.0f} km out · on the way {traffic.tracks} earlier flights took",
                    })
                continue
            if traffic.probability <= MAX_TRAFFIC_MISS:
                if cs and turned_away is not None:
                    turned_away.add(cs)
                continue

        bearing_gap = (
            abs((float(hdg) - bearing_deg(ac_lat, ac_lon, observer_lat, observer_lon) + 180.0) % 360.0 - 180.0)
            if hdg is not None
            else None
        )

        if dep_airport is not None and cs:
            ap, is_ground, _ = dep_airport
            if not is_ground and bearing_gap is not None and bearing_gap > 90.0:
                continue  # climbing out in the other direction
            ap_code = ap.iata_code or ap.gps_code or ap.ident
            hist_cpa = known_pass_callsigns.get(cs)
            est_cpa_km: float | None = hist_cpa
            dest_label = ""

            if est_cpa_km is None and route_lookup_budget > 0:
                route_lookup_budget -= 1
                try:
                    rinfo = await asyncio.wait_for(route_history_service.resolve_route(ac), timeout=1.2)
                except Exception:
                    rinfo = None
                if rinfo and rinfo.destination and rinfo.destination.latitude is not None and rinfo.destination.longitude is not None:
                    xt_km, at_km, leg_km = _cross_track_and_along_km(
                        ap.latitude_deg,
                        ap.longitude_deg,
                        float(rinfo.destination.latitude),
                        float(rinfo.destination.longitude),
                        observer_lat,
                        observer_lon,
                    )
                    if 2.0 <= at_km <= leg_km and xt_km <= corridor_limit_km:
                        est_cpa_km = xt_km
                        dest_label = rinfo.destination.iata or rinfo.destination.icao or ""

            if est_cpa_km is not None and est_cpa_km <= corridor_limit_km:
                climb_speed_kms = max(0.16, (gs_kt * 0.514444 / 1000.0) if not is_ground else 0.19)
                taxi_roll_s = (540.0 if gs_kt < 8.0 else 300.0) if is_ground else 0.0
                eta_s = taxi_roll_s + (dist_obs_km / climb_speed_kms)
                learned = _learned_likelihood(history, cs, now, eta_s) if hist_cpa is not None else None
                if learned is not None and not learned.worth_showing:
                    continue
                if 180.0 <= eta_s <= 3600.0:
                    cpa_at = now + timedelta(seconds=eta_s)
                    detail = f"Departing {ap_code}" + (f" → {dest_label}" if dest_label else "") + (" (taxi/ground)" if is_ground else " (initial climb)")
                    candidates.append({
                        "callsign": cs,
                        "aircraft_icao24": icao,
                        "aircraft_type": ac_type,
                        "predicted_cpa_at": cpa_at,
                        "window_start": cpa_at - timedelta(minutes=5),
                        "window_end": cpa_at + timedelta(minutes=6),
                        "prediction_horizon_s": round(eta_s, 1),
                        "predicted_closest_km": round(est_cpa_km, 2),
                        "confidence": learned_confidence_label(learned.probability) if learned is not None else "Low",
                        "stage": "departing",
                        "source": "departure",
                        "source_detail": detail,
                    })
                continue

        # Layer C: Far-out airborne regional arrivals / overflights (35–380 km out)
        if 35.0 <= dist_obs_km <= 380.0 and gs_kt >= 160.0 and hdg is not None:
            angle_diff = float(bearing_gap)
            if angle_diff >= 45.0:
                continue
            xt_km = dist_obs_km * math.sin(math.radians(angle_diff))
            along_km = dist_obs_km * math.cos(math.radians(angle_diff))
            hist_cpa = known_pass_callsigns.get(cs) if cs else None
            if xt_km <= max(corridor_limit_km, 35.0) and along_km > 15.0:
                speed_kms = max(0.12, (gs_kt * 0.514444) / 1000.0)
                eta_s = max(0.0, (along_km / speed_kms) - pos_age_s)
                line_probability = straight_track_probability(
                    cross_track_km=xt_km,
                    along_track_km=along_km,
                    radius_km=radius_km,
                    altitude_m=float(alt_m) if alt_m is not None else None,
                    vertical_rate_mps=float(vr_mps) if vr_mps is not None else None,
                )
                learned = _learned_likelihood(history, cs, now, eta_s) if hist_cpa is not None else None
                learned_probability = learned.probability if learned is not None and learned.worth_showing else 0.0
                probability = 1.0 - (1.0 - line_probability) * (1.0 - learned_probability)
                # Earlier passes say how close this flight usually comes once its track agrees.
                effective_cpa = float(hist_cpa) if learned_probability > line_probability else xt_km
                if 180.0 <= eta_s <= 3600.0 and probability >= MIN_LINE_PROBABILITY and effective_cpa <= radius_km:
                    cpa_at = now + timedelta(seconds=eta_s)
                    candidates.append({
                        "callsign": cs or icao.upper(),
                        "aircraft_icao24": icao,
                        "aircraft_type": ac_type,
                        "predicted_cpa_at": cpa_at,
                        "window_start": cpa_at - timedelta(minutes=4),
                        "window_end": cpa_at + timedelta(minutes=4),
                        "prediction_horizon_s": round(eta_s, 1),
                        "predicted_closest_km": round(effective_cpa, 2),
                        "confidence": confidence_label(probability),
                        "pass_probability": round(probability, 2),
                        "stage": "inbound",
                        "source": "arrival",
                        "source_detail": f"Inbound regional track ({dist_obs_km:.0f} km out)",
                    })

    # v6.8 Route History Oracle curved-path projection & turn-away filter (ETA remains backbone!)
    try:
        from app.route_oracle.models import Next60AircraftInput

        oracle_inputs: list[Next60AircraftInput] = []
        for ac in live_traffic:
            if not getattr(ac, "has_position", False):
                continue
            cs_norm = normalize_flight_key(getattr(ac, "callsign", ""))
            ac_type = str(getattr(ac, "aircraft_type", "") or "").upper().strip()
            if not cs_norm or cs_norm in certain or not _matches_user_watch(ac_type, watched_prefixes):
                continue
            ac_lat, ac_lon = float(ac.latitude), float(ac.longitude)
            d_km = haversine(observer_lat, observer_lon, ac_lat, ac_lon)
            if not (15.0 <= d_km <= 420.0):
                continue
            # Asking about every aircraft took longer than the answer was waited for. One that is well
            # under way in another direction is not coming.
            heading = getattr(ac, "heading", None)
            if heading is not None and d_km > 60.0:
                gap = abs((float(heading) - bearing_deg(ac_lat, ac_lon, observer_lat, observer_lon) + 180.0) % 360.0 - 180.0)
                if gap > 75.0:
                    continue
            alt_m = getattr(ac, "altitude", None)
            if alt_m is None:
                alt_m = getattr(ac, "altitude_m", None)
            vr_mps = getattr(ac, "vertical_rate_mps", None)
            gs_kt = float(getattr(ac, "ground_speed", None) or getattr(ac, "ground_speed_kts", None) or 0.0)
            oracle_inputs.append(
                Next60AircraftInput(
                    callsign=cs_norm,
                    icao24=str(getattr(ac, "icao24", "") or "").lower(),
                    aircraft_type=ac_type,
                    latitude=ac_lat,
                    longitude=ac_lon,
                    altitude_ft=(float(alt_m) * 3.28084) if alt_m is not None else None,
                    ground_speed_kt=gs_kt if gs_kt > 0.0 else None,
                    track_deg=getattr(ac, "heading", None),
                    vertical_rate_fpm=(float(vr_mps) * 196.850394) if vr_mps is not None else None,
                    on_ground=gs_kt <= 45.0,
                )
            )

        if oracle_inputs:
            projs, _cadences = await route_oracle_client.project_next60(
                user_lat=observer_lat,
                user_lon=observer_lon,
                alert_radius_km=radius_km,
                now_utc=now.timestamp(),
                aircraft_list=oracle_inputs[:60],
                include_corridor_cadence=False,
            )
            suppressed_cs = {p.callsign for p in projs if p.suppressed_by_turn}
            if turned_away is not None:
                turned_away.update(suppressed_cs)
            if suppressed_cs:
                candidates = [c for c in candidates if c.get("callsign") not in suppressed_cs]
            existing_by_cs = {c["callsign"]: c for c in candidates if c.get("callsign")}
            for p in projs:
                if not p.will_cross_radius or (history is not None and history.already_flown(p.callsign)):
                    continue
                if p.callsign in existing_by_cs:
                    # Fuse historical curved-path ETA smoothly with live ETA candidate
                    cur = existing_by_cs[p.callsign]
                    fused_eta = round(0.65 * float(cur["prediction_horizon_s"]) + 0.35 * float(p.projected_eta_s), 1)
                    cpa_at = now + timedelta(seconds=fused_eta)
                    cur["prediction_horizon_s"] = fused_eta
                    cur["predicted_cpa_at"] = cpa_at
                    cur["window_start"] = cpa_at - timedelta(minutes=4)
                    cur["window_end"] = cpa_at + timedelta(minutes=4)
                    cur["predicted_closest_km"] = round(min(float(cur["predicted_closest_km"]), float(p.projected_cpa_km)), 2)
                    if p.hit_probability >= 0.75:
                        cur["confidence"] = "High"
                    cur["source_detail"] = f"{cur['source_detail']} · {p.detail}"
                elif 180.0 <= p.projected_eta_s <= 3600.0 and p.hit_probability >= 0.55:
                    cpa_at = now + timedelta(seconds=p.projected_eta_s)
                    candidates.append({
                        "callsign": p.callsign,
                        "aircraft_icao24": p.icao24,
                        "aircraft_type": p.aircraft_type,
                        "predicted_cpa_at": cpa_at,
                        "window_start": cpa_at - timedelta(minutes=4),
                        "window_end": cpa_at + timedelta(minutes=5),
                        "prediction_horizon_s": round(p.projected_eta_s, 1),
                        "predicted_closest_km": round(p.projected_cpa_km, 2),
                        "confidence": "High" if p.hit_probability >= 0.80 else "Medium",
                        "stage": "inbound",
                        "source": "route_oracle",
                        "source_detail": p.detail,
                    })
    except Exception:
        logger.debug("next60_route_oracle_projection_failed", exc_info=True)

    candidates.sort(key=lambda d: d["predicted_cpa_at"])
    return candidates


async def build_next60_engine_docs_for_location(
    *,
    ulat: float,
    ulon: float,
    radius: float,
    prefs: dict[str, Any],
    now: datetime,
) -> list[dict[str, Any]]:
    """Run the full v6.1 `/next60` departure + regional arrival + 28-day seasonal pattern engine for a location."""
    watched_base = set(prefs.get("custom_aircraft", []))
    disabled = set(prefs.get("disabled_types", []))
    for cat in prefs.get("selected_categories", []):
        watched_base.update(t for t in AIRCRAFT_CATEGORIES.get(cat, []) if t not in disabled)
    watched_prefixes = resolve_match_prefixes(watched_base)

    # Read current wind regime if cached in weather_visibility_v61
    active_wind = "CALM"
    try:
        from .weather_visibility_v61 import _CELL_CACHE

        cell_entry = _CELL_CACHE.get((round(ulat, 1), round(ulon, 1)))
        if cell_entry and cell_entry[1] is not None:
            snap = cell_entry[1]
            active_wind = wind_runway_regime(snap.wind_direction_deg, snap.wind_speed_kmh)
    except Exception:
        active_wind = "CALM"

    corridor_km = radius + max(2.5, radius * 0.20)
    cutoff_date = (now.date() - timedelta(days=min(PASS_LOOKBACK_DAYS, STANDARD_PASS_RETENTION_DAYS))).isoformat()
    passes = await asyncio.to_thread(
        _load_spatial_route_passes_sync,
        ulat,
        ulon,
        corridor_km,
        cutoff_date,
    )
    past_distances: dict[str, list[float]] = defaultdict(list)
    for p in passes:
        if p.get("callsign"):
            past_distances[str(p["callsign"])].append(float(p.get("closest_km") or 99.0))
    known_pass_map = {cs: float(statistics.median(kms)) for cs, kms in past_distances.items()}
    history = PassHistory(passes, now=now, radius_km=radius)
    turned_away: set[str] = set()

    seasonal_docs = build_seasonal_learned_docs(
        [p for p in passes if _matches_user_watch(str(p.get("aircraft_type") or ""), watched_prefixes)],
        now=now,
        active_wind_regime=active_wind,
        radius_km=radius,
    )
    dep_arr_docs = await build_departure_and_arrival_docs(
        observer_lat=ulat,
        observer_lon=ulon,
        radius_km=radius,
        now=now,
        known_pass_callsigns=known_pass_map,
        watched_prefixes=watched_prefixes,
        history=history,
        turned_away=turned_away,
    )

    merged: dict[str, dict[str, Any]] = {}
    for doc in seasonal_docs:
        merged[doc["callsign"]] = doc

    # Zero-cold-start historical corridor cadence from Route Oracle when local passes are sparse
    if len(seasonal_docs) < 6:
        try:
            _, oracle_cadences = await route_oracle_client.project_next60(
                user_lat=ulat,
                user_lon=ulon,
                alert_radius_km=radius,
                now_utc=now.timestamp(),
                aircraft_list=[],
                include_corridor_cadence=True,
                timeout_s=2.0,
            )
            for cad in oracle_cadences:
                if cad.callsign in merged:
                    continue
                cpa_at = now + timedelta(seconds=cad.expected_eta_s)
                merged[cad.callsign] = {
                    "callsign": cad.callsign,
                    "aircraft_icao24": "",
                    "aircraft_type": "",
                    "predicted_cpa_at": cpa_at,
                    "window_start": cpa_at - timedelta(minutes=6),
                    "window_end": cpa_at + timedelta(minutes=6),
                    "prediction_horizon_s": round(cad.expected_eta_s, 1),
                    "predicted_closest_km": round(cad.expected_cpa_km, 2),
                    "confidence": "Medium" if cad.sample_count >= 4 else "Low",
                    "stage": "scheduled",
                    "source": "route_oracle_cadence",
                    "source_detail": cad.detail,
                }
        except Exception:
            logger.debug("next60_oracle_cadence_failed", exc_info=True)

    waiting = [doc for doc in merged.values() if not history.already_flown(doc["callsign"])]
    regional = await _regional_live_aircraft(ulat, ulon, radius)
    in_region = {normalize_flight_key(getattr(ac, "callsign", "")) for ac in regional}
    elsewhere = [doc["callsign"] for doc in waiting if doc["callsign"] not in in_region]
    far, archive = await asyncio.gather(
        flight_positions.of(elsewhere),
        route_oracle_client.passes_near(
            elsewhere, user_lat=ulat, user_lon=ulon, radius_km=corridor_km, now_utc=now.timestamp()
        ),
    )
    unseen = [doc for doc in waiting if doc["callsign"] in elsewhere and doc["callsign"] not in far]
    seen = [doc for doc in waiting if doc["callsign"] in in_region or doc["callsign"] in far]
    merged = {doc["callsign"]: doc for doc in usual_time_docs(unseen, archive, now=now) if doc["callsign"] not in turned_away}
    for doc in reconcile_schedule_with_live(
        seen, [*regional, *far.values()], observer_lat=ulat, observer_lon=ulon, turned_away=turned_away
    ):
        merged[doc["callsign"]] = doc

    # Live departures/arrivals override static historical schedule for the same callsign
    for doc in dep_arr_docs:
        merged[doc["callsign"]] = doc
    out = list(merged.values())
    out.sort(key=lambda d: d["predicted_cpa_at"])
    return out[:24]


async def build_next60_engine_docs(user_id: int, now: datetime) -> list[dict[str, Any]]:
    """Run the full v6.1 `/next60` departure + regional arrival + 28-day seasonal pattern engine."""
    try:
        db = get_db()
        loc = await db["locations"].find_one(
            {"user_id": int(user_id)},
            {"latitude": 1, "longitude": 1, "radius_km": 1, "_id": 0},
        )
        if not loc or loc.get("latitude") is None or loc.get("longitude") is None:
            return []
        ulat = float(loc["latitude"])
        ulon = float(loc["longitude"])
        radius = float(loc.get("radius_km") or settings.default_radius_km)
        prefs = await db["preferences"].find_one({"user_id": int(user_id)}) or {}
    except Exception:
        return []
    return await build_next60_engine_docs_for_location(
        ulat=ulat,
        ulon=ulon,
        radius=radius,
        prefs=prefs,
        now=now,
    )
