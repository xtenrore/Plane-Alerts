"""Plane Alerts v5.1 deterministic 3D proximity assessment.

This module never calls AI or network services. It consumes the already-built
projected trajectory and ADS-B altitude evidence, computes true three-dimensional
CPA when an observer elevation is known, and otherwise computes a conservative
lower bound across the full physically possible observer-elevation range.

Altitude may suppress a horizontal alert only when the evidence is trustworthy
and the conservative 3D lower bound is outside the configured radius. Missing,
malformed or discontinuous altitude always fails open to horizontal CPA.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

# Global terrestrial bounds deliberately wider than observed inhabited terrain.
# They allow safe lower-bound reasoning when a user's exact elevation is absent.
OBSERVER_ELEVATION_MIN_M = -600.0
OBSERVER_ELEVATION_MAX_M = 9000.0
AIRCRAFT_ALTITUDE_MIN_M = -1000.0
AIRCRAFT_ALTITUDE_MAX_M = 25000.0
MAX_PLAUSIBLE_VERTICAL_RATE_MPS = 120.0
BASE_BARO_UNCERTAINTY_M = 250.0


@dataclass(frozen=True, slots=True)
class Proximity3D:
    available: bool
    observer_altitude_known: bool
    current_vertical_separation_m: float | None
    projected_closest_3d_km: float | None
    projected_closest_3d_lower_bound_km: float | None
    time_to_3d_cpa_s: float | None
    horizontal_at_3d_cpa_km: float | None
    vertical_at_3d_cpa_m: float | None
    altitude_confidence: str
    altitude_uncertainty_m: float | None
    suppress_horizontal_entry: bool
    reason: str


def _number(value: Any) -> float | None:
    try:
        if value is None:
            return None
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _valid_aircraft_altitude(value: Any) -> float | None:
    number = _number(value)
    if number is None or not AIRCRAFT_ALTITUDE_MIN_M <= number <= AIRCRAFT_ALTITUDE_MAX_M:
        return None
    return number


def _valid_observer_altitude(value: Any) -> float | None:
    number = _number(value)
    if number is None or not OBSERVER_ELEVATION_MIN_M <= number <= OBSERVER_ELEVATION_MAX_M:
        return None
    return number


def altitude_history(samples: Iterable[Any]) -> tuple[str, float | None, float | None, int]:
    """What the latest reports say about the height: a problem or "", latest height, latest vertical rate, usable reports."""
    recent = list(samples)[-8:]
    if not recent:
        return "no altitude history", None, None, 0
    latest_alt = _valid_aircraft_altitude(getattr(recent[-1], "altitude_m", None))
    vr = _number(getattr(recent[-1], "vertical_rate_mps", None))
    if latest_alt is None:
        return "latest ADS-B altitude is missing or outside physical bounds", None, vr, 0
    if vr is not None and abs(vr) > MAX_PLAUSIBLE_VERTICAL_RATE_MPS:
        return "vertical-rate report is outside the v5.1 physical plausibility bound", latest_alt, vr, 0

    usable: list[tuple[float, float]] = []
    for sample in recent:
        altitude = _valid_aircraft_altitude(getattr(sample, "altitude_m", None))
        timestamp = _number(getattr(sample, "timestamp", None))
        if altitude is not None and timestamp is not None:
            usable.append((timestamp, altitude))

    for (ta, aa), (tb, ab) in zip(usable, usable[1:]):
        dt = tb - ta
        if 0.25 < dt <= 30.0:
            # Generous enough for very high-performance aircraft, but rejects
            # provider unit swaps and multi-thousand-metre ADS-B jumps.
            allowed = 300.0 + MAX_PLAUSIBLE_VERTICAL_RATE_MPS * dt
            if abs(ab - aa) > allowed:
                return "recent altitude history contains an implausible discontinuity", latest_alt, vr, 0
    return "", latest_alt, vr, len(usable)


def _altitude_quality(vr: float | None, usable: int, *, age_s: float) -> tuple[str, float]:
    uncertainty = BASE_BARO_UNCERTAINTY_M
    uncertainty += min(750.0, max(0.0, float(age_s)) * min(abs(vr or 0.0), 50.0))
    if usable < 2:
        uncertainty += 450.0
    elif usable < 3:
        uncertainty += 150.0
    if usable >= 3 and age_s <= 10.0:
        return "High", uncertainty
    if usable >= 2 and age_s <= 20.0:
        return "Medium", uncertainty
    return "Low", uncertainty


def _vertical_lower_bound_m(aircraft_altitude_m: float, observer_altitude_m: float | None, uncertainty_m: float) -> float:
    if observer_altitude_m is not None:
        separation = abs(aircraft_altitude_m - observer_altitude_m)
    elif aircraft_altitude_m < OBSERVER_ELEVATION_MIN_M:
        separation = OBSERVER_ELEVATION_MIN_M - aircraft_altitude_m
    elif aircraft_altitude_m > OBSERVER_ELEVATION_MAX_M:
        separation = aircraft_altitude_m - OBSERVER_ELEVATION_MAX_M
    else:
        separation = 0.0
    return max(0.0, separation - uncertainty_m)


def _parabolic_time(seconds: Sequence[float], slant_at: Callable[[int], float], idx: int) -> float:
    if not 0 < idx < len(seconds) - 1:
        return float(seconds[idx])
    t0, t1, t2 = (float(value) for value in seconds[idx - 1 : idx + 2])
    # Fit squared slant distance on actual timestamps so non-uniform spacing
    # (e.g., interpolated t=0 anchor or skipped altitude points) stays exact.
    y0, y1, y2 = (float(slant_at(i)) ** 2 for i in (idx - 1, idx, idx + 1))
    dt1 = t1 - t0
    dt2 = t2 - t1
    if dt1 <= 1e-6 or dt2 <= 1e-6:
        return max(0.0, t1)
    if abs(dt1 - dt2) <= 1e-3:
        denom = y0 - 2.0 * y1 + y2
        if abs(denom) <= 1e-9:
            return max(0.0, t1)
        offset = max(-1.0, min(1.0, 0.5 * (y0 - y2) / denom))
        return max(0.0, t1 + offset * dt1)
    # General 3-point Lagrange quadratic vertex
    denom = (t0 - t1) * (t0 - t2) * (t1 - t2)
    if abs(denom) <= 1e-9:
        return max(0.0, t1)
    a = (t2 * (y1 - y0) + t1 * (y0 - y2) + t0 * (y2 - y1)) / denom
    b = (t2 * t2 * (y0 - y1) + t1 * t1 * (y2 - y0) + t0 * t0 * (y1 - y2)) / denom
    if abs(a) <= 1e-9:
        return max(0.0, t1)
    vertex = -b / (2.0 * a)
    return max(0.0, min(t2, max(t0, vertex)))


def assess_proximity_3d(
    *,
    path: Iterable[Any],
    samples: Iterable[Any],
    alert_radius_km: float,
    age_s: float,
    observer_altitude_m: float | None,
    step_s: float,
) -> Proximity3D:
    del step_s
    points = list(path)
    return assess_way_3d(
        [float(getattr(point, "seconds", 0.0)) for point in points],
        [float(getattr(point, "horizontal_km", 0.0)) for point in points],
        [_valid_aircraft_altitude(getattr(point, "altitude_m", None)) for point in points],
        lambda i: float(getattr(points[i], "slant_km", 0.0)),
        history=altitude_history(samples), alert_radius_km=alert_radius_km, age_s=age_s, observer_altitude_m=observer_altitude_m,
    )


def assess_way_3d(
    seconds: Sequence[float],
    horizontals: Sequence[float],
    altitudes: Sequence[float | None],
    slant_at: Callable[[int], float],
    *,
    history: tuple[str, float | None, float | None, int],
    alert_radius_km: float,
    age_s: float,
    observer_altitude_m: float | None,
) -> Proximity3D:
    """The assessment on plain numbers. Altitudes outside the physical bounds must be None already."""
    problem, latest_alt, vr, usable = history
    observer_alt = _valid_observer_altitude(observer_altitude_m)
    observer_known = observer_alt is not None
    if problem or not seconds:
        confidence, uncertainty = ("Unavailable", None) if problem else _altitude_quality(vr, usable, age_s=age_s)
        return Proximity3D(
            False, observer_known, None, None, None, None, None, None,
            confidence, uncertainty, False,
            f"3D relevance unavailable: {problem or 'altitude evidence passed physical and continuity checks'}; horizontal CPA retained",
        )
    confidence, uncertainty_m = _altitude_quality(vr, usable, age_s=age_s)
    if None in altitudes:
        kept = [i for i, altitude in enumerate(altitudes) if altitude is not None]
        if not kept:
            return Proximity3D(
                False, observer_known, None, None, None, None, None, None,
                "Unavailable", None, False,
                "3D relevance unavailable: projected altitude is missing or malformed; horizontal CPA retained",
            )
        first_alt = altitudes[0]
        seconds, horizontals, altitudes = ([values[i] for i in kept] for values in (seconds, horizontals, altitudes))
        slant_of_all = slant_at
        slant_at = lambda i: slant_of_all(kept[i])  # noqa: E731
    else:
        first_alt = altitudes[0]

    vr_abs = min(abs(vr or 0.0), 35.0)
    # Horizon-dependent vertical uncertainty: steady level cruise retains tight
    # altitude bounds, while active climbs/descents widen uncertainty over time
    # so level-offs don't get falsely 3D-suppressed.
    growth, most = (0.5 + 0.55 * vr_abs, 2200.0) if vr_abs >= 1.5 else (0.45, 450.0)
    # Never let a descending projection dive underground below a known observer elevation.
    keep_above_ground = observer_known and latest_alt is not None and latest_alt >= observer_alt

    def heights(i: int) -> tuple[float, float]:
        """Slant distance at least and exactly, with the vertical part of the latter in metres."""
        altitude = altitudes[i]
        if keep_above_ground and altitude < observer_alt:
            altitude = observer_alt
        horizontal = max(0.0, horizontals[i])
        uncertain_m = uncertainty_m + min(most, max(0.0, seconds[i]) * growth)
        at_least = math.hypot(horizontal, _vertical_lower_bound_m(altitude, observer_alt, uncertain_m) / 1000.0)
        if not observer_known:
            return at_least, math.inf
        return at_least, math.hypot(horizontal, abs(altitude - observer_alt) / 1000.0)

    # No slant distance is shorter than its horizontal part. So only points that are horizontally closer than the best
    # slant distance can be better, and those are few.
    nearest = min(range(len(horizontals)), key=horizontals.__getitem__)
    lower_min, exact_min = heights(nearest)
    reach = (max(lower_min, exact_min) if observer_known else lower_min) * (1.0 + 1e-9)
    lower_min = exact_min = math.inf
    exact_idx = 0
    for i, horizontal in enumerate(horizontals):
        if horizontal <= reach:
            at_least, exactly = heights(i)
            if at_least < lower_min:
                lower_min = at_least
            if exactly < exact_min:
                exact_min, exact_idx = exactly, i

    exact_t = exact_horizontal = exact_vertical = current_vertical = None
    if observer_known:
        altitude = altitudes[exact_idx]
        exact_vertical = abs((observer_alt if keep_above_ground and altitude < observer_alt else altitude) - observer_alt)
        exact_horizontal = float(horizontals[exact_idx])
        exact_t = _parabolic_time(seconds, slant_at, exact_idx)
        if first_alt is not None:
            current_vertical = abs(first_alt - observer_alt)

    # One altitude point is useful diagnostically but must never suppress.
    suppress = (
        confidence in {"High", "Medium"}
        and lower_min > float(alert_radius_km) + 0.05
    )
    if suppress:
        reason = (
            f"conservative 3D CPA lower bound {lower_min:.2f} km remains outside "
            f"the {float(alert_radius_km):.2f} km alert radius despite altitude uncertainty"
        )
    elif observer_known:
        reason = "true 3D CPA is available; altitude evidence does not safely exclude the horizontal approach"
    else:
        reason = (
            "observer elevation is unknown; v5.1 used a global terrain envelope and retained horizontal CPA "
            "unless the conservative 3D lower bound proved the pass outside the radius"
        )

    return Proximity3D(
        True,
        observer_known,
        current_vertical,
        exact_min if observer_known else None,
        lower_min,
        exact_t,
        exact_horizontal,
        exact_vertical,
        confidence,
        uncertainty_m,
        suppress,
        reason,
    )
