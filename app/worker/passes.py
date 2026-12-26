"""What else a new picture is good for: remembering who flew where, and warming up what the next alerts need."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.intelligence.route_history import route_history_service
from app.storage_pressure import extras_paused
from app.worker.areas import Area

logger = logging.getLogger(__name__)

_WARM_AGAIN_S = 1800.0

_waiting: dict[str, tuple[list[tuple[float, float, float]], list[Any], float]] = {}
_writer: asyncio.Task | None = None
_warmed: dict[tuple[float, float], float] = {}


async def remember_passes(area: Area, aircraft: list[Any], now: float) -> None:
    """Everything here is extra: it waits while the server is short of time, memory or room, and a failure is only logged."""
    if extras_paused():
        return
    failed = 0
    for ac in aircraft:
        try:
            await route_history_service.observe(ac, now=now)
        except Exception:
            failed += 1
    if failed:
        logger.warning("flight_route_observation_failures count=%d", failed)
    try:
        _warm_up(area)
        record_passes(area, aircraft, now)
    except Exception:
        logger.warning("picture_extras_failed area=%s", area.key, exc_info=True)


def _warm_up(area: Area) -> None:
    from app.intelligence.terrain_horizon_v61 import schedule_horizon_mask_warmup
    from app.intelligence.upper_air import prefetch_upper_air_cell

    prefetch_upper_air_cell(area.latitude, area.longitude)
    now = time.monotonic()
    for latitude, longitude in _places(area):
        spot = round(latitude, 4), round(longitude, 4)
        if now - _warmed.get(spot, -_WARM_AGAIN_S) >= _WARM_AGAIN_S:
            _warmed[spot] = now
            schedule_horizon_mask_warmup(latitude, longitude)
    if len(_warmed) > 20_000:
        _warmed.clear()


def _places(area: Area) -> list[tuple[float, float]]:
    places = {}
    for user in area.users:
        location = user.get("location") or {}
        if location.get("latitude") is not None and location.get("longitude") is not None:
            places[float(location["latitude"]), float(location["longitude"])] = None
    return list(places)


def record_passes(area: Area, aircraft: list[Any], observed_at: float) -> None:
    """Store who flew near each observer for Next 60. One thread writes; while it is busy the newest picture of each area waits."""
    global _writer
    _waiting[area.key] = _spots(area), aircraft, observed_at
    if _writer is None or _writer.done():
        _writer = asyncio.create_task(_write(), name="next60-pass-recording")


def _spots(area: Area) -> list[tuple[float, float, float]]:
    locations = [user.get("location") or {} for user in area.users]
    return [
        (float(at["latitude"]), float(at["longitude"]), float(at.get("radius_km") or 15.0))
        for at in locations if at.get("latitude") is not None and at.get("longitude") is not None
    ]


async def _write() -> None:
    from app.intelligence.next60_passes import pass_recorder

    while _waiting:
        key = next(iter(_waiting))
        try:
            await asyncio.to_thread(pass_recorder.observe, *_waiting.pop(key))
        except Exception:
            logger.warning("next60_pass_recording_failed area=%s", key, exc_info=True)
