"""Cached Open-Meteo upper-air contrail profile retrieval (v6.2 quota-optimized)."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import settings
from .environment import PressureLayer, pressure_to_altitude_m
from .open_meteo_guard_v62 import (
    is_open_meteo_rate_limited,
    record_open_meteo_429,
    record_open_meteo_ok,
)

logger = logging.getLogger(__name__)

# v6.2: Fetch only the 6 contrail-relevant cruise levels (3 vars each = 18 vars
# instead of 65), coarsened to 0.5° (~55 km) and cached 1 hour to cut Open-Meteo
# weighted API call quota by >80%.
CONTRAIL_LEVELS_HPA = (400, 300, 250, 225, 200, 150)


@dataclass
class _Entry:
    expires_at: float
    layers: list[PressureLayer]
    error: str | None = None


_CACHE: dict[tuple[float, float], _Entry] = {}
_LOCK = asyncio.Lock()
_INFLIGHT: dict[tuple[float, float], asyncio.Task] = {}


def _cell_key(latitude: float, longitude: float) -> tuple[float, float]:
    return (round(float(latitude) * 2) / 2, round(float(longitude) * 2) / 2)


def _num(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _nearest_time_index(times: list[str]) -> int:
    if not times:
        return 0
    now = datetime.now(timezone.utc)
    best = (10**30, 0)
    for i, s in enumerate(times):
        try:
            d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
            d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            diff = abs((d - now).total_seconds())
            if diff < best[0]:
                best = (diff, i)
        except Exception:
            pass
    return best[1]


def _at(hourly: dict[str, Any], key: str, idx: int) -> float | None:
    values = hourly.get(key) or []
    return _num(values[idx]) if idx < len(values) else None


async def _fetch(latitude: float, longitude: float) -> _Entry:
    if is_open_meteo_rate_limited():
        return _Entry(time.monotonic() + 300.0, [], "Open-Meteo upper-air rate-limit backoff")
    variables: list[str] = []
    for p in CONTRAIL_LEVELS_HPA:
        variables += [
            f"temperature_{p}hPa",
            f"relative_humidity_{p}hPa",
            f"geopotential_height_{p}hPa",
        ]
    params = {
        "latitude": round(float(latitude), 2),
        "longitude": round(float(longitude), 2),
        "timezone": "UTC",
        "forecast_hours": 2,
        "past_hours": 0,
        "hourly": ",".join(variables),
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(min(10.0, float(settings.photography_http_timeout_seconds)))
        ) as client:
            resp = await client.get(settings.open_meteo_forecast_url, params=params)
        if resp.status_code == 429:
            backoff = record_open_meteo_429(resp.headers.get("Retry-After"))
            return _Entry(time.monotonic() + backoff, [], "Open-Meteo upper-air HTTP 429")
        if resp.status_code != 200:
            return _Entry(time.monotonic() + 180.0, [], f"Open-Meteo upper-air HTTP {resp.status_code}")
        record_open_meteo_ok()
        hourly = resp.json().get("hourly") or {}
        idx = _nearest_time_index(hourly.get("time") or [])
        layers: list[PressureLayer] = []
        for p in CONTRAIL_LEVELS_HPA:
            gh = _at(hourly, f"geopotential_height_{p}hPa", idx)
            layers.append(
                PressureLayer(
                    float(p),
                    gh if gh is not None else pressure_to_altitude_m(p),
                    _at(hourly, f"temperature_{p}hPa", idx),
                    _at(hourly, f"relative_humidity_{p}hPa", idx),
                    None,
                    None,
                    gh,
                )
            )
        good = sum(1 for x in layers if x.temperature_c is not None or x.relative_humidity_pct is not None)
        return _Entry(
            time.monotonic() + (3600.0 if good else 300.0),
            layers,
            None if good else "Upper-air model returned no usable pressure-level values",
        )
    except Exception as exc:
        logger.warning("upper_air_fetch_failed error=%s", type(exc).__name__)
        return _Entry(time.monotonic() + 180.0, [], f"upper-air unavailable: {type(exc).__name__}")


async def get_upper_air_profile(
    latitude: float,
    longitude: float,
    altitude_m: float | None = None,
) -> tuple[list[PressureLayer], str | None]:
    del altitude_m
    key = _cell_key(latitude, longitude)
    now = time.monotonic()
    async with _LOCK:
        cached = _CACHE.get(key)
        if cached and cached.expires_at > now:
            return list(cached.layers), cached.error
        if is_open_meteo_rate_limited():
            if cached and cached.layers:
                return list(cached.layers), None
            return [], "Open-Meteo upper-air rate-limit backoff"
        task = _INFLIGHT.get(key)
        if task is None:
            if len(_INFLIGHT) >= 12:
                return [], "Upper-air refresh busy"
            task = asyncio.create_task(_fetch(key[0], key[1]))
            _INFLIGHT[key] = task

            def completed(done: asyncio.Task) -> None:
                _INFLIGHT.pop(key, None)
                if not done.cancelled() and done.exception() is None:
                    _CACHE[key] = done.result()
                    while len(_CACHE) > 256:
                        _CACHE.pop(next(iter(_CACHE)))

            task.add_done_callback(completed)
    entry = await asyncio.shield(task)
    async with _LOCK:
        _CACHE[key] = entry
        if _INFLIGHT.get(key) is task:
            _INFLIGHT.pop(key, None)
        while len(_CACHE) > 256:
            _CACHE.pop(next(iter(_CACHE)))
    return list(entry.layers), entry.error


def get_cached_upper_air_layers(latitude: float, longitude: float) -> list[PressureLayer] | None:
    """Instant non-blocking lookup of already-warmed 0.5° upper-air cell."""
    key = _cell_key(latitude, longitude)
    cached = _CACHE.get(key)
    if cached and cached.expires_at > time.monotonic() and cached.layers:
        return list(cached.layers)
    return None


def prefetch_upper_air_cell(latitude: float, longitude: float) -> None:
    """Warm upper-air cell in background at region poll start (skipped during 429 backoff)."""
    if is_open_meteo_rate_limited():
        return
    key = _cell_key(latitude, longitude)
    cached = _CACHE.get(key)
    if cached and cached.expires_at > time.monotonic():
        return
    if key in _INFLIGHT or len(_INFLIGHT) >= 12:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_fetch(key[0], key[1]))
    _INFLIGHT[key] = task

    def _done(done: asyncio.Task) -> None:
        _INFLIGHT.pop(key, None)
        if not done.cancelled() and done.exception() is None:
            _CACHE[key] = done.result()
            while len(_CACHE) > 256:
                _CACHE.pop(next(iter(_CACHE)))

    task.add_done_callback(_done)
