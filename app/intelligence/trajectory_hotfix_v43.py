"""Numerical trajectory hotfixes backed by Prediction Lab evidence.

v4.2's predictor applies each acceleration increment at the start of a 3-second
projection step. That biases travelled distance and therefore CPA/ETA. Keep the
existing robust sample filtering/confidence model, but recompute the projected
path with midpoint (second-order) speed/heading integration.
"""
from __future__ import annotations

from dataclasses import replace
import math
import time
from typing import Any, Iterable, Iterator

from app.intelligence import trajectory as t, trajectory_scale_v53 as shared
from app.intelligence.midpoint_scale_v53 import shared_midpoint_way
from app.intelligence.proximity3d_v51 import altitude_history, assess_way_3d
from app.intelligence.way_ahead import PathAhead

_ORIGINAL_PREDICT = t.predict_trajectory
_INSTALLED = False


def _midpoint_motion_step(
    speed_kts: float,
    heading_deg: float,
    *,
    acceleration_kts_s: float,
    turn_rate_deg_s: float,
    acceleration_factor: float,
    turn_factor: float,
    step_s: float,
) -> tuple[float, float, float, float]:
    """Return next speed/heading plus midpoint speed/heading for one step."""
    next_speed = max(
        20.0,
        float(speed_kts)
        + float(acceleration_kts_s) * float(acceleration_factor) * float(step_s),
    )
    next_heading = (
        float(heading_deg)
        + float(turn_rate_deg_s) * float(turn_factor) * float(step_s)
    ) % 360.0
    midpoint_speed = (float(speed_kts) + next_speed) / 2.0
    midpoint_heading = (
        float(heading_deg)
        + 0.5 * t._angle_delta(next_heading, float(heading_deg))
    ) % 360.0
    return next_speed, next_heading, midpoint_speed, midpoint_heading


def _interpolate_point_at_now(
    shifted_all: list[t.ProjectedPoint],
    observer_altitude_m: float,
) -> t.ProjectedPoint | None:
    """Return an interpolated ProjectedPoint at exact seconds == 0.0."""
    if not shifted_all:
        return None
    if shifted_all[0].seconds >= 0.0:
        return None
    for prev_pt, curr_pt in zip(shifted_all, shifted_all[1:]):
        if prev_pt.seconds <= 0.0 <= curr_pt.seconds:
            if abs(curr_pt.seconds) <= 1e-6:
                return None
            dt = curr_pt.seconds - prev_pt.seconds
            frac = (0.0 - prev_pt.seconds) / dt if dt > 1e-9 else 0.0
            lat = prev_pt.latitude + frac * (curr_pt.latitude - prev_pt.latitude)
            dlon = ((curr_pt.longitude - prev_pt.longitude + 180.0) % 360.0) - 180.0
            lon = ((prev_pt.longitude + frac * dlon + 180.0) % 360.0) - 180.0
            horiz = prev_pt.horizontal_km + frac * (curr_pt.horizontal_km - prev_pt.horizontal_km)
            alt = None
            if prev_pt.altitude_m is not None and curr_pt.altitude_m is not None:
                alt = prev_pt.altitude_m + frac * (curr_pt.altitude_m - prev_pt.altitude_m)
            slant = (
                math.hypot(horiz, abs(float(alt) - observer_altitude_m) / 1000.0)
                if alt is not None
                else prev_pt.slant_km + frac * (curr_pt.slant_km - prev_pt.slant_km)
            )
            hdg = (prev_pt.heading_deg + frac * t._angle_delta(curr_pt.heading_deg, prev_pt.heading_deg)) % 360.0
            return t.ProjectedPoint(0.0, lat, lon, horiz, slant, alt, hdg)
    return None


def _interpolate_at_now(
    shifted_all: list[t.ProjectedPoint],
    fallback_distance_km: float,
    fallback_slant_km: float | None,
    observer_altitude_m: float,
) -> tuple[float, float | None]:
    """Interpolate horizontal and slant distance at effective_now (seconds == 0.0)."""
    if not shifted_all:
        return fallback_distance_km, fallback_slant_km
    if shifted_all[0].seconds >= 0.0:
        slant = shifted_all[0].slant_km if fallback_slant_km is not None else None
        return shifted_all[0].horizontal_km, slant
    for prev_pt, curr_pt in zip(shifted_all, shifted_all[1:]):
        if prev_pt.seconds <= 0.0 <= curr_pt.seconds:
            dt = curr_pt.seconds - prev_pt.seconds
            frac = (0.0 - prev_pt.seconds) / dt if dt > 1e-9 else 0.0
            horiz = prev_pt.horizontal_km + frac * (curr_pt.horizontal_km - prev_pt.horizontal_km)
            if fallback_slant_km is None:
                return horiz, None
            if prev_pt.altitude_m is not None and curr_pt.altitude_m is not None:
                alt = prev_pt.altitude_m + frac * (curr_pt.altitude_m - prev_pt.altitude_m)
                return horiz, math.hypot(horiz, abs(float(alt) - observer_altitude_m) / 1000.0)
            return horiz, prev_pt.slant_km + frac * (curr_pt.slant_km - prev_pt.slant_km)
    last = shifted_all[-1]
    return last.horizontal_km, (last.slant_km if fallback_slant_km is not None else None)


class _Slants:
    """Distances through the air to each point, one after the other when the path is made."""

    __slots__ = ("_horizontals", "_altitudes", "_ground_m")

    def __init__(self, horizontals: list[float], altitudes: Any, ground_m: float) -> None:
        self._horizontals, self._altitudes, self._ground_m = horizontals, altitudes, ground_m

    def __iter__(self) -> Iterator[float]:
        for horizontal, altitude in zip(self._horizontals, self._altitudes):
            yield math.hypot(horizontal, abs(altitude - self._ground_m) / 1000.0) if altitude is not None else horizontal


def _refined_entry(seconds: list[float], horizontals: list[float], radius_km: float, fallback_s: float) -> float:
    """When the aircraft crosses the radius, between two points of the path (``eta_cpa_v6.refine_age_aware_radius_entry_s``)."""
    for i, horizontal in enumerate(horizontals):
        if horizontal <= radius_km:
            if i == 0:
                break
            h0, t0, t1 = horizontals[i - 1], seconds[i - 1], seconds[i]
            dh, dt = h0 - horizontal, t1 - t0
            if dh > 1e-6 and dt >= 0.0:
                return round(max(0.0, t0 + max(0.0, min(1.0, (h0 - radius_km) / dh)) * dt), 3)
            return round(max(0.0, t1), 3)
    return fallback_s


def predict_trajectory_v43(
    samples: Iterable[t.HistorySample],
    user_lat: float,
    user_lon: float,
    alert_radius_km: float,
    *,
    now: float | None = None,
    user_altitude_m: float | None = None,
    altitude_relevance: bool = True,
    max_horizon_s: int = 900,
    step_s: int = 3,
) -> t.TrajectoryPrediction:
    effective_now = time.time() if now is None else now
    motion = shared.shared_motion_projection(samples, max_horizon_s=max_horizon_s, step_s=step_s)
    raw_samples = motion.raw
    # Preserve an unknown observer elevation for the authoritative v5.1 3D
    # predictor. This legacy wrapper still needs a numeric reference only for
    # its historical slant-distance diagnostics, where sea level is the same
    # conservative nominal fallback used by the core trajectory path.
    legacy_observer_altitude_m = float(user_altitude_m) if user_altitude_m is not None else 0.0
    # Path, state and 3D relevance are worked out below, so the shared model is only asked for the rest.
    predict = shared.outlook if _ORIGINAL_PREDICT is shared.predict_trajectory else _ORIGINAL_PREDICT
    base = predict(
        raw_samples,
        user_lat,
        user_lon,
        alert_radius_km,
        now=effective_now,
        user_altitude_m=user_altitude_m,
        altitude_relevance=altitude_relevance,
        max_horizon_s=max_horizon_s,
        step_s=step_s,
    )
    recent = motion.samples
    if base.stale or not recent:
        return base

    latest = recent[-1]
    speed, heading = motion.speed_kts, motion.heading_deg
    if speed is None or heading is None or speed < 20:
        return base

    speed_km_s = float(speed) * t.KNOTS_TO_KM_S
    dynamic = int(base.current_distance_km / max(speed_km_s, 1e-6) * 1.30 + 45)
    horizon = min(max_horizon_s, max(180, dynamic))

    # v5.3 shares only the absolute midpoint-integrated motion path. The
    # observer-specific distance/CPA/slant/3D calculations below remain per-user
    # and therefore preserve every established v4.3+ safety rule.
    way = shared_midpoint_way(
        recent,
        speed_kts=float(speed),
        heading_deg=float(heading),
        acceleration_kts_s=base.acceleration_kts_s,
        turn_rate_deg_s=base.turn_rate_deg_s,
        max_horizon_s=max_horizon_s,
        step_s=step_s,
    )
    horizontals = way.distances_km(user_lat, user_lon, horizon // step_s + 1)
    count = len(horizontals)
    altitudes = way.altitudes[:count] if way.has_altitude else [None] * count

    def slant(k: int) -> float:
        altitude = altitudes[k]
        return math.hypot(horizontals[k], abs(altitude - legacy_observer_altitude_m) / 1000.0) if altitude is not None else horizontals[k]

    low = min(horizontals)
    idx = horizontals.index(low)
    closest_h, closest_slant, cpa_t = base.current_distance_km, base.current_slant_km, 0.0
    if low < closest_h:
        closest_h, closest_slant, cpa_t = low, slant(idx), float(idx * step_s)
    entry_t: float | None = 0.0 if base.current_distance_km <= alert_radius_km else None
    if entry_t is None and low <= alert_radius_km:
        entry_t = float(step_s * next(k for k, horizontal in enumerate(horizontals) if horizontal <= alert_radius_km))

    if 0 < idx < count - 1:
        y1, y2, y3 = (horizontal ** 2 for horizontal in horizontals[idx - 1 : idx + 2])
        denom = y1 - 2 * y2 + y3
        if abs(denom) > 1e-9:
            at_idx = float(idx * step_s)
            offset = t._clamp(0.5 * (y1 - y3) / denom, -1.0, 1.0)
            cpa_t = max(0.0, at_idx + offset * step_s)
            closest_h = math.sqrt(max(0.0, y2 - (y1 - y3) ** 2 / (8.0 * denom))) if denom > 0 else closest_h
            cpa_altitude = altitudes[idx]
            closest_slant = math.hypot(
                closest_h,
                abs(float(cpa_altitude if cpa_altitude is not None else legacy_observer_altitude_m) - legacy_observer_altitude_m) / 1000.0,
            )
            # Grazing-pass fix: if parabolic minimum enters alert_radius_km while
            # adjacent 3s grid points stayed just outside, solve d^2(t) = R^2 analytically.
            if entry_t is None and closest_h <= alert_radius_km and denom > 1e-9:
                r_sq = float(alert_radius_km) ** 2
                # Quadratic in u = (t - t_idx) / step_s: (denom/2)*u^2 + ((y3-y1)/2)*u + (y2 - r_sq) = 0
                qa = 0.5 * denom
                qb = 0.5 * (y3 - y1)
                qc = y2 - r_sq
                disc = qb * qb - 4.0 * qa * qc
                if disc >= 0.0:
                    u_entry = (-qb - math.sqrt(disc)) / (2.0 * qa)
                    entry_t = max(0.0, at_idx + u_entry * step_s)

    # Match the authoritative base predictor: provider-reported position age is
    # real observation latency even when the local timestamp is current.
    raw_cpa_t = cpa_t
    age = max(float(latest.position_age_s or 0.0), max(0.0, effective_now - latest.timestamp))
    cpa_t = max(0.0, raw_cpa_t - age)
    seconds = [float(k * step_s) - age for k in range(count)]
    if entry_t is not None:
        entry_t = _refined_entry(seconds, horizontals, alert_radius_km, max(0.0, entry_t - age)) if entry_t > 0.0 else max(0.0, entry_t - age)

    def point(k: int) -> t.ProjectedPoint:
        return t.ProjectedPoint(seconds[k], way.latitudes[k], way.longitudes[k], horizontals[k], slant(k), altitudes[k], way.headings[k])

    # The path starts now: what lies before is only used to find the place at this moment.
    first = next((k for k in range(int(age // step_s), count) if seconds[k] >= 0.0), count)
    around_now = [point(k) for k in range(max(0, first - 1), min(count, first + 1))]
    now_anchor = _interpolate_point_at_now(around_now, legacy_observer_altitude_m) if age > 0.0 else None
    if now_anchor is not None and first < count and seconds[first] <= 1e-6:
        now_anchor = None
    path = PathAhead(
        (
            seconds[first:], way.latitudes[first:count], way.longitudes[first:count], horizontals[first:],
            _Slants(horizontals[first:], altitudes[first:], legacy_observer_altitude_m), altitudes[first:], way.headings[first:count],
        ),
        now_anchor,
    )
    ahead = [seconds[first:], horizontals[first:], altitudes[first:]]
    if now_anchor is not None:
        ahead = [
            [value, *values] for value, values in zip((now_anchor.seconds, now_anchor.horizontal_km, now_anchor.altitude_m), ahead)
        ]

    increasing = base.distance_trend_km_s is not None and base.distance_trend_km_s > 0.002
    # v5.1 deliberately requires an observed in-radius pass before classifying
    # an encounter as Passed. Never restore the older projected-CPA shortcut.
    already_passed = bool(base.already_passed)
    # Evaluate horizon_edge against UNSHIFTED raw_cpa_t so age > step_s does not disable it.
    horizon_edge = raw_cpa_t >= horizon - step_s
    horizontal_enters = (
        closest_h <= alert_radius_km
        and cpa_t > 0
        and not base.stale
        and not (horizon_edge and closest_h > alert_radius_km * 0.85)
    )
    bearing_to_observer = t.bearing_deg(latest.latitude, latest.longitude, user_lat, user_lon)
    hdg_next = (float(heading) + base.turn_rate_deg_s * 5.0) % 360.0
    rotating_away = abs(t._angle_delta(hdg_next, bearing_to_observer)) > abs(t._angle_delta(float(heading), bearing_to_observer))
    turning_away = (
        abs(base.turn_rate_deg_s) >= 0.15
        and increasing
        and rotating_away
        and closest_h >= min(base.current_distance_km, alert_radius_km * 1.1)
    )

    receding_heading = abs(t._angle_delta(float(heading), bearing_to_observer)) > 92.0
    single_sample_receding = (
        len(recent) == 1
        and cpa_t <= 0.0
        and closest_h >= base.current_distance_km - 1e-6
        and receding_heading
    )
    receding_inside = (
        cpa_t <= 0.0
        and closest_h >= base.current_distance_km - 1e-6
        and receding_heading
        and (len(recent) == 1 or increasing)
    )

    effective_current_km = base.current_distance_km
    effective_current_slant_km = base.current_slant_km
    # Propagate current position to effective_now whenever age > 0 so an aged
    # packet that already passed CPA and exited the alert radius by `now` does
    # NOT trigger a ghost directly_inside / Passing nearby alert!
    if not base.stale and not already_passed and age > 0.0:
        now_h, now_slant = _interpolate_at_now(
            around_now,
            base.current_distance_km,
            base.current_slant_km,
            legacy_observer_altitude_m,
        )
        if raw_cpa_t > 0.0 and cpa_t == 0.0:
            # Passed projected CPA during observation latency window
            effective_current_km = now_h
            effective_current_slant_km = now_slant
            if now_h > float(alert_radius_km) and path:
                # Re-evaluate future CPA from t >= 0.0 now that aircraft exited radius
                future_best = min(path, key=lambda pt: pt.horizontal_km)
                closest_h = future_best.horizontal_km
                closest_slant = future_best.slant_km
                cpa_t = future_best.seconds
                horizontal_enters = False
                entry_t = None
        elif base.current_distance_km <= float(alert_radius_km) and now_h > float(alert_radius_km) and cpa_t == 0.0:
            effective_current_km = now_h
            effective_current_slant_km = now_slant
            horizontal_enters = False
            entry_t = None

    directly_inside = (
        not base.stale
        and effective_current_km <= float(alert_radius_km)
        and not receding_inside
    )
    if directly_inside and not already_passed:
        horizontal_enters = True
        turning_away = False
        entry_t = 0.0
    elif receding_inside and base.current_distance_km <= float(alert_radius_km):
        horizontal_enters = False
        entry_t = None

    # v4.3 owns the midpoint-adjusted production path, so recompute v5.1 3D
    # relevance against that exact path instead of overwriting the core result
    # with a horizontal-only legacy decision.
    shift = first - (now_anchor is not None)
    proximity3d = assess_way_3d(
        *ahead,
        lambda i: now_anchor.slant_km if now_anchor is not None and i == 0 else slant(i + shift),
        history=motion.once("altitude_history", lambda: altitude_history(recent)),
        alert_radius_km=alert_radius_km,
        age_s=age,
        observer_altitude_m=user_altitude_m,
    )
    altitude_suppressed = bool(
        altitude_relevance
        and horizontal_enters
        and proximity3d.suppress_horizontal_entry
    )
    enters = horizontal_enters and not altitude_suppressed

    if base.stale:
        state, reason = "Prediction uncertain", "ADS-B position is stale"
    elif already_passed:
        state = "Passed"
        reason = "the aircraft was observed inside the configured radius and is now receding from its observed closest point"
    elif single_sample_receding and base.current_distance_km <= float(alert_radius_km):
        state = "Moving away"
        reason = "single cold-start observation inside alert radius is already receding away from observer"
    elif receding_inside and base.current_distance_km <= float(alert_radius_km):
        state = "Moving away"
        reason = "aircraft inside alert radius is already receding away from observer"
    elif turning_away:
        state = "Turning away"
        reason = "sustained recent turn and distance trend move the aircraft away from the observer"
    elif altitude_suppressed:
        state, reason = "Will not approach", proximity3d.reason
    elif directly_inside and enters:
        state = "Passing nearby"
        reason = "fresh ADS-B position is directly inside the configured alert radius"
    elif enters and cpa_t <= 30:
        state = "Passing nearby"
        reason = "robust midpoint-projected path enters the configured radius and CPA is imminent"
    elif enters:
        state = "Approaching"
        reason = "robust midpoint-projected path enters the configured radius"
    elif increasing:
        state = "Moving away"
        reason = t._non_entering_reason(
            closest_h, alert_radius_km, increasing=True, horizon_edge=horizon_edge
        )
    else:
        state = "Will not approach"
        reason = t._non_entering_reason(
            closest_h, alert_radius_km, increasing=False, horizon_edge=horizon_edge
        )

    return replace(
        base,
        state=state,
        current_distance_km=effective_current_km,
        current_slant_km=effective_current_slant_km,
        projected_closest_km=closest_h,
        projected_closest_slant_km=closest_slant,
        time_to_cpa_s=cpa_t,
        radius_entry_s=entry_t,
        enters_alert_radius=enters,
        already_passed=already_passed,
        turning_away=turning_away,
        reason=reason,
        path=path,
        current_vertical_separation_m=proximity3d.current_vertical_separation_m,
        projected_closest_3d_km=proximity3d.projected_closest_3d_km,
        projected_closest_3d_lower_bound_km=proximity3d.projected_closest_3d_lower_bound_km,
        time_to_3d_cpa_s=proximity3d.time_to_3d_cpa_s,
        horizontal_at_3d_cpa_km=proximity3d.horizontal_at_3d_cpa_km,
        vertical_at_3d_cpa_m=proximity3d.vertical_at_3d_cpa_m,
        three_d_available=proximity3d.available,
        observer_altitude_known=proximity3d.observer_altitude_known,
        altitude_confidence=proximity3d.altitude_confidence,
        altitude_uncertainty_m=proximity3d.altitude_uncertainty_m,
        altitude_relevance_applied=altitude_suppressed,
        altitude_relevance_reason=proximity3d.reason,
    )


def install_trajectory_hotfix_v43() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    t.predict_trajectory = predict_trajectory_v43
    _INSTALLED = True
