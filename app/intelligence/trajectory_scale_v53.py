"""Plane Alerts v5.3 shared aircraft-motion projection.

This module keeps the v5.1 physical model unchanged while separating the
observer-independent part of trajectory projection from observer-specific CPA
and 3D evaluation. A bounded LRU reuses one projected aircraft motion path for
many users when they are evaluating the same accepted ADS-B history.

``outlook`` is the same model without the path and the 3D assessment. The v4.3
wrapper, which is what runs in production, works both out on a better path.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import math
from operator import attrgetter
import time
from typing import Any, Callable, Iterable

from app.intelligence import trajectory as base
from app.intelligence.proximity3d_v51 import assess_proximity_3d
from app.intelligence.way_ahead import WayAhead

_MAX_CACHE_ENTRIES = 3000
_by_time = attrgetter("timestamp")


@dataclass(slots=True, frozen=True)
class MotionPoint:
    seconds: float
    latitude: float
    longitude: float
    altitude_m: float | None
    heading_deg: float


@dataclass(slots=True)
class SharedMotionProjection:
    """What can be said about an aircraft without knowing who watches it. Worked out once for each new report."""

    samples: list[base.HistorySample]
    speed_kts: float | None
    heading_deg: float | None
    heading_stability_deg: float | None
    speed_stability_kts: float | None
    turn_rate_deg_s: float
    acceleration_kts_s: float
    max_horizon_s: int
    step_s: int
    way: WayAhead
    raw: list[base.HistorySample]
    _known: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def points(self) -> tuple[MotionPoint, ...]:
        count = self.way.reach(self.max_horizon_s // self.step_s + 1)
        altitudes = self.way.altitudes if self.way.has_altitude else [None] * count
        return tuple(
            MotionPoint(float(k * self.step_s), lat, lon, alt, heading)
            for k, (lat, lon, alt, heading) in enumerate(zip(self.way.latitudes, self.way.longitudes, altitudes, self.way.headings))
        )

    def once(self, name: str, work: Callable[[], Any]) -> Any:
        """A result that depends on the aircraft alone."""
        try:
            return self._known[name]
        except KeyError:
            result = self._known[name] = work()
            return result


_cache: OrderedDict[tuple, SharedMotionProjection] = OrderedDict()
_cache_hits = 0
_cache_misses = 0


def _sample_fingerprint(samples: list[base.HistorySample], max_horizon_s: int, step_s: int) -> tuple:
    """Return a compact immutable generation key for one accepted history.

    The history store only appends/replaces the latest canonical observation.
    Including the endpoints, the latest two reports and the sample count is
    sufficient to invalidate the shared projection when that canonical history
    changes while keeping key construction O(1).
    """
    first, latest = samples[0], samples[-1]
    previous = samples[-2] if len(samples) > 1 else first
    return (
        len(samples), first.timestamp, previous.timestamp, previous.latitude, previous.longitude, previous.heading_deg, previous.speed_kts,
        latest.timestamp, latest.latitude, latest.longitude, latest.altitude_m, latest.speed_kts, latest.heading_deg,
        latest.vertical_rate_mps, latest.position_age_s, latest.on_ground, max_horizon_s, step_s,
    )


def _build_motion_projection(raw: list[base.HistorySample], *, max_horizon_s: int, step_s: int) -> SharedMotionProjection:
    recent = base._contiguous_recent(raw)
    latest = recent[-1]
    speed, heading = base._estimate_speed_heading(recent)
    turn = base._turn_rate(recent[-12:])
    accel = base._acceleration(recent[-8:])
    return SharedMotionProjection(
        samples=recent,
        speed_kts=None if speed is None else float(speed),
        heading_deg=None if heading is None else float(heading),
        heading_stability_deg=base._heading_spread(base._series_heading(recent[-12:])),
        speed_stability_kts=base._speed_spread(recent[-12:]),
        turn_rate_deg_s=float(turn),
        acceleration_kts_s=float(accel),
        max_horizon_s=int(max_horizon_s),
        step_s=int(step_s),
        way=WayAhead(
            latest, speed_kts=speed, heading_deg=heading, vertical_rate_mps=base._smoothed_vertical_rate_mps(recent), turn_rate_deg_s=turn,
            acceleration_kts_s=accel, max_horizon_s=int(max_horizon_s), step_s=int(step_s), midpoint=False,
        ),
        raw=raw,
    )


def shared_motion_projection(
    samples: Iterable[base.HistorySample],
    *,
    max_horizon_s: int = 900,
    step_s: int = 3,
) -> SharedMotionProjection:
    """Return a bounded cached observer-independent motion projection."""
    global _cache_hits, _cache_misses
    raw_samples = sorted(samples, key=_by_time)
    if not raw_samples:
        raise ValueError("at least one trajectory sample is required")
    key = _sample_fingerprint(raw_samples, max_horizon_s, step_s)
    cached = _cache.get(key)
    if cached is not None:
        _cache_hits += 1
        _cache.move_to_end(key)
        return cached
    _cache_misses += 1
    projection = _build_motion_projection(raw_samples, max_horizon_s=max_horizon_s, step_s=step_s)
    _cache[key] = projection
    while len(_cache) > _MAX_CACHE_ENTRIES:
        _cache.popitem(last=False)
    return projection


def motion_cache_snapshot() -> dict[str, int]:
    return {
        "entries": len(_cache),
        "max_entries": _MAX_CACHE_ENTRIES,
        "hits": _cache_hits,
        "misses": _cache_misses,
    }


def reset_motion_cache_for_tests() -> None:
    global _cache_hits, _cache_misses
    _cache.clear()
    _cache_hits = 0
    _cache_misses = 0


def _label(score: float) -> str:
    return "High" if score >= 0.78 else "Medium" if score >= 0.58 else "Low" if score >= 0.36 else "Uncertain"


def _nearest(horizontals: list[float], current: float, step_s: int) -> tuple[int, float, float]:
    """Index and distance of the nearest point, and when the aircraft is there, between two points by a parabola."""
    low = min(horizontals)
    idx = horizontals.index(low)
    cpa_t = float(idx * step_s) if low < current else 0.0
    if 0 < idx < len(horizontals) - 1:
        y1, y2, y3 = horizontals[idx - 1 : idx + 2]
        denom = y1 - 2 * y2 + y3
        if abs(denom) > 1e-9:
            offset = base._clamp(0.5 * (y1 - y3) / denom, -1.0, 1.0)
            cpa_t = max(0.0, float(idx * step_s) + offset * step_s)
    return idx, min(low, current), cpa_t


def outlook(
    samples: Iterable[base.HistorySample],
    user_lat: float,
    user_lon: float,
    alert_radius_km: float,
    *,
    now: float | None = None,
    user_altitude_m: float | None = None,
    max_horizon_s: int = 900,
    step_s: int = 3,
    altitude_relevance: bool = True,
) -> base.TrajectoryPrediction:
    """``predict_trajectory`` without path, state and 3D assessment, for callers that work those out themselves.

    An uncertain forecast (stale position, no speed) is complete.
    """
    del altitude_relevance
    motion = shared_motion_projection(samples, max_horizon_s=max_horizon_s, step_s=step_s)
    return _outlook(motion, user_lat, user_lon, alert_radius_km, time.time() if now is None else now, user_altitude_m)[0]


def _outlook(
    motion: SharedMotionProjection, user_lat: float, user_lon: float, alert_radius_km: float, now: float, user_altitude_m: float | None
) -> tuple[base.TrajectoryPrediction, list[float], int]:
    recent = motion.samples
    latest = recent[-1]
    age = max(float(latest.position_age_s or 0.0), now - latest.timestamp)
    stale = age > 30.0
    current = base.haversine_km(latest.latitude, latest.longitude, user_lat, user_lon)

    nominal_observer_altitude_m = float(user_altitude_m) if user_altitude_m is not None else 0.0
    current_slant = (
        math.hypot(current, abs(float(latest.altitude_m) - nominal_observer_altitude_m) / 1000.0)
        if latest.altitude_m is not None
        else None
    )
    trend = base._distance_trend(recent, user_lat, user_lon)
    speed = motion.speed_kts
    turn = motion.turn_rate_deg_s
    accel = motion.acceleration_kts_s
    heading_spread = motion.heading_stability_deg
    speed_spread = motion.speed_stability_kts

    if stale or speed is None or motion.heading_deg is None or speed < 20:
        reason = "ADS-B position is stale" if stale else "insufficient speed/heading data"
        return base.TrajectoryPrediction(
            "Prediction uncertain", "Uncertain", 0.15, current, current_slant, trend, current, current_slant, None, None, False, False, False,
            stale, turn, accel, heading_spread, speed_spread, reason, [],
        ), [], 0

    max_horizon_s = motion.max_horizon_s
    dynamic = int(current / max(speed * base.KNOTS_TO_KM_S, 1e-6) * 1.30 + 45)
    horizon = min(max_horizon_s, max(180, dynamic))
    horizontals = motion.way.distances_km(user_lat, user_lon, horizon // motion.step_s + 1)
    _, closest_h, cpa_t = _nearest(horizontals, current, motion.step_s)

    score = (
        0.30
        + min(0.22, max(0, len(recent) - 1) * 0.035)
        + 0.16 * (1.0 - base._clamp(age / 20.0, 0.0, 1.0))
    )
    if heading_spread is not None:
        score += 0.14 * (1.0 - base._clamp(heading_spread / 18.0, 0.0, 1.0))
    if speed_spread is not None:
        score += 0.08 * (1.0 - base._clamp(speed_spread / 35.0, 0.0, 1.0))
    score -= (
        0.10 * base._clamp(abs(turn), 0.0, 1.0)
        + 0.06 * base._clamp(abs(accel) / 1.5, 0.0, 1.0)
        + 0.14 * base._clamp(cpa_t / max_horizon_s, 0.0, 1.0)
    )
    if len(recent) < 3:
        score -= 0.10
        if current > alert_radius_km:
            score = min(score, 0.35)
    if cpa_t >= horizon - motion.step_s:
        score -= 0.10
    score = base._clamp(score, 0.0, 0.98)
    return base.TrajectoryPrediction(
        "", _label(score), score, current, current_slant, trend, closest_h, None, cpa_t, None, False,
        base._observed_passed(recent, user_lat, user_lon, alert_radius_km, trend), False, stale, turn, accel, heading_spread, speed_spread, "", [],
    ), horizontals, horizon


def predict_trajectory(
    samples: Iterable[base.HistorySample],
    user_lat: float,
    user_lon: float,
    alert_radius_km: float,
    *,
    now: float | None = None,
    user_altitude_m: float | None = None,
    max_horizon_s: int = 900,
    step_s: int = 3,
    altitude_relevance: bool = True,
) -> base.TrajectoryPrediction:
    """Evaluate the unchanged v5.1 model using shared absolute motion state."""
    motion = shared_motion_projection(samples, max_horizon_s=max_horizon_s, step_s=step_s)
    now = time.time() if now is None else now
    prediction, horizontals, horizon = _outlook(motion, user_lat, user_lon, alert_radius_km, now, user_altitude_m)
    if not horizontals:
        return prediction
    recent = motion.samples
    latest = recent[-1]
    age = max(float(latest.position_age_s or 0.0), now - latest.timestamp)
    current, cpa_t, closest_h = prediction.current_distance_km, prediction.time_to_cpa_s, prediction.projected_closest_km
    trend, turn, heading = prediction.distance_trend_km_s, prediction.turn_rate_deg_s, motion.heading_deg
    nominal_observer_altitude_m = float(user_altitude_m) if user_altitude_m is not None else 0.0

    count, way = len(horizontals), motion.way
    altitudes = way.altitudes[:count] if way.has_altitude else [None] * count
    slants = [
        math.hypot(horizontal, abs(altitude - nominal_observer_altitude_m) / 1000.0) if altitude is not None else horizontal
        for horizontal, altitude in zip(horizontals, altitudes)
    ]
    path = list(map(
        base.ProjectedPoint, (float(k * step_s) for k in range(count)), way.latitudes[:count], way.longitudes[:count], horizontals, slants,
        altitudes, way.headings[:count],
    ))
    entry_t = 0.0 if current <= alert_radius_km else next((p.seconds for p in path if p.horizontal_km <= alert_radius_km), None)
    idx = horizontals.index(min(horizontals))
    closest_slant = slants[idx] if horizontals[idx] < current else prediction.current_slant_km

    increasing = trend is not None and trend > 0.002
    horizon_edge = cpa_t >= horizon - step_s
    horizontal_enters = (
        closest_h <= alert_radius_km
        and cpa_t > 0
        and not (horizon_edge and closest_h > alert_radius_km * 0.85)
    )
    bearing_to_obs = base.bearing_deg(latest.latitude, latest.longitude, user_lat, user_lon)
    hdg_next = (float(heading) + turn * 5.0) % 360.0
    rotating_away = abs(base._angle_delta(hdg_next, bearing_to_obs)) > abs(base._angle_delta(float(heading), bearing_to_obs))
    turning_away = (
        abs(turn) >= 0.15
        and increasing
        and rotating_away
        and closest_h >= min(current, alert_radius_km * 1.1)
    )

    proximity3d = assess_proximity_3d(
        path=path,
        samples=recent,
        alert_radius_km=alert_radius_km,
        age_s=age,
        observer_altitude_m=user_altitude_m,
        step_s=float(step_s),
    )
    altitude_suppressed = bool(
        altitude_relevance and horizontal_enters and proximity3d.suppress_horizontal_entry
    )
    enters = horizontal_enters and not altitude_suppressed

    if prediction.already_passed:
        state, reason = (
            "Passed",
            "the aircraft was observed inside the configured radius and is now receding from its observed closest point",
        )
    elif turning_away:
        state, reason = (
            "Turning away",
            "sustained recent turn and distance trend move the aircraft away from the observer",
        )
    elif altitude_suppressed:
        state, reason = "Will not approach", proximity3d.reason
    elif enters and cpa_t <= 30:
        state, reason = (
            "Passing nearby",
            "robust projected path enters the configured radius and CPA is imminent",
        )
    elif enters:
        state, reason = "Approaching", "robust projected path enters the configured radius"
    else:
        state = "Moving away" if increasing else "Will not approach"
        reason = base._non_entering_reason(closest_h, alert_radius_km, increasing=increasing, horizon_edge=horizon_edge)

    prediction.state = state
    prediction.projected_closest_slant_km = closest_slant
    prediction.radius_entry_s = entry_t
    prediction.enters_alert_radius = enters
    prediction.turning_away = turning_away
    prediction.reason = reason
    prediction.path = path
    prediction.current_vertical_separation_m = proximity3d.current_vertical_separation_m
    prediction.projected_closest_3d_km = proximity3d.projected_closest_3d_km
    prediction.projected_closest_3d_lower_bound_km = proximity3d.projected_closest_3d_lower_bound_km
    prediction.time_to_3d_cpa_s = proximity3d.time_to_3d_cpa_s
    prediction.horizontal_at_3d_cpa_km = proximity3d.horizontal_at_3d_cpa_km
    prediction.vertical_at_3d_cpa_m = proximity3d.vertical_at_3d_cpa_m
    prediction.three_d_available = proximity3d.available
    prediction.observer_altitude_known = proximity3d.observer_altitude_known
    prediction.altitude_confidence = proximity3d.altitude_confidence
    prediction.altitude_uncertainty_m = proximity3d.altitude_uncertainty_m
    prediction.altitude_relevance_applied = altitude_suppressed
    prediction.altitude_relevance_reason = proximity3d.reason
    return prediction
