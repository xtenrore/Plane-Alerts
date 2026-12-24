"""The way a listed flight is expected to take past the user, for the map in the interface.

Outside trackers can only draw a flight that is in the air. For the others this uses where the same
flight number, or the traffic around it, flew on earlier days.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import math
from typing import Any

from .flight_positions import flight_positions
from .next60_engine_v61 import recent_live_aircraft, route_db_path
from .route_history import normalize_flight_key
from .route_oracle_client_v68 import route_oracle_client
from .route_point_index import STRIDE, route_point_index
from .traffic_flow import forecast
from .trajectory import KNOTS_TO_KM_S, haversine_km
from app.route_oracle.geo_math import destination_point

BEFORE_S = 1500.0  # how much of the usual way to show when the flight is not in the air
AFTER_S = 300.0
JOIN_KM = 80.0  # a flight further than this from its recorded way is on another one today

Point = tuple[float, float, float, float | None]  # seconds from a common moment, lat, lon, altitude in feet


def closest_point(path: list[Point], latitude: float, longitude: float) -> tuple[float, float, float, float] | None:
    """Distance, moment and place where the path comes nearest."""
    best: tuple[float, float, float, float] | None = None
    kx, ky = 111.32 * math.cos(math.radians(latitude)), 110.57
    for a, b in zip(path, path[1:]):
        ax, ay = (a[2] - longitude) * kx, (a[1] - latitude) * ky
        dx, dy = (b[2] - a[2]) * kx, (b[1] - a[1]) * ky
        square = dx * dx + dy * dy
        f = 0.0 if square < 1e-9 else max(0.0, min(1.0, -(ax * dx + ay * dy) / square))
        km = math.hypot(ax + f * dx, ay + f * dy)
        if best is None or km < best[0]:
            best = (km, a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1]), a[2] + f * (b[2] - a[2]))
    return best


def straight_ahead(position: Any, latitude: float, longitude: float) -> list[Point]:
    distance_km = haversine_km(position.latitude, position.longitude, latitude, longitude)
    speed = float(position.ground_speed) * KNOTS_TO_KM_S
    until_s = min(3600.0, distance_km / speed + AFTER_S)
    return [
        (t, *destination_point(position.latitude, position.longitude, float(position.heading), speed * t), None)
        for t in (until_s * k / 20.0 for k in range(21))
    ]


def join_recorded_way(position: Any, way: list[Point]) -> list[Point]:
    """From where the aircraft is now, along the way it took before. Seconds count from now."""
    if not way or not position.ground_speed:
        return []
    distances = [haversine_km(position.latitude, position.longitude, p[1], p[2]) for p in way]
    i = min(range(len(way)), key=distances.__getitem__)
    if distances[i] > JOIN_KM:
        return []
    altitude = position.altitude / 0.3048 if position.altitude is not None else None
    # Step onto the way a little ahead, so the drawn line never turns back on itself.
    ahead = next((k for k in range(i, len(way)) if way[k][0] - way[i][0] >= 60.0), None)
    if ahead is None:
        return []
    return [(0.0, position.latitude, position.longitude, altitude)] + [
        (p[0] - way[i][0], p[1], p[2], p[3]) for p in way[ahead:]
    ]


def _own_recorded_way(callsign: str, latitude: float, longitude: float, reach_km: float, usual_km: float) -> list[Point]:
    """The recorded track of this flight number that is most like its usual pass. Seconds count from its closest point."""
    path = route_db_path()
    if path.is_file():
        route_point_index.refresh(path)
    today = datetime.now(timezone.utc).timestamp()
    best: tuple[float, list[Point]] | None = None
    for track in route_point_index.tracks_of(callsign):
        p = track.points
        way = [
            (p[a], p[a + 1], p[a + 2], None if p[a + 3] != p[a + 3] else p[a + 3] / 0.3048)
            for a in range(0, len(p), STRIDE)
        ]
        closest = closest_point(way, latitude, longitude)
        if closest is None or closest[0] > reach_km or today - closest[1] < 3 * 3600.0:
            continue
        if best is None or abs(closest[0] - usual_km) < best[0] - 0.5:
            best = (abs(closest[0] - usual_km), _part_around(way, closest[1]))
    return best[1] if best else []


def _part_around(way: list[Point], moment: float) -> list[Point]:
    """One unbroken flight around ``moment``, with seconds counted from it."""
    middle = min(range(len(way)), key=lambda k: abs(way[k][0] - moment))
    first = last = middle
    while first > 0 and way[first][0] - way[first - 1][0] <= 300.0:
        first -= 1
    while last + 1 < len(way) and way[last + 1][0] - way[last][0] <= 300.0:
        last += 1
    return [(p[0] - moment, p[1], p[2], p[3]) for p in way[first : last + 1]]


async def _recorded_way(
    callsign: str, latitude: float, longitude: float, radius_km: float, usual_km: float, now: datetime
) -> list[Point]:
    if not callsign:
        return []
    reach_km = radius_km * 1.2 + 3.0
    archive = await route_oracle_client.passes_near(
        [callsign], user_lat=latitude, user_lon=longitude, radius_km=reach_km, now_utc=now.timestamp(), with_path=True
    )
    # The day most like the usual pass, and of days that are about the same, the latest.
    for item in sorted(archive.get(callsign, []), key=lambda row: round(abs(float(row["km"]) - usual_km))):
        way = [(float(t), float(lat), float(lon), None if alt is None else float(alt)) for t, lat, lon, alt in item.get("path") or []]
        if len(way) >= 5 and way[0][0] < -30.0:
            return way
    return await asyncio.to_thread(_own_recorded_way, callsign, latitude, longitude, reach_km, usual_km)


async def _position_now(callsign: str, icao_hex: str) -> Any | None:
    for ac in recent_live_aircraft():
        same = (icao_hex and str(getattr(ac, "icao24", "") or "").lower() == icao_hex.lower()) or (
            callsign and normalize_flight_key(getattr(ac, "callsign", "")) == callsign
        )
        if same and getattr(ac, "has_position", False):
            speed = float(getattr(ac, "ground_speed", None) or 0.0)
            return ac if speed >= 100.0 else None
    return (await flight_positions.of([callsign])).get(callsign) if callsign else None


async def estimate_path(
    *, callsign: str, icao_hex: str, latitude: float, longitude: float, radius_km: float,
    expected_at: datetime | None, expected_km: float | None = None, now: datetime
) -> dict[str, Any]:
    """``expected_at`` and ``expected_km`` are what the list already told the user about this flight."""
    callsign = normalize_flight_key(callsign)
    usual_km = expected_km if expected_km is not None else radius_km / 2.0
    position = await _position_now(callsign, icao_hex)
    path: list[Point] = []
    start, basis = now, ""
    if position is not None:
        heading, altitude = getattr(position, "heading", None), getattr(position, "altitude", None)
        flow = None
        if heading is not None and position.ground_speed:
            flow = await asyncio.to_thread(
                forecast, latitude=position.latitude, longitude=position.longitude, heading_deg=float(heading),
                speed_kts=float(position.ground_speed), altitude_m=altitude, observer_lat=latitude, observer_lon=longitude,
                radius_km=radius_km, now=now.timestamp(), callsign=callsign, horizon_s=3600.0,
            )
        if flow is not None and flow.usable and flow.probability >= 0.5:
            path = [(t, lat, lon, None if alt is None else alt / 0.3048) for t, lat, lon, alt in flow.path]
            basis = f"From where it is now, the way {flow.tracks} earlier flights took"
        else:
            path = join_recorded_way(position, await _recorded_way(callsign, latitude, longitude, radius_km, usual_km, now))
            basis = "From where it is now, the way this flight took on an earlier day"
        if len(path) < 2 and heading is not None and position.ground_speed:
            if flow is not None and flow.usable:
                path = [(t, lat, lon, None if alt is None else alt / 0.3048) for t, lat, lon, alt in flow.path]
                basis = f"From where it is now, the way most of {flow.tracks} earlier flights took"
            else:
                path = straight_ahead(position, latitude, longitude)
                basis = "From where it is now, if it keeps its present direction"
    else:
        path = [p for p in await _recorded_way(callsign, latitude, longitude, radius_km, usual_km, now) if p[0] >= -BEFORE_S]
        start, basis = expected_at or now, "This is the way it took on an earlier day"
    closest = closest_point(path, latitude, longitude)
    if closest is not None:
        path = [p for p in path if p[0] <= closest[1] + AFTER_S]
    return {
        "callsign": callsign,
        "in_air": position is not None,
        "position": None if position is None else {
            "latitude": round(position.latitude, 5),
            "longitude": round(position.longitude, 5),
            "heading_deg": getattr(position, "heading", None),
            "altitude_ft": None if getattr(position, "altitude", None) is None else round(position.altitude / 0.3048),
        },
        "path": [[round(p[1], 5), round(p[2], 5)] for p in path] if len(path) > 1 else [],
        "closest": None if closest is None else {
            "latitude": round(closest[2], 5),
            "longitude": round(closest[3], 5),
            "km": round(closest[0], 1),
            "at": (start + timedelta(seconds=closest[1])).isoformat(),
        },
        "basis": basis if len(path) > 1 else "",
        "place": {"latitude": latitude, "longitude": longitude, "radius_km": radius_km},
    }
