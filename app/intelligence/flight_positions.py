"""Where is a flight right now, anywhere in the world?

The regional radar picture ends a few hundred kilometres out. A listed flight beyond that used to
keep its usual time, however late it was running. One question to adsb.fi covers many flight
numbers at once. Only flight numbers are sent, never where the user is.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import time
from typing import Any, Iterable

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

_KEEP_S = 90.0
_MIN_INTERVAL_S = 3.0
_PAUSE_AFTER_REFUSAL_S = 10.0  # adsb.fi takes one question a second from one address
_PAUSE_AFTER_FAILURE_S = 120.0
_MAX_WAIT_S = 2.0
_MAX_CALLSIGNS = 40
_MAX_POSITION_AGE_S = 120.0


@dataclass(frozen=True, slots=True)
class FlightPosition:
    """Named like the fields of the regional radar rows, so both can be read the same way."""

    callsign: str
    icao24: str
    aircraft_type: str
    latitude: float
    longitude: float
    altitude: float | None
    ground_speed: float
    heading: float | None
    has_position: bool = True


def _parse(row: dict[str, Any]) -> FlightPosition | None:
    try:
        if row.get("alt_baro") == "ground" or float(row.get("seen_pos") or 0.0) > _MAX_POSITION_AGE_S:
            return None
        altitude, track = row.get("alt_baro"), row.get("track")
        return FlightPosition(
            callsign=str(row["flight"]).strip().upper(),
            icao24=str(row.get("hex") or "").strip().lower(),
            aircraft_type=str(row.get("t") or "").strip().upper(),
            latitude=float(row["lat"]),
            longitude=float(row["lon"]),
            altitude=float(altitude) * 0.3048 if altitude is not None else None,
            ground_speed=float(row["gs"]),
            heading=float(track) if track is not None else None,
        )
    except (KeyError, TypeError, ValueError):
        return None


async def _take_turn() -> bool:
    """Share adsb.fi's allowance with the alert loop, which asks it for the regional picture."""
    from app.worker.monitor import get_provider_manager

    provider = get_provider_manager().adsb_fi
    wait_s = provider.time_until_ready_s()
    if wait_s > _MAX_WAIT_S:
        return False
    if wait_s > 0.0:
        await asyncio.sleep(wait_s + 0.05)
        if not provider.can_request_now():
            return False
    provider._record_request_started()
    return True


class FlightPositions:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._known: dict[str, tuple[float, FlightPosition | None]] = {}
        self._not_before = 0.0
        self._lock = asyncio.Lock()

    async def of(self, callsigns: Iterable[str], *, timeout_s: float = 2.5) -> dict[str, FlightPosition]:
        """Positions of the flights that are in the air and being received. Never raises."""
        wanted = [cs for cs in dict.fromkeys(callsigns) if cs.isalnum() and 3 <= len(cs) <= 8][:_MAX_CALLSIGNS]
        async with self._lock:
            clock = time.monotonic()
            for cs in [cs for cs, (until, _) in self._known.items() if until <= clock]:
                del self._known[cs]
            missing = [cs for cs in wanted if cs not in self._known]
            if missing and clock >= self._not_before and await _take_turn():
                self._not_before = clock + _MIN_INTERVAL_S
                try:
                    url = f"{settings.adsb_fi_base_url.rstrip('/')}/callsign/{','.join(missing)}"
                    async with httpx.AsyncClient(timeout=timeout_s, transport=self._transport) as client:
                        response = await client.get(url)
                        response.raise_for_status()
                        rows = response.json().get("ac") or []
                    found = {p.callsign: p for p in map(_parse, rows) if p is not None}
                    for cs in missing:
                        self._known[cs] = (clock + _KEEP_S, found.get(cs))
                except Exception as exc:
                    refused = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
                    self._not_before = clock + (_PAUSE_AFTER_REFUSAL_S if refused else _PAUSE_AFTER_FAILURE_S)
                    logger.warning("flight_positions_unavailable error=%s", type(exc).__name__)
            return {cs: self._known[cs][1] for cs in wanted if cs in self._known and self._known[cs][1] is not None}


flight_positions = FlightPositions()
