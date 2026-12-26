"""Optional observer-elevation enrichment for Plane Alerts v5.1.

Elevation is fetched outside the alert-critical path using the same free
Open-Meteo provider already used for photographic conditions. Failure is benign:
3D proximity automatically falls back to conservative/horizontal geometry.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from app.aircraft.providers import get_http_client
from app.config import settings
from app.database import locations_col
from app.intelligence.proximity3d_v51 import OBSERVER_ELEVATION_MAX_M, OBSERVER_ELEVATION_MIN_M


def _valid(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if not OBSERVER_ELEVATION_MIN_M <= number <= OBSERVER_ELEVATION_MAX_M:
        return None
    return number


async def resolve_observer_elevation(user_id: int, latitude: float, longitude: float) -> float | None:
    """Best-effort terrain elevation lookup and persistence.

    This function is intended for the bounded optional-work queue. It must never
    be awaited by the physical prediction path. The write is bound to the exact
    coordinates that initiated the lookup so a late result cannot overwrite a
    user's newer location.
    """
    from app.intelligence.open_meteo_guard_v62 import (
        is_open_meteo_rate_limited,
        record_open_meteo_429,
        record_open_meteo_ok,
    )

    if is_open_meteo_rate_limited():
        return None
    timeout_s = max(0.5, min(3.0, float(settings.photography_http_timeout_seconds)))
    expected_lat = float(latitude)
    expected_lon = float(longitude)
    params = {
        "latitude": expected_lat,
        "longitude": expected_lon,
        "timezone": "UTC",
        "current": "temperature_2m",
        "forecast_days": 1,
    }
    try:
        client = await get_http_client()
        response = await client.get(settings.open_meteo_forecast_url, params=params, timeout=timeout_s)
        if response.status_code == 429:
            record_open_meteo_429(response.headers.get("Retry-After"))
            return None
        if response.status_code != 200:
            return None
        record_open_meteo_ok()
        elevation = _valid((response.json() or {}).get("elevation"))
        if elevation is None:
            return None
        if int(user_id) < 0:
            from app.v7.live_bridge import persist_v7_observer_elevation

            if not persist_v7_observer_elevation(
                int(user_id),
                expected_lat,
                expected_lon,
                elevation,
            ):
                return None
            return elevation
        result = await locations_col().update_one(
            {
                "user_id": int(user_id),
                "latitude": expected_lat,
                "longitude": expected_lon,
            },
            {"$set": {
                "elevation_m": elevation,
                "elevation_source": "open-meteo-terrain",
                "elevation_updated_at": datetime.now(timezone.utc),
            }},
        )
        # Motor returns UpdateResult. Some lightweight test doubles return None;
        # only an explicit zero match proves the user moved before persistence.
        matched = getattr(result, "matched_count", None)
        if matched is not None and int(matched or 0) <= 0:
            return None
        from app.storage_runtime_v48 import storage_runtime

        storage_runtime.invalidate_user_config(int(user_id))
        return elevation
    except Exception:
        return None
