"""Plane Alerts v6.2 Open-Meteo 429 Circuit Breaker & Keyless Weather Fallback.

Eliminates `weather HTTP 429` outages on shared cloud egress IPs (such as Railway):
1. Process-wide Open-Meteo 429 backoff guard so any rate-limit response immediately
   pauses redundant Open-Meteo calls across weather, sky visibility, upper-air, and
   elevation modules instead of hammering the endpoint every 30–60s.
2. One daily allowance for everything this server asks Open-Meteo. 10,000 calls a day
   are free. Answers are kept per map cell for hours, and when the allowance runs
   low, extras such as contrails and terrain profiles stop first.
3. Keyless, zero-secret meteorological fallback combining:
   - **MET Norway** (`api.met.no/weatherapi/locationforecast/2.0/compact`):
     global temperature, relative humidity, dew point, cloud layers, wind, gusts,
     pressure, and precipitation.
   - **NOAA AviationWeather.gov METAR**: observed horizontal visibility, cloud
     ceilings, temperature/dew point, and wind at the nearest airport.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

from app.aircraft.providers import get_http_client

logger = logging.getLogger(__name__)

MET_NO_COMPACT_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
MET_NO_USER_AGENT = "PlaneAlerts/6.6 (+https://github.com/xtenrore/Plane-Alerts)"

DEFAULT_429_BACKOFF_S = 300.0
MAX_429_BACKOFF_S = 1800.0
FALLBACK_CELL_TTL_S = 900.0
_CELLS_IN_MEMORY = 1000

CALLS_A_DAY = 9_000.0  # a tenth below the limit, because some calls count as more than one
_SAVED_UP = 600.0  # what can be used at once, for example after a restart
_KEPT_FROM_EXTRAS = 0.4

_calls_left: float = _SAVED_UP
_calls_at: float = -math.inf
_rate_limit_until_mono: float = 0.0
_consecutive_429s: int = 0
_fallback_cache: dict[tuple[float, float], tuple[float, dict[str, Any]]] = {}
_fallback_inflight: dict[tuple[float, float], asyncio.Task] = {}


def _allowance() -> float:
    global _calls_left, _calls_at
    now = time.monotonic()
    _calls_left = min(_SAVED_UP, _calls_left + max(0.0, now - _calls_at) * CALLS_A_DAY / 86400.0)
    _calls_at = now
    return _calls_left


def is_open_meteo_rate_limited(now_mono: float | None = None, *, extra: bool = False) -> bool:
    """Whether Open-Meteo must not be asked now: it refused, or the calls of the day are used up.

    ``extra`` is for what an alert can do without. That stops earlier, so that the rest goes on.
    """
    now = time.monotonic() if now_mono is None else float(now_mono)
    return now < _rate_limit_until_mono or _allowance() < 1.0 + (_SAVED_UP * _KEPT_FROM_EXTRAS if extra else 0.0)


def open_meteo_backoff_remaining_s(now_mono: float | None = None) -> float:
    now = time.monotonic() if now_mono is None else float(now_mono)
    return max(0.0, _rate_limit_until_mono - now)


def record_open_meteo_429(retry_after_header: str | None = None) -> float:
    """Trip shared Open-Meteo cooldown with exponential backoff (respecting Retry-After)."""
    global _rate_limit_until_mono, _consecutive_429s, _calls_left
    _calls_left = _allowance() - 1.0
    _consecutive_429s = min(6, _consecutive_429s + 1)
    backoff = min(MAX_429_BACKOFF_S, DEFAULT_429_BACKOFF_S * (2 ** (_consecutive_429s - 1)))
    if retry_after_header:
        try:
            parsed = float(str(retry_after_header).strip())
            if parsed > 0:
                backoff = max(backoff, min(MAX_429_BACKOFF_S, parsed))
        except ValueError:
            pass
    _rate_limit_until_mono = max(_rate_limit_until_mono, time.monotonic() + backoff)
    logger.warning(
        "open_meteo_rate_limited_backoff backoff_s=%.0f consecutive=%d",
        backoff,
        _consecutive_429s,
    )
    return backoff


def record_open_meteo_ok(calls: float = 1.0) -> None:
    """An answer came. More than ten variables count as more than one call: 18 as 1.8."""
    global _rate_limit_until_mono, _consecutive_429s, _calls_left
    _calls_left = _allowance() - calls
    _consecutive_429s = 0
    _rate_limit_until_mono = 0.0


def reset_open_meteo_guard_for_tests() -> None:
    global _rate_limit_until_mono, _consecutive_429s, _calls_left
    _calls_left = _SAVED_UP
    _rate_limit_until_mono = 0.0
    _consecutive_429s = 0
    _fallback_cache.clear()


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def _rh_from_temp_dewpoint(temp_c: float | None, dew_c: float | None) -> float | None:
    if temp_c is None or dew_c is None:
        return None
    try:
        num = math.exp((17.625 * dew_c) / (243.04 + dew_c))
        den = math.exp((17.625 * temp_c) / (243.04 + temp_c))
        return round(max(0.0, min(100.0, 100.0 * (num / den))), 1)
    except Exception:
        return None


def _dewpoint_from_temp_rh(temp_c: float | None, rh_pct: float | None) -> float | None:
    if temp_c is None or rh_pct is None or rh_pct <= 0:
        return None
    try:
        gamma = math.log(max(0.01, rh_pct / 100.0)) + (17.625 * temp_c) / (243.04 + temp_c)
        return round((243.04 * gamma) / (17.625 - gamma), 1)
    except Exception:
        return None


def _wmo_code_from_met_symbol(symbol_code: str, precip_mm: float | None) -> int | None:
    s = (symbol_code or "").lower()
    if "thunder" in s:
        return 95
    if "fog" in s:
        return 45
    if "snow" in s or "sleet" in s:
        return 73
    if "rain" in s or "drizzle" in s or (precip_mm is not None and precip_mm >= 0.25):
        return 61
    if "cloudy" in s:
        return 3
    if "partlycloudy" in s:
        return 2
    if "fair" in s or "clearsky" in s:
        return 0
    return None


async def fetch_fallback_weather(latitude: float, longitude: float) -> dict[str, Any]:
    """Fetch keyless global weather from MET Norway + nearest NOAA METAR station (single-flight)."""
    key = (round(float(latitude), 1), round(float(longitude), 1))
    cached = _fallback_cache.get(key)
    if cached and cached[0] > time.monotonic():
        return dict(cached[1])
    task = _fallback_inflight.get(key)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = _fallback_inflight[key] = asyncio.create_task(_fetch_fallback_weather_uncached(key, latitude, longitude))
        task.add_done_callback(lambda done: _fallback_inflight.pop(key, None) if _fallback_inflight.get(key) is done else None)
    # Everybody waits for the same task. One who gives up does not take the answer away from the others.
    try:
        return dict(await asyncio.shield(task))
    except asyncio.CancelledError:
        raise
    except Exception:
        return {"sources_ok": []}


async def _fetch_fallback_weather_uncached(
    key: tuple[float, float], latitude: float, longitude: float
) -> dict[str, Any]:

    from app.intelligence.weather_visibility_v61 import (
        fetch_metar_observation,
        nearest_metar_station_icao,
    )

    station = await asyncio.to_thread(nearest_metar_station_icao, latitude, longitude)

    async def _get_met_no() -> dict[str, Any] | None:
        try:
            client = await get_http_client()
            resp = await client.get(
                MET_NO_COMPACT_URL,
                params={"lat": f"{key[0]:.4f}", "lon": f"{key[1]:.4f}"},
                headers={"User-Agent": MET_NO_USER_AGENT},
                timeout=6.0,
            )
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            logger.debug("met_no_fallback_failed error=%s", type(exc).__name__)
        return None

    met_no_raw, metar_obs = await asyncio.gather(
        _get_met_no(),
        fetch_metar_observation(station) if station else asyncio.sleep(0, result=None),
        return_exceptions=True,
    )
    if isinstance(met_no_raw, Exception):
        met_no_raw = None
    if isinstance(metar_obs, Exception):
        metar_obs = None

    out: dict[str, Any] = {
        "sources_ok": [],
        "timestamp": "",
        "temperature_c": None,
        "apparent_temperature_c": None,
        "relative_humidity_pct": None,
        "dew_point_c": None,
        "precipitation_mm": None,
        "cloud_cover_pct": None,
        "cloud_cover_low_pct": None,
        "cloud_cover_mid_pct": None,
        "cloud_cover_high_pct": None,
        "visibility_m": None,
        "wind_speed_kmh": None,
        "wind_direction_deg": None,
        "wind_gusts_kmh": None,
        "surface_pressure_hpa": None,
        "weather_code": None,
        "metar": metar_obs,
    }

    if isinstance(met_no_raw, dict):
        ts_list = ((met_no_raw.get("properties") or {}).get("timeseries") or [])
        if ts_list:
            first = ts_list[0]
            out["timestamp"] = str(first.get("time") or "")
            data = first.get("data") or {}
            inst = ((data.get("instant") or {}).get("details") or {})
            next1 = (data.get("next_1_hours") or data.get("next_6_hours") or {})
            next_details = next1.get("details") or {}
            sym = str((next1.get("summary") or {}).get("symbol_code") or "")

            temp = _num(inst.get("air_temperature"))
            rh = _num(inst.get("relative_humidity"))
            dew = _num(inst.get("dew_point_temperature"))
            if dew is None:
                dew = _dewpoint_from_temp_rh(temp, rh)
            w_ms = _num(inst.get("wind_speed"))
            g_ms = _num(inst.get("wind_speed_of_gust"))
            precip = _num(next_details.get("precipitation_amount"))

            out["temperature_c"] = temp
            out["relative_humidity_pct"] = rh
            out["dew_point_c"] = dew
            out["cloud_cover_pct"] = _num(inst.get("cloud_area_fraction"))
            out["cloud_cover_low_pct"] = _num(inst.get("cloud_area_fraction_low"))
            out["cloud_cover_mid_pct"] = _num(inst.get("cloud_area_fraction_medium"))
            out["cloud_cover_high_pct"] = _num(inst.get("cloud_area_fraction_high"))
            out["wind_speed_kmh"] = round(w_ms * 3.6, 1) if w_ms is not None else None
            out["wind_gusts_kmh"] = round(g_ms * 3.6, 1) if g_ms is not None else None
            out["wind_direction_deg"] = _num(inst.get("wind_from_direction"))
            out["surface_pressure_hpa"] = _num(inst.get("air_pressure_at_sea_level"))
            out["precipitation_mm"] = precip
            out["weather_code"] = _wmo_code_from_met_symbol(sym, precip)
            out["sources_ok"].append("MET Norway")

    if metar_obs is not None:
        if out["visibility_m"] is None and metar_obs.visibility_m is not None:
            out["visibility_m"] = round(float(metar_obs.visibility_m), 0)
        if out["temperature_c"] is None and getattr(metar_obs, "temp_c", None) is not None:
            out["temperature_c"] = metar_obs.temp_c
        if out["dew_point_c"] is None and getattr(metar_obs, "dew_point_c", None) is not None:
            out["dew_point_c"] = metar_obs.dew_point_c
        if out["relative_humidity_pct"] is None:
            out["relative_humidity_pct"] = _rh_from_temp_dewpoint(out["temperature_c"], out["dew_point_c"])
        if out["wind_speed_kmh"] is None and metar_obs.wind_speed_kt is not None:
            out["wind_speed_kmh"] = round(float(metar_obs.wind_speed_kt) * 1.852, 1)
        if out["wind_gusts_kmh"] is None and getattr(metar_obs, "wind_gust_kt", None) is not None:
            out["wind_gusts_kmh"] = round(float(metar_obs.wind_gust_kt) * 1.852, 1)
        if out["wind_direction_deg"] is None and metar_obs.wind_dir_deg is not None:
            out["wind_direction_deg"] = metar_obs.wind_dir_deg
        if out["cloud_cover_pct"] is None and metar_obs.clouds:
            max_frac = max(c.cover_fraction for c in metar_obs.clouds)
            out["cloud_cover_pct"] = round(max_frac * 100.0, 0)
        out["sources_ok"].append(f"METAR ({metar_obs.station_icao})")

    ttl = FALLBACK_CELL_TTL_S if out["sources_ok"] else 60.0
    _fallback_cache.pop(key, None)
    _fallback_cache[key] = (time.monotonic() + ttl, dict(out))
    while len(_fallback_cache) > _CELLS_IN_MEMORY:
        _fallback_cache.pop(next(iter(_fallback_cache)))
    return out
