"""Live pictures for people without an account.

They are taken on a fixed grid that covers the whole world, and are kept apart from everything the server knows
because somebody lives there. So neither what a public answer says nor how fast it comes tells where the users are.
"""
from __future__ import annotations

import asyncio
import math
import time
from typing import Any

from .next60_desk import Desk, NotNow

GRID_DEG = 2.0
REACH_NM = 250
KM_PER_DEG = 111.2

_pictures = Desk("public-sky", at_once=2, in_line=4, fresh_s=20.0, usable_s=120.0, kept=128)


class SmallShare:
    """With many areas the alerts want every turn the data source has, and whoever comes after them would never get one.

    So once in a while a page may stand in the same line as the alerts. That is one turn in nine at most.
    """

    EVERY_S = 10.0
    WAIT_S = 2.5

    def __init__(self) -> None:
        self._next_at = -math.inf

    async def priority(self, usual: int) -> int:
        """Wait a moment for the next free place, or stay behind the alerts when that is too far away."""
        from app.aircraft.providers import ALERTS

        now = time.monotonic()
        pause = max(0.0, self._next_at - now)
        if pause > self.WAIT_S:
            return usual
        self._next_at = now + pause + self.EVERY_S  # taken before the wait, so that two callers never get the same one
        await asyncio.sleep(pause)
        return ALERTS


_share = SmallShare()


def tile_of(latitude: float, longitude: float) -> tuple[float, float]:
    """The middle of the grid cell a place lies in. Cells are about 220 km wide everywhere."""
    middle = min(90.0 - GRID_DEG / 2.0, math.floor(latitude / GRID_DEG) * GRID_DEG + GRID_DEG / 2.0)
    width = 360.0 / max(1, round(360.0 / GRID_DEG * math.cos(math.radians(middle))))
    column = math.floor(((longitude + 180.0) % 360.0) / width)
    return middle, round(-180.0 + (column + 0.5) * width, 3)


async def _ask(tile: tuple[float, float]) -> tuple[float, list[Any]]:
    from app.aircraft.providers import LOOKUPS, TURN_WAIT_S
    from app.worker.monitor import get_provider_manager

    # The source is asked directly. A receiver of the owner's own, or the pictures of the alert loop, would show where they are.
    manager = get_provider_manager()
    source = manager.adsb_fi
    if not await source.take_turn(await _share.priority(LOOKUPS), TURN_WAIT_S):
        raise NotNow("The flight data source has no room for another question.", 5.0)
    aircraft = await manager.answer(source, source.get_aircraft_in_area(*tile, REACH_NM))
    if aircraft is None:
        raise NotNow("The flight data source does not answer.", 15.0)
    return time.time(), [ac for ac in aircraft if ac.has_position]


def _around(aircraft: list[Any], latitude: float, longitude: float, reach_km: float, most_s: float = 60.0) -> list[Any]:
    from app.worker.sky import moved_forward

    now, per_lon = time.time(), KM_PER_DEG * math.cos(math.radians(latitude))
    margin_km = reach_km + 20.0  # they move while the picture is kept
    return [
        moved_forward(ac, now, most_s) for ac in aircraft
        if math.hypot((ac.latitude - latitude) * KM_PER_DEG, ((ac.longitude - longitude + 540.0) % 360.0 - 180.0) * per_lon) <= margin_km
    ]


async def public_picture(latitude: float, longitude: float, reach_km: float) -> list[Any]:
    """Aircraft around a place where they should be by now, or ``NotNow``.

    OpenSky's picture of the world is taken for everybody at fixed times, so it says nothing about the users, and it
    costs nothing to look into it. Only without it a question goes to adsb.fi.
    """
    from app.aircraft.type_register import type_register
    from app.worker.world import FRESH_S, OLDEST_POSITION_S, world

    if world.is_fresh():
        found = await asyncio.to_thread(_around, world.near(latitude, longitude, reach_km + 40.0), latitude, longitude, reach_km, FRESH_S + OLDEST_POSITION_S)
        return [ac if ac.aircraft_type != "UNKNOWN" else ac.model_copy(update={"aircraft_type": type_register.type_of(ac.icao24) or "UNKNOWN"}) for ac in found]
    tile = tile_of(latitude, longitude)
    _, aircraft = await _pictures.get(tile, lambda: _ask(tile))
    return await asyncio.to_thread(_around, aircraft, latitude, longitude, reach_km)
