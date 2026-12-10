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
from typing import Iterable

from app.intelligence import trajectory as t
from app.intelligence.midpoint_scale_v53 import shared_midpoint_motion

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
    raw_samples = sorted(list(samples), key=lambda sample: sample.timestamp)
    if not raw_samples:
        raise ValueError("at least one trajectory sample is required")

    effective_now = time.time() if now is None else now
    # Preserve an unknown observer elevation for the authoritative v5.1 3D
    # predictor. This legacy wrapper still needs a numeric reference only for
    # its historical slant-distance diagnostics, where sea level is the same
    # conservative nominal fallback used by the core trajectory path.
    legacy_observer_altitude_m = float(user_altitude_m) if user_altitude_m is not None else 0.0
    base = _ORIGINAL_PREDICT(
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
    recent = t._contiguous_recent(raw_samples)
    if base.stale or not recent:
        return base

    latest = recent[-1]
    speed, heading = t._estimate_speed_heading(recent)
    if speed is None or heading is None or speed < 20:
        return base

    speed_km_s = float(speed) * t.KNOTS_TO_KM_S
    dynamic = int(base.current_distance_km / max(speed_km_s, 1e-6) * 1.30 + 45)
    horizon = min(max_horizon_s, max(180, dynamic))

    # v5.3 shares only the absolute midpoint-integrated motion path. The
    # observer-specific distance/CPA/slant/3D calculations below remain per-user
    # and therefore preserve every established v4.3+ safety rule.
    motion_points = shared_midpoint_motion(
        raw_samples,
        speed_kts=float(speed),
        heading_deg=float(heading),
        acceleration_kts_s=base.acceleration_kts_s,
        turn_rate_deg_s=base.turn_rate_deg_s,
        max_horizon_s=max_horizon_s,
        step_s=step_s,
    )

    path: list[t.ProjectedPoint] = []
    closest_h = base.current_distance_km
    closest_slant = base.current_slant_km
    cpa_t = 0.0
    entry_t: float | None = 0.0 if base.current_distance_km <= alert_radius_km else None

    for point in motion_points:
        if point.seconds > horizon:
            break
        horizontal = t.haversine_km(point.latitude, point.longitude, user_lat, user_lon)
        slant = (
            math.hypot(
                horizontal,
                abs(float(point.altitude_m) - legacy_observer_altitude_m) / 1000.0,
            )
            if point.altitude_m is not None
            else horizontal
        )
        path.append(
            t.ProjectedPoint(
                point.seconds,
                point.latitude,
                point.longitude,
                horizontal,
                slant,
                point.altitude_m,
                point.heading_deg,
            )
        )
        if horizontal < closest_h:
            closest_h = horizontal
            closest_slant = slant
            cpa_t = point.seconds
        if entry_t is None and horizontal <= alert_radius_km:
            entry_t = point.seconds

    idx = min(range(len(path)), key=lambda index: path[index].horizontal_km)
    if 0 < idx < len(path) - 1:
        y1 = path[idx - 1].horizontal_km ** 2
        y2 = path[idx].horizontal_km ** 2
        y3 = path[idx + 1].horizontal_km ** 2
        denom = y1 - 2 * y2 + y3
        if abs(denom) > 1e-9:
            offset = t._clamp(0.5 * (y1 - y3) / denom, -1.0, 1.0)
            cpa_t = max(0.0, path[idx].seconds + offset * step_s)
            closest_h = math.sqrt(max(0.0, y2 - (y1 - y3) ** 2 / (8.0 * denom))) if denom > 0 else closest_h
            cpa_altitude = path[idx].altitude_m
            closest_slant = math.hypot(
                closest_h,
                abs(float(cpa_altitude if cpa_altitude is not None else legacy_observer_altitude_m) - legacy_observer_altitude_m) / 1000.0,
            )

    # Match the authoritative base predictor: provider-reported position age is
    # real observation latency even when the local timestamp is current. Using
    # wall-clock age alone made midpoint ETA systematically late on delayed
    # provider samples (retired external agent seq 140).
    raw_cpa_t = cpa_t
    age = max(float(latest.position_age_s or 0.0), max(0.0, effective_now - latest.timestamp))
    cpa_t = max(0.0, raw_cpa_t - age)
    shifted_all = [replace(point, seconds=point.seconds - age) for point in path]
    if entry_t is not None:
        if entry_t > 0.0:
            from app.intelligence.eta_cpa_v6 import refine_age_aware_radius_entry_s

            entry_t = refine_age_aware_radius_entry_s(
                shifted_all,
                alert_radius_km,
                fallback_entry_s=max(0.0, entry_t - age),
            )
        else:
            entry_t = max(0.0, entry_t - age)
    path = [point for point in shifted_all if point.seconds >= 0.0]

    increasing = base.distance_trend_km_s is not None and base.distance_trend_km_s > 0.002
    # v5.1 deliberately requires an observed in-radius pass before classifying
    # an encounter as Passed. Never restore the older projected-CPA shortcut.
    already_passed = bool(base.already_passed)
    horizon_edge = cpa_t >= horizon - step_s
    horizontal_enters = (
        closest_h <= alert_radius_km
        and cpa_t > 0
        and not base.stale
        and not (horizon_edge and closest_h > alert_radius_km * 0.85)
    )
    turning_away = (
        abs(base.turn_rate_deg_s) >= 0.15
        and increasing
        and closest_h >= min(base.current_distance_km, alert_radius_km * 1.1)
    )

    bearing_to_observer = t.bearing_deg(latest.latitude, latest.longitude, user_lat, user_lon)
    receding_heading = abs(t._angle_delta(float(heading), bearing_to_observer)) > 92.0
    single_sample_receding = (
        len(recent) == 1
        and cpa_t <= 0.0
        and closest_h >= base.current_distance_km - 1e-6
        and receding_heading
    )

    effective_current_km = base.current_distance_km
    effective_current_slant_km = base.current_slant_km
    if (
        not base.stale
        and not already_passed
        and raw_cpa_t > 0.0
        and cpa_t == 0.0
        and closest_h <= float(alert_radius_km)
        and base.current_distance_km > float(alert_radius_km)
    ):
        now_h, now_slant = _interpolate_at_now(
            shifted_all,
            base.current_distance_km,
            base.current_slant_km,
            legacy_observer_altitude_m,
        )
        if now_h <= float(alert_radius_km):
            effective_current_km = now_h
            effective_current_slant_km = now_slant

    directly_inside = (
        not base.stale
        and effective_current_km <= float(alert_radius_km)
        and not single_sample_receding
    )
    if directly_inside and not already_passed:
        horizontal_enters = True
        turning_away = False
        entry_t = 0.0
    elif single_sample_receding and base.current_distance_km <= float(alert_radius_km):
        horizontal_enters = False
        entry_t = None

    # v4.3 owns the midpoint-adjusted production path, so recompute v5.1 3D
    # relevance against that exact path instead of overwriting the core result
    # with a horizontal-only legacy decision.
    proximity3d = t.assess_proximity_3d(
        path=path,
        samples=recent,
        alert_radius_km=alert_radius_km,
        age_s=age,
        observer_altitude_m=user_altitude_m,
        step_s=float(step_s),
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
