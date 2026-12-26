"""Cached Open-Meteo upper-air contrail profile retrieval (v6.2 quota-optimized)."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.aircraft.providers import get_http_client
from app.config import settings
from app.storage_pressure import extras_paused
from .environment import PressureLayer, pressure_to_altitude_m
from .open_meteo_guard_v62 import (
    is_open_meteo_rate_limited,
    record_open_meteo_429,
    record_open_meteo_ok,
)

logger = logging.getLogger(__name__)

# v6.2: Fetch only the 6 contrail-relevant cruise levels (3 vars each = 18 vars
# instead of 65), coarsened to 0.5° (~55 km). One call brings the next 12 hours, and
# they are used for 6, or until they end when no new ones can be had.
CONTRAIL_LEVELS_HPA = (400, 300, 250, 225, 200, 150)
_FORECAST_HOURS = 12
_RENEW_S = 6 * 3600.0
_CELLS_IN_MEMORY = 600
_MAX_INFLIGHT = 12


@dataclass
class _Entry:
    expires_at: float
    hours: dict[int, list[PressureLayer]]  # by hours since 1970
    error: str | None = None

    def now(self) -> list[PressureLayer]:
        return self.hours.get(round(time.time() / 3600.0), [])


_CACHE: dict[tuple[float, float], _Entry] = {}
_INFLIGHT: dict[tuple[float, float], asyncio.Task] = {}


def _cell_key(latitude: float, longitude: float) -> tuple[float, float]:
    return (round(float(latitude) * 2) / 2, round(float(longitude) * 2) / 2)


def _num(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _at(hourly: dict[str, Any], key: str, idx: int) -> float | None:
    values = hourly.get(key) or []
    return _num(values[idx]) if idx < len(values) else None


async def _fetch(latitude: float, longitude: float) -> _Entry:
    if is_open_meteo_rate_limited(extra=True):
        return _Entry(time.monotonic() + 300.0, {}, "Open-Meteo upper-air rate-limit backoff")
    params = {
        "latitude": round(float(latitude), 2),
        "longitude": round(float(longitude), 2),
        "timezone": "UTC",
        "forecast_hours": _FORECAST_HOURS,
        "past_hours": 1,
        "hourly": ",".join(
            f"{name}_{p}hPa" for p in CONTRAIL_LEVELS_HPA for name in ("temperature", "relative_humidity", "geopotential_height")
        ),
    }
    try:
        client = await get_http_client()
        resp = await client.get(
            settings.open_meteo_forecast_url, params=params, timeout=min(10.0, float(settings.photography_http_timeout_seconds))
        )
        if resp.status_code == 429:
            backoff = record_open_meteo_429(resp.headers.get("Retry-After"))
            return _Entry(time.monotonic() + backoff, {}, "Open-Meteo upper-air HTTP 429")
        if resp.status_code != 200:
            return _Entry(time.monotonic() + 180.0, {}, f"Open-Meteo upper-air HTTP {resp.status_code}")
        record_open_meteo_ok(3 * len(CONTRAIL_LEVELS_HPA) / 10.0)
        hourly = resp.json().get("hourly") or {}
        hours: dict[int, list[PressureLayer]] = {}
        for idx, stamp in enumerate(hourly.get("time") or []):
            moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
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
            if any(x.temperature_c is not None or x.relative_humidity_pct is not None for x in layers):
                hours[round(moment.timestamp() / 3600.0)] = layers
        return _Entry(
            time.monotonic() + (_RENEW_S if hours else 300.0),
            hours,
            None if hours else "Upper-air model returned no usable pressure-level values",
        )
    except Exception as exc:
        logger.warning("upper_air_fetch_failed error=%s", type(exc).__name__)
        return _Entry(time.monotonic() + 180.0, {}, f"upper-air unavailable: {type(exc).__name__}")


def _renew(key: tuple[float, float]) -> asyncio.Task | None:
    """Fetch a cell in the background, once for everybody. What was known stays in use until better is there."""
    task = _INFLIGHT.get(key)
    loop = asyncio.get_running_loop()
    if task is not None and not task.done() and task.get_loop() is loop:
        return task
    if len(_INFLIGHT) >= _MAX_INFLIGHT:
        return None
    task = _INFLIGHT[key] = loop.create_task(_fetch(*key), name="upper-air")

    def _done(done: asyncio.Task) -> None:
        if _INFLIGHT.get(key) is done:
            del _INFLIGHT[key]
        if done.cancelled() or done.exception() is not None:
            return
        entry, before = done.result(), _CACHE.pop(key, None)
        if not entry.hours and before is not None:
            entry.hours = before.hours
        _CACHE[key] = entry
        while len(_CACHE) > _CELLS_IN_MEMORY:
            _CACHE.pop(next(iter(_CACHE)))

    task.add_done_callback(_done)
    return task


async def get_upper_air_profile(
    latitude: float,
    longitude: float,
    altitude_m: float | None = None,
) -> tuple[list[PressureLayer], str | None]:
    del altitude_m
    key = _cell_key(latitude, longitude)
    entry = _CACHE.get(key)
    if entry is None or entry.expires_at <= time.monotonic():
        task = _renew(key)
        if task is None:
            return (entry.now(), None) if entry is not None and entry.now() else ([], "Upper-air refresh busy")
        entry = await asyncio.shield(task)
    layers = list(entry.now())
    return layers, None if layers else entry.error


def get_cached_upper_air_layers(latitude: float, longitude: float) -> list[PressureLayer] | None:
    """Instant non-blocking lookup of already-warmed 0.5° upper-air cell."""
    entry = _CACHE.get(_cell_key(latitude, longitude))
    return list(entry.now()) or None if entry is not None else None


def prefetch_upper_air_cell(latitude: float, longitude: float) -> None:
    """Warm upper-air cell in background at region poll start. An extra: skipped when the server or the allowance is short."""
    entry = _CACHE.get(_cell_key(latitude, longitude))
    if entry is not None and entry.expires_at > time.monotonic():
        return
    if is_open_meteo_rate_limited(extra=True) or extras_paused():
        return
    try:
        _renew(_cell_key(latitude, longitude))
    except RuntimeError:  # no event loop
        return
