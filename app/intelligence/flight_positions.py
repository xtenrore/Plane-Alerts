"""Where is a flight right now, anywhere in the world?

The regional radar picture ends a few hundred kilometres out. A listed flight beyond that used to
keep its usual time, however late it was running. One question to adsb.fi covers many flight
numbers at once. Only flight numbers are sent, never where the user is.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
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
    seen_at: float = 0.0  # when the flight itself reported this, seconds since 1970
    has_position: bool = True

    def at(self, now: float) -> FlightPosition:
        """The same flight where it should be by then: a position is up to three and a half minutes old."""
        from app.worker.sky import carried

        if self.heading is None or not self.seen_at or now <= self.seen_at:
            return self
        latitude, longitude = carried(self.latitude, self.longitude, self.heading, self.ground_speed * 1.852 / 3600.0 * (now - self.seen_at))
        return replace(self, latitude=latitude, longitude=longitude, seen_at=now)


def _parse(row: dict[str, Any], now: float) -> FlightPosition | None:
    try:
        age_s = float(row.get("seen_pos") or 0.0)
        if row.get("alt_baro") == "ground" or age_s > _MAX_POSITION_AGE_S:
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
            seen_at=now - age_s,
        )
    except (KeyError, TypeError, ValueError):
        return None


async def _take_turn() -> bool:
    """adsb.fi counts all our questions together, so this one stands in line behind the alerts."""
    from app.aircraft.providers import LOOKUPS
    from app.worker.monitor import get_provider_manager

    return await get_provider_manager().adsb_fi.take_turn(LOOKUPS, _MAX_WAIT_S)


def _tell_the_others() -> None:
    """A refusal is meant for all of us, so the alerts pause as well."""
    from app.worker.monitor import get_provider_manager

    get_provider_manager().adsb_fi.record_failure("Rate limited", rate_limited=True)


class FlightPositions:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._known: dict[str, tuple[float, FlightPosition | None]] = {}
        self._asked_for: dict[str, None] = {}
        self._not_before = 0.0
        self._asking: asyncio.Task | None = None

    async def of(self, callsigns: Iterable[str], *, timeout_s: float = 2.5) -> dict[str, FlightPosition]:
        """Where the flights that are in the air and being received are by now. Never raises."""
        wanted = [cs for cs in dict.fromkeys(callsigns) if cs.isalnum() and 3 <= len(cs) <= 8][:_MAX_CALLSIGNS]
        clock = time.monotonic()
        for cs in [cs for cs, (until, _) in self._known.items() if until <= clock]:
            del self._known[cs]
        missing = [cs for cs in wanted if cs not in self._known]
        if missing and clock >= self._not_before:
            # Everybody who asks while the question stands in line is answered by the same one.
            self._asked_for.update(dict.fromkeys(missing))
            if self._asking is None or self._asking.done():
                self._asking = asyncio.create_task(self._ask(timeout_s), name="flight-positions")
            await asyncio.wait({self._asking}, timeout=timeout_s + _MAX_WAIT_S)
        now = time.time()
        found = {cs: self._known[cs][1] for cs in wanted if cs in self._known}
        return {cs: position.at(now) for cs, position in found.items() if position is not None}

    async def _ask(self, timeout_s: float) -> None:
        booked = await _take_turn()
        callsigns = list(self._asked_for)[:_MAX_CALLSIGNS]
        self._asked_for.clear()
        if not booked:
            return
        clock = time.monotonic()
        self._not_before = clock + _MIN_INTERVAL_S
        try:
            response = await self._get(f"{settings.adsb_fi_base_url.rstrip('/')}/callsign/{','.join(callsigns)}", timeout_s)
            response.raise_for_status()
            rows, received = response.json().get("ac") or [], time.time()
            found = {p.callsign: p for row in rows if (p := _parse(row, received)) is not None}
            for cs in callsigns:
                self._known[cs] = (clock + _KEEP_S, found.get(cs))
        except Exception as exc:
            refused = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
            if refused:
                _tell_the_others()
            self._not_before = clock + (_PAUSE_AFTER_REFUSAL_S if refused else _PAUSE_AFTER_FAILURE_S)
            logger.warning("flight_positions_unavailable error=%s", type(exc).__name__)

    async def _get(self, url: str, timeout_s: float) -> httpx.Response:
        if self._transport is not None:
            async with httpx.AsyncClient(timeout=timeout_s, transport=self._transport) as client:
                return await client.get(url)
        from app.worker.monitor import get_provider_manager

        return await get_provider_manager().adsb_fi.fetch(url, timeout_s)


flight_positions = FlightPositions()
