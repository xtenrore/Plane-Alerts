"""Plane Alerts v6.1 Real-Time Weather, METAR Cloud Bases & Directional Visibility %.

Strict UI & Alert Rule:
Weather, cloud visibility %, low-horizon, and low-light warnings NEVER block an
alert from firing. They render as concise inline notes directly underneath the
aircraft info line so the spotter immediately knows outdoor conditions.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from app.aircraft.providers import get_http_client
from app.config import settings
from .airport_repository import airport_repository
from .trajectory import ProjectedPoint, TrajectoryPrediction, bearing_deg

logger = logging.getLogger(__name__)

AVIATION_WEATHER_METAR_URL = "https://aviationweather.gov/api/data/metar"
METAR_USER_AGENT = "PlaneAlerts/6.1 (https://github.com/xtenrore/Plane-Alerts; spotting-weather)"

METAR_CACHE_TTL_S = 600.0    # 10 min per nearest ICAO airport
SKY_TTL_S = 900.0            # how long the picture of a 0.1° cell (~11 km) is used
SKY_TTL_NOTHING_S = 120.0
FORECAST_HOURS = 12          # asked for at once, so that one call serves a cell for hours
RENEW_FORECAST_S = 3 * 3600.0
LAST_KNOWN_S = 6 * 3600.0    # old clouds are better than none
_CELLS_IN_MEMORY = 1000
_SKY_VARIABLES = (
    "weather_code", "precipitation", "visibility", "cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",
    "wind_speed_10m", "wind_direction_10m",
)


@dataclass(slots=True)
class CloudLayerCeiling:
    cover_code: str      # FEW, SCT, BKN, OVC, VV
    base_ft_agl: float
    cover_fraction: float


@dataclass(slots=True)
class MetarObservation:
    station_icao: str
    raw_ob: str = ""
    wx_string: str = ""
    visibility_m: float | None = None
    wind_dir_deg: float | None = None
    wind_speed_kt: float | None = None
    wind_gust_kt: float | None = None
    temp_c: float | None = None
    dew_point_c: float | None = None
    clouds: list[CloudLayerCeiling] = field(default_factory=list)
    lowest_ceiling_ft: float | None = None


@dataclass(slots=True)
class CellSkySnapshot:
    weather_code: int | None = None
    precipitation_mm: float | None = None
    visibility_m: float | None = None
    cloud_cover_total_pct: float | None = None
    cloud_cover_low_pct: float | None = None
    cloud_cover_mid_pct: float | None = None
    cloud_cover_high_pct: float | None = None
    wind_speed_kmh: float | None = None
    wind_direction_deg: float | None = None
    metar: MetarObservation | None = None


@dataclass(slots=True)
class SpottingSkyAdvisory:
    visibility_probability_pct: int | None
    condition_label: str
    weather_note: str
    inline_notes: list[str] = field(default_factory=list)


_CELL_CACHE: dict[tuple[float, float], tuple[float, CellSkySnapshot]] = {}
_FORECASTS: dict[tuple[float, float], tuple[float, dict[int, CellSkySnapshot]]] = {}  # fetched at, sky by hour
_LOOKING: dict[tuple[float, float], asyncio.Task] = {}
_STATIONS: dict[tuple[float, float], str | None] = {}
_METAR_CACHE: dict[str, tuple[float, MetarObservation | None]] = {}

COVER_FRACTIONS = {
    "FEW": 0.18,
    "SCT": 0.42,
    "BKN": 0.75,
    "OVC": 0.96,
    "OVX": 0.98,
    "VV": 0.98,
}


def seed_cell_sky_cache(latitude: float, longitude: float, snap: CellSkySnapshot, ttl_s: float = 900.0) -> None:
    """Share a freshly fetched sky snapshot from conditions.py to avoid duplicate Open-Meteo calls."""
    _keep(_CELL_CACHE, _cell(latitude, longitude), (time.monotonic() + max(60.0, float(ttl_s)), snap))


def _cell(latitude: float, longitude: float) -> tuple[float, float]:
    return round(float(latitude), 1), round(float(longitude), 1)


def _keep(memory: dict, key: Any, value: Any) -> None:
    memory.pop(key, None)
    memory[key] = value
    while len(memory) > _CELLS_IN_MEMORY:
        memory.pop(next(iter(memory)))


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def nearest_metar_station_icao(lat: float, lon: float) -> str | None:
    """Find nearest airport with a 4-letter ICAO code from the local 86k-airport DB."""
    try:
        candidates = airport_repository.nearby_runway_airports(float(lat), float(lon), max_distance_km=65.0, limit=12)
        best: tuple[int, float, str] | None = None
        for ap in candidates:
            ident = str(ap.gps_code or ap.ident or "").strip().upper()
            if len(ident) != 4 or not ident.isalpha():
                continue
            ap_type = str(ap.airport_type or "")
            rank = 0 if "large" in ap_type else 1 if "medium" in ap_type else 2
            dlat = (float(ap.latitude_deg) - lat) * 111.32
            dlon = (float(ap.longitude_deg) - lon) * 111.32 * math.cos(math.radians(lat))
            dist = math.hypot(dlat, dlon)
            cand = (rank, dist, ident)
            if best is None or cand < best:
                best = cand
        return best[2] if best else None
    except Exception:
        return None


async def fetch_metar_observation(station_icao: str) -> MetarObservation | None:
    code = (station_icao or "").strip().upper()
    if len(code) != 4:
        return None
    now = time.monotonic()
    cached = _METAR_CACHE.get(code)
    if cached and cached[0] > now:
        return cached[1]

    obs: MetarObservation | None = None
    try:
        client = await get_http_client()
        resp = await client.get(
            AVIATION_WEATHER_METAR_URL, params={"ids": code, "format": "json"}, headers={"User-Agent": METAR_USER_AGENT}, timeout=4.5
        )
        if resp.status_code == 200:
            payload = resp.json()
            if isinstance(payload, list) and payload:
                item = payload[0]
                clouds: list[CloudLayerCeiling] = []
                lowest_ceil: float | None = None
                for cld in item.get("clouds") or []:
                    cover = str(cld.get("cover") or "").upper()
                    base = _num(cld.get("base"))
                    if cover in COVER_FRACTIONS and base is not None:
                        frac = COVER_FRACTIONS[cover]
                        clouds.append(CloudLayerCeiling(cover, base, frac))
                        if cover in {"BKN", "OVC", "VV"}:
                            lowest_ceil = base if lowest_ceil is None else min(lowest_ceil, base)
                vis_raw = item.get("visib")
                vis_m: float | None = None
                if isinstance(vis_raw, (int, float)):
                    vis_m = float(vis_raw) * 1609.34
                elif isinstance(vis_raw, str) and vis_raw.endswith("+"):
                    vis_m = 16000.0
                obs = MetarObservation(
                    station_icao=code,
                    raw_ob=str(item.get("rawOb") or ""),
                    wx_string=str(item.get("wxString") or ""),
                    visibility_m=vis_m,
                    wind_dir_deg=_num(item.get("wdir")),
                    wind_speed_kt=_num(item.get("wspd")),
                    wind_gust_kt=_num(item.get("wgst")),
                    temp_c=_num(item.get("temp")),
                    dew_point_c=_num(item.get("dewp")),
                    clouds=clouds,
                    lowest_ceiling_ft=lowest_ceil,
                )
    except Exception as exc:
        logger.debug("metar_fetch_failed station=%s error=%s", code, type(exc).__name__)

    _keep(_METAR_CACHE, code, (now + METAR_CACHE_TTL_S, obs))
    return obs


async def _fetch_sky_forecast(key: tuple[float, float]) -> dict[int, CellSkySnapshot] | None:
    """The sky over a cell for the next hours, by hours since 1970. None when Open-Meteo cannot be asked or does not answer."""
    from .open_meteo_guard_v62 import is_open_meteo_rate_limited, record_open_meteo_429, record_open_meteo_ok

    if is_open_meteo_rate_limited():
        return None
    try:
        client = await get_http_client()
        resp = await client.get(settings.open_meteo_forecast_url, params={
            "latitude": key[0], "longitude": key[1], "timezone": "UTC", "hourly": ",".join(_SKY_VARIABLES),
            "forecast_hours": FORECAST_HOURS, "past_hours": 1,
        }, timeout=min(6.0, float(settings.photography_http_timeout_seconds)))
        if resp.status_code == 429:
            record_open_meteo_429(resp.headers.get("Retry-After"))
            return None
        if resp.status_code != 200:
            return None
        record_open_meteo_ok()
        hourly = (resp.json() or {}).get("hourly") or {}
        hours: dict[int, CellSkySnapshot] = {}
        for i, stamp in enumerate(hourly.get("time") or []):
            moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
            code, *rest = (_num(values[i]) if i < len(values := hourly.get(name) or []) else None for name in _SKY_VARIABLES)
            if any(value is not None for value in rest):
                hours[round(moment.timestamp() / 3600.0)] = CellSkySnapshot(int(code) if code is not None else None, *rest)
        return hours or None
    except Exception as exc:
        logger.debug("cell_sky_forecast_failed error=%s", type(exc).__name__)
        return None


async def _look_at_the_sky(key: tuple[float, float], latitude: float, longitude: float) -> CellSkySnapshot:
    from .open_meteo_guard_v62 import fetch_fallback_weather

    now, hour = time.monotonic(), round(time.time() / 3600.0)
    fetched_at, hours = _FORECASTS.get(key, (-math.inf, {}))
    if now - fetched_at >= RENEW_FORECAST_S or hour not in hours:
        fresh = await _fetch_sky_forecast(key)
        if fresh is not None:
            hours = fresh
            _keep(_FORECASTS, key, (now, hours))
    if hour in hours:
        if key not in _STATIONS:
            _keep(_STATIONS, key, await asyncio.to_thread(nearest_metar_station_icao, latitude, longitude))
        station = _STATIONS[key]
        snap = replace(hours[hour], metar=await fetch_metar_observation(station) if station else None)
    else:
        fb = await fetch_fallback_weather(latitude, longitude)
        last = _CELL_CACHE.get(key)
        if not fb.get("sources_ok") and last is not None and now - last[0] < LAST_KNOWN_S:
            snap = last[1]
        else:
            metar = fb.get("metar")
            snap = CellSkySnapshot(
                *(fb.get(name) for name in (
                    "weather_code", "precipitation_mm", "visibility_m", "cloud_cover_pct", "cloud_cover_low_pct", "cloud_cover_mid_pct",
                    "cloud_cover_high_pct", "wind_speed_kmh", "wind_direction_deg",
                )),
                metar=metar if isinstance(metar, MetarObservation) else None,
            )
    known = snap.cloud_cover_total_pct is not None or snap.metar is not None
    _keep(_CELL_CACHE, key, (time.monotonic() + (SKY_TTL_S if known else SKY_TTL_NOTHING_S), snap))
    return snap


async def get_cell_sky_snapshot(latitude: float, longitude: float) -> CellSkySnapshot:
    """The sky over a 0.1° cell with the nearest METAR, looked up once for everybody who lives there."""
    key = _cell(latitude, longitude)
    cached = _CELL_CACHE.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    task = _LOOKING.get(key)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = _LOOKING[key] = asyncio.create_task(_look_at_the_sky(key, latitude, longitude), name="sky-look-up")
        task.add_done_callback(lambda done: _LOOKING.pop(key, None) if _LOOKING.get(key) is done else None)
    return await asyncio.shield(task)


def _anchor_clear_probability(
    *,
    aircraft_alt_ft: float,
    elevation_deg: float,
    sky: CellSkySnapshot,
) -> float:
    """Compute sightline clear-sky probability for one pass anchor point."""
    # Slant optical thickness factor: low sightlines traverse longer path through broken clouds
    sin_el = max(0.22, math.sin(math.radians(max(5.0, min(90.0, elevation_deg)))))
    slant_boost = min(1.45, 1.0 / (sin_el ** 0.35))

    if sky.metar and sky.metar.clouds:
        # Use observed METAR cloud bases vs aircraft altitude!
        p_clear = 1.0
        for layer in sky.metar.clouds:
            if aircraft_alt_ft <= layer.base_ft_agl + 250.0:
                # Aircraft is flying BELOW this cloud deck -> cloud does not block sightline!
                continue
            eff_cov = min(0.98, layer.cover_fraction * slant_boost)
            p_clear *= (1.0 - eff_cov)
        return max(0.02, min(0.99, p_clear))

    # Open-Meteo low (<6,500 ft), mid (6,500–20,000 ft), high (>20,000 ft thin cirrus)
    low = (sky.cloud_cover_low_pct if sky.cloud_cover_low_pct is not None else (sky.cloud_cover_total_pct or 0.0) * 0.6) / 100.0
    mid = (sky.cloud_cover_mid_pct or 0.0) / 100.0
    high = (sky.cloud_cover_high_pct or 0.0) / 100.0

    p_clear = 1.0
    if aircraft_alt_ft > 3000.0:
        f_low = min(1.0, max(0.2, (aircraft_alt_ft - 1500.0) / 5000.0))
        p_clear *= (1.0 - min(0.97, low * f_low * slant_boost))
    if aircraft_alt_ft > 7500.0:
        f_mid = min(1.0, max(0.2, (aircraft_alt_ft - 6500.0) / 12000.0))
        p_clear *= (1.0 - min(0.95, mid * f_mid * slant_boost))
    if aircraft_alt_ft > 22000.0:
        # High cirrus is semi-transparent; aircraft are often still visible through thin cirrus
        p_clear *= (1.0 - min(0.65, high * 0.45 * slant_boost))
    return max(0.02, min(0.99, p_clear))


def _resolve_reference_elevation_m(
    *,
    observer_lat: float,
    observer_lon: float,
    sky: CellSkySnapshot,
    observer_elevation_m: float | None,
) -> float:
    """Resolve observer/station elevation (m MSL) so MSL altitudes convert to AGL."""
    explicit = _num(observer_elevation_m)
    if explicit is not None:
        return explicit
    try:
        station = str(sky.metar.station_icao or "").strip().upper() if sky.metar else ""
        if station:
            ref = airport_repository.by_code(station)
            if ref is not None and math.isfinite(float(ref.elevation_m)):
                return float(ref.elevation_m)
        nearest = airport_repository.nearest(float(observer_lat), float(observer_lon), max_distance_km=50.0)
        if nearest is not None and math.isfinite(float(nearest.elevation_m)):
            return float(nearest.elevation_m)
    except Exception:
        pass
    return 0.0


def evaluate_spotting_sky_advisory(
    *,
    sky: CellSkySnapshot | None,
    aircraft_altitude_m: float | None,
    prediction: TrajectoryPrediction | None,
    observer_lat: float,
    observer_lon: float,
    observer_elevation_m: float | None = None,
    low_light_advisory: str = "",
    low_horizon_advisory: str = "",
) -> SpottingSkyAdvisory:
    """Compute directional visibility % and concise non-blocking inline notes."""
    notes: list[str] = []
    if sky is None:
        if low_horizon_advisory:
            notes.append(low_horizon_advisory)
        if low_light_advisory:
            notes.append(low_light_advisory)
        return SpottingSkyAdvisory(None, "Unknown", "", notes)

    ref_elev_m = _resolve_reference_elevation_m(
        observer_lat=observer_lat,
        observer_lon=observer_lon,
        sky=sky,
        observer_elevation_m=observer_elevation_m,
    )
    resolved_alt_m = float(aircraft_altitude_m) if aircraft_altitude_m is not None else None
    if resolved_alt_m is None and prediction and prediction.path:
        cpa_pt = min(prediction.path, key=lambda p: p.horizontal_km)
        if cpa_pt.altitude_m is not None:
            resolved_alt_m = float(cpa_pt.altitude_m)
        else:
            for pt in prediction.path:
                if pt.altitude_m is not None:
                    resolved_alt_m = float(pt.altitude_m)
                    break
    alt_m = resolved_alt_m if resolved_alt_m is not None else 9000.0
    agl_m = alt_m - ref_elev_m
    agl_ft = agl_m * 3.28084
    wcode = sky.weather_code
    wx_str = (sky.metar.wx_string.upper() if sky.metar and sky.metar.wx_string else "")
    vis_m = sky.metar.visibility_m if (sky.metar and sky.metar.visibility_m is not None) else sky.visibility_m
    precip = float(sky.precipitation_mm or 0.0)

    is_thunder = (wcode in {95, 96, 99}) or ("TS" in wx_str)
    is_rain = (
        (wcode in {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82})
        or precip >= 0.25
        or any(tok in wx_str for tok in ("RA", "DZ", "SH"))
    )
    is_snow = (wcode in {71, 73, 75, 77, 85, 86}) or ("SN" in wx_str)
    is_fog = (wcode in {45, 48}) or (vis_m is not None and vis_m < 1200.0) or ("FG" in wx_str)

    # Sample up to 3 in-radius pass anchors (entry, CPA, exit) instead of the
    # full-horizon path[-1] 150 km away at low elevation angle.
    anchor_probs: list[float] = []
    if prediction and prediction.path:
        path = prediction.path
        cpa_pt = min(path, key=lambda p: p.horizontal_km)
        pass_cap_km = max(cpa_pt.horizontal_km + 5.0, 25.0)
        in_pass = [p for p in path if p.horizontal_km <= pass_cap_km]
        if len(in_pass) >= 2:
            anchors: list[ProjectedPoint] = [in_pass[0], cpa_pt, in_pass[-1]]
        else:
            anchors = [cpa_pt]
        seen_t: set[int] = set()
        for pt in anchors:
            t_bucket = int(round(pt.seconds))
            if t_bucket in seen_t:
                continue
            seen_t.add(t_bucket)
            pt_alt_m = float(pt.altitude_m) if pt.altitude_m is not None else alt_m
            pt_agl_m = pt_alt_m - ref_elev_m
            pt_agl_ft = pt_agl_m * 3.28084
            elev_deg = math.degrees(math.atan2(max(0.05, pt_agl_m / 1000.0), max(0.1, pt.horizontal_km)))
            anchor_probs.append(
                _anchor_clear_probability(aircraft_alt_ft=pt_agl_ft, elevation_deg=elev_deg, sky=sky)
            )
    else:
        anchor_probs.append(_anchor_clear_probability(aircraft_alt_ft=agl_ft, elevation_deg=30.0, sky=sky))

    # Pass visibility probability with spatial cloud-field correlation damper
    mean_p = sum(anchor_probs) / len(anchor_probs)
    max_p = max(anchor_probs)
    vis_prob = 0.65 * max_p + 0.35 * mean_p
    if is_fog:
        vis_prob = min(vis_prob, 0.05)
    elif is_thunder or is_rain or is_snow:
        vis_prob *= 0.35
    elif vis_m is not None and vis_m < 4000.0:
        vis_prob *= 0.65

    vis_pct: int | None = None
    has_sky_data = (
        sky.cloud_cover_total_pct is not None
        or sky.cloud_cover_low_pct is not None
        or (sky.metar is not None)
        or wcode is not None
    )
    if has_sky_data:
        vis_pct = int(round(max(2.0, min(99.0, vis_prob * 100.0))))

    weather_note = ""
    condition_label = "Clear"
    lowest_ceil = sky.metar.lowest_ceiling_ft if sky.metar else None
    raw_total_cloud = sky.cloud_cover_total_pct
    if raw_total_cloud is None and sky.metar and sky.metar.clouds:
        raw_total_cloud = max(c.cover_fraction for c in sky.metar.clouds) * 100.0
    total_cloud = float(raw_total_cloud) if raw_total_cloud is not None else 0.0

    if is_thunder:
        condition_label = "Thunderstorm"
        weather_note = f"⛈ Thunderstorm — unsafe/poor conditions; stay inside (visibility ~{vis_pct or 10}%)"
    elif is_rain:
        condition_label = "Rain"
        weather_note = f"🌧 Rain — advise against going out to spot (visibility ~{vis_pct or 15}%)"
    elif is_snow:
        condition_label = "Snow"
        weather_note = f"🌨 Snow — poor outdoor spotting visibility (~{vis_pct or 15}%)"
    elif is_fog:
        condition_label = "Fog"
        weather_note = f"🌫 Fog — plane won't be visible from the ground (~{vis_pct or 5}%)"
    elif lowest_ceil is not None and agl_ft <= lowest_ceil - 300.0 and total_cloud >= 75.0:
        condition_label = "Below Ceiling"
        weather_note = f"☁️ Overcast deck at {int(lowest_ceil):,} ft — plane is flying below clouds (~{vis_pct}% visible)"
    elif vis_pct is not None and vis_pct <= 28:
        condition_label = "Overcast"
        weather_note = f"☁️ Overcast — plane most likely won't be visible through clouds (~{vis_pct}% chance)"
    elif vis_pct is not None and vis_pct <= 72:
        condition_label = "Partly Cloudy"
        weather_note = f"⛅ Partly cloudy along flight path — plane may or may not be visible (~{vis_pct}% chance)"
    elif vis_pct is not None and total_cloud >= 25.0:
        condition_label = "Mostly Clear"
        weather_note = f"🌤 Mostly clear along flight path (~{vis_pct}% visibility chance)"

    if weather_note:
        notes.append(weather_note)
    if low_horizon_advisory:
        notes.append(low_horizon_advisory)
    if low_light_advisory:
        notes.append(low_light_advisory)

    return SpottingSkyAdvisory(
        visibility_probability_pct=vis_pct,
        condition_label=condition_label,
        weather_note=weather_note,
        inline_notes=notes,
    )
