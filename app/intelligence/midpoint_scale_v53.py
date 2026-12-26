"""Shared observer-independent midpoint motion for Plane Alerts v5.3.

The v4.3 production wrapper owns midpoint integration. This module caches only
its absolute aircraft path (lat/lon/altitude/heading); observer-specific
distance, CPA, 3D relevance, confidence and lifecycle decisions remain outside
this cache and continue to run independently for every user.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from operator import attrgetter
from typing import Iterable

from app.intelligence import trajectory as t
from app.intelligence.way_ahead import WayAhead

_MAX_CACHE_ENTRIES = 3000


@dataclass(slots=True, frozen=True)
class MidpointMotionPoint:
    seconds: float
    latitude: float
    longitude: float
    altitude_m: float | None
    heading_deg: float


_cache: OrderedDict[tuple, WayAhead] = OrderedDict()
_hits = 0
_misses = 0


def shared_midpoint_way(
    recent: list[t.HistorySample],
    *,
    speed_kts: float,
    heading_deg: float,
    acceleration_kts_s: float,
    turn_rate_deg_s: float,
    max_horizon_s: int = 900,
    step_s: int = 3,
) -> WayAhead:
    """The midpoint path of an unbroken history from a bounded LRU, worked out as far as somebody needs it."""
    global _hits, _misses
    first, latest = recent[0], recent[-1]
    key = (
        len(recent), first.timestamp, latest.timestamp, latest.latitude, latest.longitude, latest.altitude_m, latest.vertical_rate_mps,
        speed_kts, heading_deg, acceleration_kts_s, turn_rate_deg_s, max_horizon_s, step_s,
    )
    cached = _cache.get(key)
    if cached is not None:
        _hits += 1
        _cache.move_to_end(key)
        return cached
    _misses += 1
    way = _cache[key] = WayAhead(
        latest, speed_kts=speed_kts, heading_deg=heading_deg, vertical_rate_mps=t._smoothed_vertical_rate_mps(recent),
        turn_rate_deg_s=turn_rate_deg_s, acceleration_kts_s=acceleration_kts_s, max_horizon_s=int(max_horizon_s), step_s=int(step_s),
        midpoint=True,
    )
    while len(_cache) > _MAX_CACHE_ENTRIES:
        _cache.popitem(last=False)
    return way


def shared_midpoint_motion(
    samples: Iterable[t.HistorySample],
    *,
    speed_kts: float,
    heading_deg: float,
    acceleration_kts_s: float,
    turn_rate_deg_s: float,
    max_horizon_s: int = 900,
    step_s: int = 3,
) -> tuple[MidpointMotionPoint, ...]:
    """Return the exact v4.3 midpoint absolute path."""
    raw = sorted(samples, key=attrgetter("timestamp"))
    if not raw:
        raise ValueError("at least one trajectory sample is required")
    way = shared_midpoint_way(
        t._contiguous_recent(raw), speed_kts=speed_kts, heading_deg=heading_deg, acceleration_kts_s=acceleration_kts_s,
        turn_rate_deg_s=turn_rate_deg_s, max_horizon_s=max_horizon_s, step_s=step_s,
    )
    count = way.reach(int(max_horizon_s) // int(step_s) + 1)
    altitudes = way.altitudes[:count] if way.has_altitude else [None] * count
    return tuple(
        MidpointMotionPoint(float(k * step_s), lat, lon, altitude, heading)
        for k, (lat, lon, altitude, heading) in enumerate(zip(way.latitudes[:count], way.longitudes[:count], altitudes, way.headings[:count]))
    )


def midpoint_cache_snapshot() -> dict[str, int]:
    return {
        "entries": len(_cache),
        "max_entries": _MAX_CACHE_ENTRIES,
        "hits": _hits,
        "misses": _misses,
    }


def reset_midpoint_cache_for_tests() -> None:
    global _hits, _misses
    _cache.clear()
    _hits = 0
    _misses = 0
