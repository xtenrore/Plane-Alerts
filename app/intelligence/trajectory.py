"""Plane Alerts deterministic trajectory / CPA intelligence.

The predictor deliberately favours stable observed motion over single-feed spikes.
Destination/airport data is never used to decide whether an aircraft approaches
an observer. v5.1 retains horizontal CPA as an explicit fallback while adding
uncertainty-aware 3D relevance through deterministic altitude evidence.
"""
from __future__ import annotations

import math
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from statistics import median
from typing import Iterable

from app.intelligence.proximity3d_v51 import assess_proximity_3d

EARTH_RADIUS_KM = 6371.0088
KNOTS_TO_KM_S = 0.0005144444444444444
_MAX_CONTIGUOUS_GAP_S = 22.0
# Up to this long when the aircraft is where its last speed and heading had to bring it.
_MAX_STEADY_GAP_S = 45.0
_RECENT_MODEL_WINDOW_S = 75.0
_TURN_DECAY_S = 45.0
_ACCEL_DECAY_S = 20.0
# Climbs and descents last many minutes, so the rate fades out slowly (measured on recorded tracks).
_VR_DECAY_S = 600.0


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _relative_air_density(altitude_m: float) -> float:
    """Air density as a share of sea level, standard atmosphere up to the tropopause."""
    return (1.0 - 2.25577e-5 * _clamp(altitude_m, 0.0, 11000.0)) ** 4.2559


def speed_after_altitude_change(speed_kts: float, from_altitude_m: float, to_altitude_m: float) -> float:
    """Ground speed after a climb or descent flown at the same indicated airspeed.

    Crews hold indicated airspeed, so the real speed falls on the way down as the air gets denser
    and rises on the way up. Ignoring that made distant arrivals look a minute early.
    """
    return speed_kts * math.sqrt(_relative_air_density(from_altitude_m) / _relative_air_density(to_altitude_m))


def _angle_delta(a: float, b: float) -> float:
    return (a - b + 180.0) % 360.0 - 180.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def project_point(lat: float, lon: float, distance_km: float, bearing: float) -> tuple[float, float]:
    if distance_km == 0:
        return lat, lon
    p1 = math.radians(lat)
    l1 = math.radians(lon)
    b = math.radians(bearing)
    d = distance_km / EARTH_RADIUS_KM
    sin_p2 = _clamp(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b), -1.0, 1.0)
    p2 = math.asin(sin_p2)
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540.0) % 360.0 - 180.0


@dataclass(slots=True)
class HistorySample:
    timestamp: float
    latitude: float
    longitude: float
    altitude_m: float | None = None
    speed_kts: float | None = None
    heading_deg: float | None = None
    vertical_rate_mps: float | None = None
    position_age_s: float = 0.0
    on_ground: bool | None = None


@dataclass(slots=True)
class ProjectedPoint:
    seconds: float
    latitude: float
    longitude: float
    horizontal_km: float
    slant_km: float
    altitude_m: float | None
    heading_deg: float


@dataclass(slots=True)
class TrajectoryPrediction:
    state: str
    confidence: str
    confidence_score: float
    current_distance_km: float
    current_slant_km: float | None
    distance_trend_km_s: float | None
    projected_closest_km: float
    projected_closest_slant_km: float | None
    time_to_cpa_s: float | None
    radius_entry_s: float | None
    enters_alert_radius: bool
    already_passed: bool
    turning_away: bool
    stale: bool
    turn_rate_deg_s: float
    acceleration_kts_s: float
    heading_stability_deg: float | None
    speed_stability_kts: float | None
    reason: str
    path: list[ProjectedPoint] = field(default_factory=list)
    current_vertical_separation_m: float | None = None
    projected_closest_3d_km: float | None = None
    projected_closest_3d_lower_bound_km: float | None = None
    time_to_3d_cpa_s: float | None = None
    horizontal_at_3d_cpa_km: float | None = None
    vertical_at_3d_cpa_m: float | None = None
    three_d_available: bool = False
    observer_altitude_known: bool = False
    altitude_confidence: str = "Unavailable"
    altitude_uncertainty_m: float | None = None
    altitude_relevance_applied: bool = False
    altitude_relevance_reason: str = ""
    v46_diagnostics: object | None = None  # read it with prediction_v46.diagnostics_for


class TrajectoryHistoryStore:
    """Bounded rolling history with a generous physical outlier gate.

    Multiple public ADS-B feeds can briefly disagree on the same ICAO24. A bad
    single point must never become the seed for a completely different CPA.
    """
    def __init__(self, max_age_s: float = 120.0, max_samples: int = 64, max_aircraft: int = 8192) -> None:
        self.max_age_s = max_age_s
        self.max_samples = max_samples
        self.max_aircraft = max_aircraft
        self._data: dict[str, deque[HistorySample]] = defaultdict(lambda: deque(maxlen=max_samples))
        self._pending_recovery: dict[str, list[HistorySample]] = {}

    @staticmethod
    def transition_is_plausible(previous: HistorySample, sample: HistorySample) -> bool:
        dt = sample.timestamp - previous.timestamp
        if dt < -0.25:
            return False
        if dt <= 0.25:
            return haversine_km(previous.latitude, previous.longitude, sample.latitude, sample.longitude) <= 1.25
        distance = haversine_km(previous.latitude, previous.longitude, sample.latitude, sample.longitude)
        return distance <= 0.8 + 0.70 * dt

    def add(self, icao24: str, sample: HistorySample) -> list[HistorySample]:
        key = (icao24 or "").lower().strip()
        if not key:
            return [sample]
        if key not in self._data and len(self._data) >= self.max_aircraft:
            evicted = next(iter(self._data))
            self._data.pop(evicted, None)
            self._pending_recovery.pop(evicted, None)
        q = self._data[key]
        # Expire aged entries before plausibility gating so a stale poisoned first
        # sample cannot lock out fresh observations for 240s.
        cutoff = sample.timestamp - self.max_age_s
        while q and q[0].timestamp < cutoff:
            q.popleft()
        if q and not self.transition_is_plausible(q[-1], sample):
            pending = self._pending_recovery.get(key, [])
            if pending and self.transition_is_plausible(pending[-1], sample) and (sample.timestamp - pending[-1].timestamp) >= 0.5:
                pending.append(sample)
            else:
                pending = [sample]
            # If 2 consecutive incoming samples are mutually plausible with each
            # other (and only conflict with a poisoned short history), recover the
            # track instead of blacking out the aircraft for up to 4 minutes.
            if len(pending) >= 2 and (len(q) <= 2 or len(pending) >= 3):
                q.clear()
                for item in pending:
                    q.append(item)
                self._pending_recovery.pop(key, None)
                return list(q)
            self._pending_recovery[key] = pending[-3:]
            return list(q)
        self._pending_recovery.pop(key, None)
        if not q or sample.timestamp > q[-1].timestamp + 0.15:
            q.append(sample)
        elif sample.timestamp >= q[-1].timestamp - 0.25:
            # Accept small plausible cross-provider jitter without breaking monotonicity
            # (only replace q[-1] if it stays >= q[-2].timestamp when len(q) >= 2).
            if len(q) == 1 or sample.timestamp >= q[-2].timestamp:
                q[-1] = sample
        while q and q[0].timestamp < cutoff:
            q.popleft()
        return list(q)

    def get(self, icao24: str) -> list[HistorySample]:
        return list(self._data.get((icao24 or "").lower().strip(), ()))

    def prune(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        cutoff = now - self.max_age_s * 2
        for key in list(self._data):
            q = self._data[key]
            while q and q[0].timestamp < cutoff:
                q.popleft()
            if not q:
                self._data.pop(key, None)


def _flew_straight_on(before: HistorySample, after: HistorySample) -> bool:
    """Whether nothing happened between two reports: same heading, same speed, and the place that follows from them."""
    if None in (before.heading_deg, after.heading_deg, before.speed_kts, after.speed_kts):
        return False
    if abs(_angle_delta(after.heading_deg, before.heading_deg)) > 5.0 or abs(after.speed_kts - before.speed_kts) > 25.0:
        return False
    way_km = before.speed_kts * KNOTS_TO_KM_S * (after.timestamp - before.timestamp)
    expected = project_point(before.latitude, before.longitude, way_km, before.heading_deg)
    return haversine_km(*expected, after.latitude, after.longitude) <= 0.3 + 0.08 * way_km


def _contiguous_recent(samples: list[HistorySample]) -> list[HistorySample]:
    if not samples:
        return []
    latest_t = samples[-1].timestamp
    kept = [samples[-1]]
    for item in reversed(samples[:-1]):
        gap_s = kept[0].timestamp - item.timestamp
        if gap_s > _MAX_CONTIGUOUS_GAP_S and not (gap_s <= _MAX_STEADY_GAP_S and _flew_straight_on(item, kept[0])):
            break
        if latest_t - item.timestamp > _RECENT_MODEL_WINDOW_S:
            break
        if not TrajectoryHistoryStore.transition_is_plausible(item, kept[0]):
            break
        kept.insert(0, item)
    return kept


def _robust_angle(values: list[float]) -> float | None:
    if not values:
        return None
    ref = values[-1] % 360.0
    unwrapped = [ref + _angle_delta(v % 360.0, ref) for v in values]
    return median(unwrapped) % 360.0


def _series_heading(samples: list[HistorySample]) -> list[float]:
    values = [float(s.heading_deg) % 360.0 for s in samples if s.heading_deg is not None]
    if len(values) >= 2:
        return values
    out: list[float] = []
    for a, b in zip(samples, samples[1:]):
        if haversine_km(a.latitude, a.longitude, b.latitude, b.longitude) > 0.02:
            out.append(bearing_deg(a.latitude, a.longitude, b.latitude, b.longitude))
    return out


def _heading_spread(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    ref = _robust_angle(values)
    assert ref is not None
    diffs = [_angle_delta(v, ref) for v in values]
    mean = sum(diffs) / len(diffs)
    return math.sqrt(sum((d - mean) ** 2 for d in diffs) / len(diffs))


def _turn_rate(samples: list[HistorySample]) -> float:
    rates: list[float] = []
    usable = [s for s in samples if s.heading_deg is not None]
    for a, b in zip(usable, usable[1:]):
        dt = b.timestamp - a.timestamp
        if 0.75 <= dt <= 20:
            r = _angle_delta(float(b.heading_deg), float(a.heading_deg)) / dt
            if abs(r) <= 8.0:
                rates.append(r)
    if len(rates) < 2:
        # Never project a turn curve from a single noisy 2-sample heading delta.
        return 0.0
    # Immediate roll-out detection: once the aircraft has flown straight over the
    # trailing interval(s), stop carrying stale turn curvature from 15-30s ago.
    if abs(rates[-1]) < 0.10 and (len(rates) >= 2 and abs(rates[-2]) < 0.15):
        return 0.0
    if len(rates) >= 3 and abs(rates[-1]) < 0.08:
        return 0.0
    recent = rates[-4:]
    # Require trailing-interval sign consistency so opposite-sign jitter cancels out
    # while genuine Rate-1 (3.0 deg/s) turn entries respond promptly.
    if abs(rates[-1]) >= 0.10 and abs(rates[-2]) >= 0.10 and (rates[-1] * rates[-2] > 0):
        sign = 1.0 if rates[-1] > 0 else -1.0
        aligned = [r for r in recent if r * sign > 0]
        if len(aligned) >= 2:
            return _clamp(median(aligned), -4.0, 4.0)
    meaningful = [r for r in rates[-7:] if abs(r) >= 0.04]
    if len(meaningful) >= 3:
        positive = sum(r > 0 for r in meaningful)
        negative = len(meaningful) - positive
        if max(positive, negative) / len(meaningful) < 0.67:
            return 0.0
    return _clamp(median(recent), -4.0, 4.0)


def _smoothed_vertical_rate_mps(samples: list[HistorySample]) -> float:
    """Return a spike-resistant recent vertical rate in m/s."""
    usable = [
        float(s.vertical_rate_mps)
        for s in samples[-5:]
        if s.vertical_rate_mps is not None and math.isfinite(float(s.vertical_rate_mps)) and abs(float(s.vertical_rate_mps)) <= 35.0
    ]
    if usable:
        return _clamp(median(usable), -25.0, 25.0)
    # Fallback to finite-difference altitude change when vertical_rate_mps is missing
    alt_samples = [s for s in samples[-5:] if s.altitude_m is not None]
    if len(alt_samples) >= 2:
        dt = alt_samples[-1].timestamp - alt_samples[0].timestamp
        if dt >= 2.0:
            return _clamp((float(alt_samples[-1].altitude_m) - float(alt_samples[0].altitude_m)) / dt, -25.0, 25.0)
    return 0.0


def _acceleration(samples: list[HistorySample]) -> float:
    vals = [s for s in samples if s.speed_kts is not None]
    rates: list[float] = []
    for a, b in zip(vals, vals[1:]):
        dt = b.timestamp - a.timestamp
        if 0.75 <= dt <= 20:
            rate = (float(b.speed_kts) - float(a.speed_kts)) / dt
            if abs(rate) <= 4.0:
                rates.append(rate)
    if not rates:
        return 0.0
    return _clamp(median(rates[-5:]), -1.5, 1.5)


def _speed_spread(samples: list[HistorySample]) -> float | None:
    values = [float(s.speed_kts) for s in samples if s.speed_kts is not None]
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def _distance_trend(samples: list[HistorySample], user_lat: float, user_lon: float) -> float | None:
    if len(samples) < 2:
        return None
    recent = samples[-min(7, len(samples)):]
    pairs: list[float] = []
    for a, b in zip(recent, recent[1:]):
        dt = b.timestamp - a.timestamp
        if dt > 0.5:
            da = haversine_km(a.latitude, a.longitude, user_lat, user_lon)
            db = haversine_km(b.latitude, b.longitude, user_lat, user_lon)
            rate = (db - da) / dt
            if abs(rate) <= 0.8:
                pairs.append(rate)
    return median(pairs) if pairs else None


def _observed_passed(
    samples: list[HistorySample],
    user_lat: float,
    user_lon: float,
    alert_radius_km: float,
    trend: float | None,
) -> bool:
    """Require an actual radius observation before declaring a completed pass."""
    if len(samples) < 2 or trend is None or trend <= 0.002:
        return False
    distances = [haversine_km(s.latitude, s.longitude, user_lat, user_lon) for s in samples]
    closest = min(distances)
    if closest > float(alert_radius_km):
        return False
    current = distances[-1]
    return current - closest >= max(0.15, float(alert_radius_km) * 0.01)


def _motion_heading(samples: list[HistorySample]) -> float | None:
    if len(samples) < 2:
        return None
    latest = samples[-1]
    # Iterate newest-to-oldest so we measure the shortest valid recent motion
    # baseline (5-10s), NOT a 35-75s stale chord from samples[0]!
    for older in reversed(samples[:-1]):
        dt = latest.timestamp - older.timestamp
        distance = haversine_km(older.latitude, older.longitude, latest.latitude, latest.longitude)
        if dt >= 3.0 and distance >= 0.12:
            return bearing_deg(older.latitude, older.longitude, latest.latitude, latest.longitude)
    return None


def _estimate_speed_heading(samples: list[HistorySample]) -> tuple[float | None, float | None]:
    latest = samples[-1]
    speed_values = [float(s.speed_kts) for s in samples[-7:] if s.speed_kts is not None and 20 <= float(s.speed_kts) <= 1400]
    recent_speeds = speed_values[-3:]
    if len(recent_speeds) >= 2 and (max(recent_speeds) - min(recent_speeds)) <= 35.0:
        speed = median(recent_speeds)
    else:
        speed = median(speed_values) if speed_values else latest.speed_kts

    heading_values = [float(s.heading_deg) % 360.0 for s in samples[-7:] if s.heading_deg is not None]
    recent_headings = heading_values[-3:]
    heading = _robust_angle(recent_headings) if recent_headings else None
    motion = _motion_heading(samples[-8:])

    # If the aircraft is actively turning smoothly across the last 3 samples
    # (consistent direction without a single wild spike), anchor on latest.heading_deg
    # instead of lagging 15-30 deg behind with an older median.
    if len(recent_headings) >= 3 and latest.heading_deg is not None:
        d1 = _angle_delta(recent_headings[-2], recent_headings[-3])
        d2 = _angle_delta(recent_headings[-1], recent_headings[-2])
        if (d1 * d2 > 0) and (abs(d1) >= 2.0 and abs(d2) >= 2.0) and (abs(d1) <= 45.0 and abs(d2) <= 45.0):
            heading = float(latest.heading_deg) % 360.0
        elif abs(d2) < 3.0:
            # Rolled out straight over the last interval — trust the live straight heading
            heading = float(latest.heading_deg) % 360.0

    if (speed is None or speed < 20) and len(samples) >= 2:
        a, b = samples[-2], samples[-1]
        dt = b.timestamp - a.timestamp
        dist = haversine_km(a.latitude, a.longitude, b.latitude, b.longitude)
        if dt > 0 and dist > 0.005:
            speed = dist / dt / KNOTS_TO_KM_S

    if motion is not None:
        if heading is None:
            heading = motion
        else:
            disagreement = abs(_angle_delta(heading, motion))
            # Only let the position chord override reported track when heading is
            # genuinely corrupted/stuck (large persistent disagreement with short
            # recent motion AND not simply a smooth active turn).
            if disagreement > 35.0 and len(samples) >= 3:
                heading = motion
            elif disagreement <= 15.0:
                # Lightly blend recent track with short-baseline motion (75% heading / 25% motion)
                heading = (heading + 0.25 * _angle_delta(motion, heading)) % 360.0
    return speed, heading


def _non_entering_reason(
    closest_h: float,
    alert_radius_km: float,
    *,
    increasing: bool,
    horizon_edge: bool,
) -> str:
    if closest_h > alert_radius_km:
        return f"projected closest pass remains outside {alert_radius_km:.1f} km"
    if horizon_edge:
        return f"marginal approach near {alert_radius_km:.1f} km at projection horizon"
    if increasing:
        return f"aircraft is moving away after passing inside {alert_radius_km:.1f} km"
    return f"aircraft is already at or past closest approach inside {alert_radius_km:.1f} km"


def predict_trajectory(
    samples: Iterable[HistorySample],
    user_lat: float,
    user_lon: float,
    alert_radius_km: float,
    *,
    now: float | None = None,
    user_altitude_m: float | None = None,
    max_horizon_s: int = 900,
    step_s: int = 3,
    altitude_relevance: bool = True,
) -> TrajectoryPrediction:
    raw_samples = sorted(list(samples), key=lambda s: s.timestamp)
    if not raw_samples:
        raise ValueError("at least one trajectory sample is required")
    samples = _contiguous_recent(raw_samples)
    latest = samples[-1]
    now = time.time() if now is None else now
    age = max(float(latest.position_age_s or 0.0), now - latest.timestamp)
    stale = age > 30.0
    current = haversine_km(latest.latitude, latest.longitude, user_lat, user_lon)

    nominal_observer_altitude_m = float(user_altitude_m) if user_altitude_m is not None else 0.0
    cur_slant = (
        math.hypot(current, abs(float(latest.altitude_m) - nominal_observer_altitude_m) / 1000.0)
        if latest.altitude_m is not None
        else None
    )
    speed, heading = _estimate_speed_heading(samples)
    trend = _distance_trend(samples, user_lat, user_lon)
    headings = _series_heading(samples[-12:])
    h_spread = _heading_spread(headings)
    s_spread = _speed_spread(samples[-12:])
    turn = _turn_rate(samples[-12:])
    accel = _acceleration(samples[-8:])

    if stale or speed is None or heading is None or speed < 20:
        reason = "ADS-B position is stale" if stale else "insufficient speed/heading data"
        return TrajectoryPrediction(
            "Prediction uncertain", "Uncertain", 0.15, current, cur_slant, trend,
            current, cur_slant, None, None, False, False, False, stale, turn,
            accel, h_spread, s_spread, reason, [],
        )

    speed_km_s = speed * KNOTS_TO_KM_S
    dynamic = int(current / max(speed_km_s, 1e-6) * 1.30 + 45)
    horizon = min(max_horizon_s, max(180, dynamic))
    vr = _smoothed_vertical_rate_mps(samples)
    curr_lat, curr_lon, curr_heading, altitude = latest.latitude, latest.longitude, heading % 360.0, latest.altitude_m
    projected_speed = float(speed)
    path: list[ProjectedPoint] = []
    closest_h, closest_slant, cpa_t = current, cur_slant, 0.0
    entry_t: float | None = 0.0 if current <= alert_radius_km else None

    for t in range(0, horizon + 1, step_s):
        if t > 0:
            accel_factor = max(0.0, 1.0 - (t - step_s) / _ACCEL_DECAY_S)
            projected_speed = max(20.0, projected_speed + accel * accel_factor * step_s)
            curr_lat, curr_lon = project_point(curr_lat, curr_lon, projected_speed * KNOTS_TO_KM_S * step_s, curr_heading)
            turn_factor = max(0.0, 1.0 - (t - step_s) / _TURN_DECAY_S)
            curr_heading = (curr_heading + turn * turn_factor * step_s) % 360.0
            if altitude is not None:
                vr_factor = max(0.0, 1.0 - (t - step_s) / _VR_DECAY_S)
                next_alt = altitude + vr * vr_factor * step_s
                next_alt = max(0.0, next_alt) if vr < 0 else min(15500.0, next_alt)
                projected_speed = max(20.0, speed_after_altitude_change(projected_speed, altitude, next_alt))
                altitude = next_alt
        horizontal = haversine_km(curr_lat, curr_lon, user_lat, user_lon)
        slant = (
            math.hypot(horizontal, abs(float(altitude) - nominal_observer_altitude_m) / 1000.0)
            if altitude is not None
            else horizontal
        )
        path.append(ProjectedPoint(float(t), curr_lat, curr_lon, horizontal, slant, altitude, curr_heading))
        if horizontal < closest_h:
            closest_h, closest_slant, cpa_t = horizontal, slant, float(t)
        if entry_t is None and horizontal <= alert_radius_km:
            entry_t = float(t)

    idx = min(range(len(path)), key=lambda i: path[i].horizontal_km)
    if 0 < idx < len(path) - 1:
        y1, y2, y3 = path[idx - 1].horizontal_km, path[idx].horizontal_km, path[idx + 1].horizontal_km
        denom = y1 - 2 * y2 + y3
        if abs(denom) > 1e-9:
            offset = _clamp(0.5 * (y1 - y3) / denom, -1.0, 1.0)
            cpa_t = max(0.0, path[idx].seconds + offset * step_s)

    increasing = trend is not None and trend > 0.002
    already_passed = _observed_passed(samples, user_lat, user_lon, alert_radius_km, trend)
    horizon_edge = cpa_t >= horizon - step_s
    horizontal_enters = closest_h <= alert_radius_km and cpa_t > 0 and not stale and not (horizon_edge and closest_h > alert_radius_km * 0.85)
    bearing_to_obs = bearing_deg(latest.latitude, latest.longitude, user_lat, user_lon)
    hdg_next = (float(heading) + turn * 5.0) % 360.0
    rotating_away = abs(_angle_delta(hdg_next, bearing_to_obs)) > abs(_angle_delta(float(heading), bearing_to_obs))
    turning_away = (
        abs(turn) >= 0.15
        and increasing
        and rotating_away
        and closest_h >= min(current, alert_radius_km * 1.1)
    )

    proximity3d = assess_proximity_3d(
        path=path,
        samples=samples,
        alert_radius_km=alert_radius_km,
        age_s=age,
        observer_altitude_m=user_altitude_m,
        step_s=float(step_s),
    )
    altitude_suppressed = bool(altitude_relevance and horizontal_enters and proximity3d.suppress_horizontal_entry)
    enters = horizontal_enters and not altitude_suppressed

    score = 0.30 + min(0.22, max(0, len(samples) - 1) * 0.035) + 0.16 * (1.0 - _clamp(age / 20.0, 0.0, 1.0))
    if h_spread is not None:
        score += 0.14 * (1.0 - _clamp(h_spread / 18.0, 0.0, 1.0))
    if s_spread is not None:
        score += 0.08 * (1.0 - _clamp(s_spread / 35.0, 0.0, 1.0))
    score -= 0.10 * _clamp(abs(turn), 0.0, 1.0) + 0.06 * _clamp(abs(accel) / 1.5, 0.0, 1.0) + 0.14 * _clamp(cpa_t / max_horizon_s, 0.0, 1.0)
    if len(samples) < 3:
        score -= 0.10
        # One or two points can only extrapolate the feed-reported vector; they
        # do not yet establish a stable observed track. Keep an out-of-radius
        # predictive candidate below the default Low alert threshold until a
        # third contiguous observation confirms the motion. Direct physical
        # presence inside the configured radius is intentionally exempt.
        if current > alert_radius_km:
            score = min(score, 0.35)
    if horizon_edge:
        score -= 0.10
    score = _clamp(min(score, 0.25) if stale else score, 0.0, 0.98)
    confidence = "High" if score >= 0.78 else "Medium" if score >= 0.58 else "Low" if score >= 0.36 else "Uncertain"

    if stale:
        state, reason = "Prediction uncertain", "ADS-B position is stale"
    elif already_passed:
        state, reason = "Passed", "the aircraft was observed inside the configured radius and is now receding from its observed closest point"
    elif turning_away:
        state, reason = "Turning away", "sustained recent turn and distance trend move the aircraft away from the observer"
    elif altitude_suppressed:
        state, reason = "Will not approach", proximity3d.reason
    elif enters and cpa_t <= 30:
        state, reason = "Passing nearby", "robust projected path enters the configured radius and CPA is imminent"
    elif enters:
        state, reason = "Approaching", "robust projected path enters the configured radius"
    elif increasing:
        state = "Moving away"
        reason = _non_entering_reason(
            closest_h, alert_radius_km, increasing=True, horizon_edge=horizon_edge
        )
    else:
        state = "Will not approach"
        reason = _non_entering_reason(
            closest_h, alert_radius_km, increasing=False, horizon_edge=horizon_edge
        )

    prediction = TrajectoryPrediction(
        state, confidence, score, current, cur_slant, trend, closest_h,
        closest_slant, cpa_t, entry_t, enters, already_passed, turning_away,
        stale, turn, accel, h_spread, s_spread, reason, path,
    )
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
