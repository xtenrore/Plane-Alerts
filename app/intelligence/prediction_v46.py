"""Plane Alerts v4.6 prediction confidence, uncertainty, and shadow models.

The production CPA geometry remains the proven v4.4/v4.5 predictor.  This layer
adds deterministic freshness/uncertainty/confidence evidence and records bounded
linear/turn-aware candidates for shadow evaluation.  Shadow candidates never
control alerts, and they are worked out only when a record of the forecast is
made: with many users that is one in hundreds.
"""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, replace
from statistics import median, pstdev
from typing import Any, Iterable

from app.intelligence import trajectory as t
from app.intelligence.trajectory_scale_v53 import SharedMotionProjection, shared_motion_projection

PRODUCTION_MODEL_VERSION = "4.6-confidence-freshness"
SHADOW_MODEL_VERSION = "4.6-turn-shadow-1"

_MIN_FRESHNESS_S = 8.0
_MAX_FRESHNESS_S = 30.0
_POSITION_DRIFT_BUDGET_KM = 2.5
_TURN_MIN_RATES = 3
_TURN_MIN_SPAN_S = 10.0
_TURN_MAX_GAP_S = 18.0
_TURN_MIN_RATE_DEG_S = 0.06
_TURN_MAX_RATE_DEG_S = 4.5
_TURN_MIN_SIGN_AGREEMENT = 0.75
_TURN_MAX_RATE_SPREAD = 0.45
_SHADOW_MAX_HORIZON_S = 600

_BASE_PREDICT = t.predict_trajectory
_INSTALLED = False


@dataclass(slots=True, frozen=True)
class TurnEvidence:
    stable: bool
    rate_deg_s: float
    sample_rates: int
    sign_agreement: float
    rate_spread_deg_s: float | None
    span_s: float
    reason: str


@dataclass(slots=True, frozen=True)
class ShadowResult:
    model_version: str
    mode: str
    cpa_km: float
    eta_s: float | None
    enters_radius: bool
    used_turn: bool
    turn_rate_deg_s: float
    horizon_s: int


@dataclass(slots=True, frozen=True)
class ConfidenceEvidence:
    score: float
    label: str
    observation_age_s: float
    freshness_limit_s: float
    position_uncertainty_km: float
    observation_count: int
    observation_span_s: float
    update_interval_median_s: float | None
    update_interval_spread_s: float | None
    heading_stability_deg: float | None
    speed_stability_kts: float | None
    turn_stability: str
    acceleration_kts_s: float
    distance_trend_available: bool
    prediction_horizon_s: float | None
    missing_fields: tuple[str, ...]
    ground_evidence: bool
    reasons: tuple[str, ...]


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _angle_delta(target: float, current: float) -> float:
    return (target - current + 180.0) % 360.0 - 180.0


def _sample_age(sample: t.HistorySample, now: float) -> float:
    return max(float(sample.position_age_s or 0.0), max(0.0, float(now) - float(sample.timestamp)))


def _usable_speed_kts(samples: list[t.HistorySample]) -> float:
    values = [
        float(item.speed_kts)
        for item in samples[-7:]
        if item.speed_kts is not None and 0.0 <= float(item.speed_kts) <= 1400.0
    ]
    if values:
        return median(values)
    return 0.0


def freshness_limit_s(speed_kts: float | None) -> float:
    """Return a bounded observation-age limit based on possible travel distance."""
    speed = max(0.0, float(speed_kts or 0.0))
    speed_km_s = speed * t.KNOTS_TO_KM_S
    if speed_km_s <= 0.005:
        return _MAX_FRESHNESS_S
    limit = 3.0 + (_POSITION_DRIFT_BUDGET_KM / speed_km_s)
    return _clamp(limit, _MIN_FRESHNESS_S, _MAX_FRESHNESS_S)


def _interval_stats(samples: list[t.HistorySample]) -> tuple[float | None, float | None]:
    intervals = [
        b.timestamp - a.timestamp
        for a, b in zip(samples, samples[1:])
        if 0.5 <= b.timestamp - a.timestamp <= 30.0
    ]
    if not intervals:
        return None, None
    return median(intervals), pstdev(intervals) if len(intervals) >= 2 else 0.0


def _irregular_observation_timing(samples: list[t.HistorySample]) -> bool:
    """Recognize cadence gaps without allowing those gaps into the turn model."""
    gaps = [
        float(b.timestamp) - float(a.timestamp)
        for a, b in zip(samples, samples[1:])
        if 0.5 <= float(b.timestamp) - float(a.timestamp) <= 60.0
    ]
    if len(gaps) < 2:
        return False
    return max(gaps) > 22.0 or pstdev(gaps) > 5.0


@dataclass(slots=True, frozen=True)
class _Timing:
    """How regularly an aircraft was heard, from its last ten reports."""

    speed_km_s: float
    interval_median: float | None
    interval_spread: float | None
    irregular: bool

    def uncertainty_km(self, age_s: float) -> float:
        cadence_allowance = min(8.0, float(self.interval_median or 0.0) * 0.25)
        irregularity = min(8.0, float(self.interval_spread or 0.0))
        # 150 m floor covers ADS-B quantization/provider merging without pretending
        # this is a calibrated navigation-error ellipse.
        return 0.15 + self.speed_km_s * (age_s + cadence_allowance + irregularity * 0.5)


def _timing(samples: list[t.HistorySample]) -> _Timing:
    last_ten = samples[-10:]
    return _Timing(_usable_speed_kts(samples) * t.KNOTS_TO_KM_S, *_interval_stats(last_ten), _irregular_observation_timing(last_ten))


def position_uncertainty_km(samples: Iterable[t.HistorySample], *, now: float) -> float:
    ordered = sorted(list(samples), key=lambda item: item.timestamp)
    return _timing(ordered).uncertainty_km(_sample_age(ordered[-1], now)) if ordered else math.inf


_TURN_UNKNOWN = TurnEvidence(False, 0.0, 0, 0.0, None, 0.0, "fewer than four observations")
_TURN_TOO_OLD = TurnEvidence(False, 0.0, 0, 0.0, None, 0.0, "latest observation is not fresh enough")


def turn_evidence(samples: Iterable[t.HistorySample], *, now: float | None = None) -> TurnEvidence:
    ordered = sorted(list(samples), key=lambda item: item.timestamp)
    if len(ordered) < 4:
        return _TURN_UNKNOWN
    effective_now = time.time() if now is None else float(now)
    if _sample_age(ordered[-1], effective_now) > freshness_limit_s(_usable_speed_kts(ordered)):
        return _TURN_TOO_OLD
    return _turn_history(ordered)


def _turn_history(ordered: list[t.HistorySample]) -> TurnEvidence:
    rates: list[float] = []
    first_t: float | None = None
    last_t: float | None = None
    usable = [item for item in ordered[-10:] if item.heading_deg is not None]
    for left, right in zip(usable, usable[1:]):
        dt = float(right.timestamp) - float(left.timestamp)
        if not 0.75 <= dt <= _TURN_MAX_GAP_S:
            continue
        rate = _angle_delta(float(right.heading_deg), float(left.heading_deg)) / dt
        if abs(rate) > _TURN_MAX_RATE_DEG_S:
            continue
        if first_t is None:
            first_t = float(left.timestamp)
        last_t = float(right.timestamp)
        rates.append(rate)

    span = max(0.0, (last_t or 0.0) - (first_t or 0.0))
    # Detect straight roll-out: if the aircraft flew straight across its trailing
    # two intervals, do NOT keep claiming a sustained active turn from older history.
    if len(rates) >= 3 and abs(rates[-1]) < 0.12 and abs(rates[-2]) < 0.12:
        return TurnEvidence(False, 0.0, 0, 0.0, None, span, "aircraft rolled out straight")
    meaningful = [rate for rate in rates if abs(rate) >= _TURN_MIN_RATE_DEG_S]
    if len(meaningful) < _TURN_MIN_RATES or span < _TURN_MIN_SPAN_S:
        return TurnEvidence(False, 0.0, len(meaningful), 0.0, None, span, "turn history is too short or weak")

    positive = sum(rate > 0 for rate in meaningful)
    negative = len(meaningful) - positive
    sign_agreement = max(positive, negative) / len(meaningful)
    direction = 1.0 if positive >= negative else -1.0
    directed = [abs(rate) for rate in meaningful if math.copysign(1.0, rate) == direction]
    rate = direction * median(directed)
    spread = pstdev(directed) if len(directed) >= 2 else 0.0

    if sign_agreement < _TURN_MIN_SIGN_AGREEMENT:
        return TurnEvidence(False, rate, len(meaningful), sign_agreement, spread, span, "turn direction is inconsistent")
    if spread > _TURN_MAX_RATE_SPREAD:
        return TurnEvidence(False, rate, len(meaningful), sign_agreement, spread, span, "turn rate is unstable")
    return TurnEvidence(True, _clamp(rate, -3.5, 3.5), len(meaningful), sign_agreement, spread, span, "sustained consistent turn")


def _motion_state(samples: list[t.HistorySample]) -> tuple[float | None, float | None]:
    # Reuse the proven robust estimators without changing their production use.
    return t._estimate_speed_heading(samples)  # type: ignore[attr-defined]


def _shadow_simulation(
    samples: Iterable[t.HistorySample],
    user_lat: float,
    user_lon: float,
    alert_radius_km: float,
    *,
    now: float,
    use_turn: bool,
    evidence: TurnEvidence,
    max_horizon_s: int = _SHADOW_MAX_HORIZON_S,
    step_s: int = 3,
) -> ShadowResult:
    ordered = t._contiguous_recent(sorted(list(samples), key=lambda item: item.timestamp))  # type: ignore[attr-defined]
    if not ordered:
        return ShadowResult(SHADOW_MODEL_VERSION, "turn-aware" if use_turn else "linear", math.inf, None, False, False, 0.0, 0)

    speed, heading = _motion_state(ordered)
    current = t.haversine_km(ordered[-1].latitude, ordered[-1].longitude, user_lat, user_lon)
    if speed is None or heading is None or speed < 20:
        return ShadowResult(SHADOW_MODEL_VERSION, "turn-aware" if use_turn else "linear", current, None, current <= alert_radius_km, False, 0.0, 0)

    speed_km_s = float(speed) * t.KNOTS_TO_KM_S
    dynamic = int(current / max(speed_km_s, 1e-6) * 1.25 + 45)
    horizon = min(int(max_horizon_s), max(120, dynamic))
    age = _sample_age(ordered[-1], now)
    if age > freshness_limit_s(speed):
        return ShadowResult(SHADOW_MODEL_VERSION, "turn-aware" if use_turn else "linear", current, None, False, False, 0.0, horizon)

    lat = float(ordered[-1].latitude)
    lon = float(ordered[-1].longitude)
    hdg = float(heading) % 360.0
    closest = current
    eta = 0.0
    turn_rate = evidence.rate_deg_s if use_turn and evidence.stable else 0.0
    used_turn = bool(use_turn and evidence.stable)
    for seconds in range(step_s, horizon + 1, step_s):
        # Candidate turn extrapolation is deliberately bounded: strong recent
        # curvature fades to straight flight instead of circling indefinitely.
        if used_turn:
            decay = max(0.0, 1.0 - (seconds - step_s) / 90.0)
            midpoint_heading = (hdg + turn_rate * decay * step_s * 0.5) % 360.0
            lat, lon = t.project_point(lat, lon, speed_km_s * step_s, midpoint_heading)
            hdg = (hdg + turn_rate * decay * step_s) % 360.0
        else:
            lat, lon = t.project_point(lat, lon, speed_km_s * step_s, hdg)
        distance = t.haversine_km(lat, lon, user_lat, user_lon)
        if distance < closest:
            closest = distance
            eta = float(seconds)
    eta = max(0.0, eta - age)
    in_radius_now = current <= alert_radius_km and closest <= current
    return ShadowResult(
        SHADOW_MODEL_VERSION,
        "turn-aware" if use_turn else "linear",
        closest,
        eta,
        closest <= alert_radius_km and (eta > 0.0 or in_radius_now),
        used_turn,
        turn_rate,
        horizon,
    )


def _ground_evidence(
    samples: list[t.HistorySample],
    *,
    observer_altitude_m: float | None = None,
) -> bool:
    recent = samples[-5:]
    if len(recent) < 2:
        return False
    # Explicitly grounded & slow on >=2 consecutive observations is ground movement.
    grounded_fast = [item for item in recent[-3:] if item.on_ground is True]
    if len(grounded_fast) >= 2 and all(
        item.speed_kts is None or float(item.speed_kts) <= 45.0 for item in grounded_fast
    ):
        return True
    if len(recent) < 3:
        return False
    usable = [
        item
        for item in recent
        if (item.altitude_m is not None or item.on_ground is True) and item.speed_kts is not None
    ]
    if len(usable) >= 3:
        # Respect explicit airborne on_ground=False (e.g. slow coastal helicopters/gliders)
        # unless speed and AGL are unambiguously taxi-like.
        explicitly_airborne = sum(item.on_ground is False for item in usable) >= 3
        ref_elev = float(observer_altitude_m) if observer_altitude_m is not None else 0.0
        alt_limit_agl = 45.0 if explicitly_airborne else (150.0 if observer_altitude_m is not None else 250.0)
        spd_limit = 30.0 if explicitly_airborne else 55.0
        low_alt = sum(
            item.on_ground is True
            or (item.altitude_m is not None and (float(item.altitude_m) - ref_elev) <= alt_limit_agl)
            for item in usable
        ) >= 3
        slow = sum(float(item.speed_kts) <= spd_limit for item in usable) >= 3
        not_climbing = sum(abs(float(item.vertical_rate_mps or 0.0)) <= 1.5 for item in usable) >= 3
        if low_alt and slow and not_climbing:
            movement = t.haversine_km(
                usable[0].latitude, usable[0].longitude, usable[-1].latitude, usable[-1].longitude
            )
            span = max(1.0, usable[-1].timestamp - usable[0].timestamp)
            implied_kts = movement / span / t.KNOTS_TO_KM_S
            if implied_kts <= (35.0 if explicitly_airborne else 65.0):
                return True
    grounded = [item for item in recent if item.on_ground is True]
    if len(grounded) < 3:
        return False
    if any(item.speed_kts is not None and float(item.speed_kts) > 55.0 for item in grounded):
        return False
    if sum(abs(float(item.vertical_rate_mps or 0.0)) <= 1.5 for item in grounded) < 3:
        return False
    movement = t.haversine_km(
        grounded[0].latitude, grounded[0].longitude, grounded[-1].latitude, grounded[-1].longitude
    )
    span = max(1.0, grounded[-1].timestamp - grounded[0].timestamp)
    implied_kts = movement / span / t.KNOTS_TO_KM_S
    return implied_kts <= 65.0


_FASTEST_ON_THE_GROUND_KT = 200.0  # no aircraft rolls faster, so the report must be wrong
_TAXI_KT = 45.0
_NEAR_THE_GROUND_M = 150.0


def on_the_ground(samples: list[t.HistorySample], *, observer_altitude_m: float | None = None) -> bool:
    """Whether an aircraft is parked, taxiing or rolling on a runway, so that nobody should be told that it is coming.

    Its own report counts from the first moment, also at take-off speed: it is announced once it is in the air. Without
    one, something slow and low is looked at three times before it is taken for a helicopter.
    """
    if not samples:
        return False
    latest = samples[-1]
    speed = float(latest.speed_kts) if latest.speed_kts is not None else None
    if latest.on_ground is True:
        return speed is None or speed <= _FASTEST_ON_THE_GROUND_KT
    if speed is None or speed > _TAXI_KT:
        return False
    low = latest.altitude_m is None or float(latest.altitude_m) - float(observer_altitude_m or 0.0) <= _NEAR_THE_GROUND_M
    return low and (len(samples) < 3 or _ground_evidence(samples, observer_altitude_m=observer_altitude_m))


def has_landed(samples: list[t.HistorySample], *, observer_altitude_m: float | None = None) -> bool:
    """Whether an announced aircraft is down. One report is not enough to end an alert, two in a row are."""
    said_so = [item.on_ground is True and float(item.speed_kts or 0.0) <= _FASTEST_ON_THE_GROUND_KT for item in samples[-2:]]
    return (len(said_so) == 2 and all(said_so)) or _ground_evidence(samples, observer_altitude_m=observer_altitude_m)


def _confidence_evidence(
    motion: SharedMotionProjection,
    prediction: t.TrajectoryPrediction,
    *,
    now: float,
    observer_altitude_m: float | None = None,
) -> tuple[ConfidenceEvidence, TurnEvidence]:
    samples = motion.samples
    latest = samples[-1]
    timing = motion.once("timing", lambda: _timing(motion.raw[-10:]))
    age = _sample_age(latest, now)
    freshness = motion.once("freshness", lambda: freshness_limit_s(_usable_speed_kts(samples)))
    uncertainty = timing.uncertainty_km(_sample_age(motion.raw[-1], now))
    interval_median, interval_spread = timing.interval_median, timing.interval_spread
    irregular_timing = timing.irregular
    heading_spread = prediction.heading_stability_deg
    speed_spread = prediction.speed_stability_kts
    if len(samples) < 4:
        turn = _TURN_UNKNOWN
    elif age > freshness:
        turn = _TURN_TOO_OLD
    else:
        turn = motion.once("turn", lambda: _turn_history(samples))
    span = max(0.0, samples[-1].timestamp - samples[0].timestamp) if len(samples) >= 2 else 0.0

    missing: list[str] = []
    for name, value in (
        ("speed", latest.speed_kts),
        ("heading", latest.heading_deg),
        ("altitude", latest.altitude_m),
        ("vertical_rate", latest.vertical_rate_mps),
    ):
        if value is None:
            missing.append(name)

    freshness_component = 1.0 - _clamp(age / max(freshness, 1.0), 0.0, 1.0)
    observation_component = _clamp((len(samples) - 1) / 7.0, 0.0, 1.0)
    timing_component = 0.55 if interval_median is None else 1.0 - _clamp(float(interval_spread or 0.0) / 7.0, 0.0, 0.8)
    if irregular_timing:
        timing_component = min(timing_component, 0.30)
    heading_component = 0.45 if heading_spread is None else 1.0 - _clamp(float(heading_spread) / 25.0, 0.0, 1.0)
    speed_component = 0.55 if speed_spread is None else 1.0 - _clamp(float(speed_spread) / 45.0, 0.0, 1.0)
    turn_component = 0.85 if abs(float(prediction.turn_rate_deg_s or 0.0)) < 0.06 else (1.0 if turn.stable else 0.35)
    trend_component = 1.0 if prediction.distance_trend_km_s is not None else 0.45
    horizon = prediction.time_to_cpa_s
    horizon_component = 0.55 if horizon is None else 1.0 - 0.65 * _clamp(float(horizon) / 900.0, 0.0, 1.0)
    fields_component = 1.0 - 0.16 * len(missing)
    uncertainty_component = 1.0 - _clamp(uncertainty / 5.0, 0.0, 1.0)

    score = (
        0.23 * freshness_component
        + 0.12 * observation_component
        + 0.10 * timing_component
        + 0.12 * heading_component
        + 0.08 * speed_component
        + 0.10 * turn_component
        + 0.05 * trend_component
        + 0.10 * horizon_component
        + 0.05 * fields_component
        + 0.05 * uncertainty_component
    )
    # Keep continuity with the already-tested confidence engine while letting
    # the explicit evidence model cap overconfidence under degraded evidence.
    score = 0.75 * score + 0.25 * float(prediction.confidence_score)
    ground = _ground_evidence(samples, observer_altitude_m=observer_altitude_m)
    reasons: list[str] = []
    if age > freshness:
        reasons.append("speed-dependent freshness limit exceeded")
    if len(samples) < 3:
        reasons.append("short observation history")
    if irregular_timing or (interval_spread is not None and interval_spread > 5.0):
        reasons.append("irregular observation timing")
    if heading_spread is not None and heading_spread > 15.0:
        reasons.append("heading instability")
    if speed_spread is not None and speed_spread > 30.0:
        reasons.append("groundspeed instability")
    if abs(float(prediction.turn_rate_deg_s or 0.0)) >= 0.06 and not turn.stable:
        reasons.append("turn evidence is not stable")
    if uncertainty > 2.5:
        reasons.append("position uncertainty elevated")
    if horizon is not None and horizon > 420.0:
        reasons.append("long prediction horizon")
    if missing:
        reasons.append("missing " + ",".join(missing))
    if ground:
        reasons.append("multiple observations indicate ground movement")

    if age > freshness:
        score = min(score, 0.25)
    if ground:
        score = min(score, 0.20)
    # Preserve the v4.4 direct-presence recovery: its two fresh independent
    # in-radius observations are stronger than a short-history confidence hold.
    if (
        str(getattr(prediction, "reason", "")).startswith("two fresh independent ADS-B positions")
        and age <= freshness
        and not ground
    ):
        score = max(score, 0.90)
    if str(getattr(prediction, "state", "")) == "Prediction uncertain":
        score = min(score, 0.35)
    score = _clamp(score, 0.0, 0.98)
    label = "High" if score >= 0.78 else "Medium" if score >= 0.58 else "Low" if score >= 0.36 else "Uncertain"
    return ConfidenceEvidence(
        score=score,
        label=label,
        observation_age_s=age,
        freshness_limit_s=freshness,
        position_uncertainty_km=uncertainty,
        observation_count=len(samples),
        observation_span_s=span,
        update_interval_median_s=interval_median,
        update_interval_spread_s=interval_spread,
        heading_stability_deg=heading_spread,
        speed_stability_kts=speed_spread,
        turn_stability=turn.reason,
        acceleration_kts_s=float(prediction.acceleration_kts_s or 0.0),
        distance_trend_available=prediction.distance_trend_km_s is not None,
        prediction_horizon_s=prediction.time_to_cpa_s,
        missing_fields=tuple(missing),
        ground_evidence=ground,
        reasons=tuple(reasons),
    ), turn


class _Diagnostics:
    """The evidence behind one forecast with its two shadow forecasts, worked out when somebody reads it."""

    __slots__ = ("_evidence", "_turn", "_samples", "_place", "_now", "_step_s", "_horizon_s", "_payload")

    def __init__(
        self, evidence: ConfidenceEvidence, turn: TurnEvidence, samples: list[t.HistorySample], place: tuple[float, float, float],
        *, now: float, horizon_s: int, step_s: int,
    ) -> None:
        self._evidence, self._turn, self._samples, self._place = evidence, turn, samples, place
        self._now, self._horizon_s, self._step_s = now, horizon_s, step_s
        self._payload: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        if self._payload is None:
            linear, curved = (
                _shadow_simulation(
                    self._samples, *self._place, now=self._now, use_turn=use_turn, evidence=self._turn, max_horizon_s=self._horizon_s,
                    step_s=self._step_s,
                )
                for use_turn in (False, True)
            )
            self._payload = {
                "production_model": PRODUCTION_MODEL_VERSION,
                "confidence": asdict(self._evidence),
                "linear_shadow": asdict(linear),
                "turn_shadow": asdict(curved),
                "turn_evidence": asdict(self._turn),
                "shadow_only": True,
            }
        return dict(self._payload)


def diagnostics_for(prediction: Any) -> dict[str, Any]:
    """The evidence travels with the forecast, also through ``dataclasses.replace``."""
    embedded = getattr(prediction, "v46_diagnostics", None)
    if isinstance(embedded, _Diagnostics):
        return embedded.as_dict()
    return dict(embedded) if isinstance(embedded, dict) else {}


def predict_trajectory_v46(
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
    motion = shared_motion_projection(samples, max_horizon_s=max_horizon_s, step_s=step_s)
    effective_now = time.time() if now is None else float(now)
    prediction = _BASE_PREDICT(
        motion.raw,
        user_lat,
        user_lon,
        alert_radius_km,
        now=effective_now,
        user_altitude_m=user_altitude_m,
        altitude_relevance=altitude_relevance,
        max_horizon_s=max_horizon_s,
        step_s=step_s,
    )
    evidence, turn = _confidence_evidence(motion, prediction, now=effective_now, observer_altitude_m=user_altitude_m)

    stale = bool(prediction.stale or evidence.observation_age_s > evidence.freshness_limit_s)
    state = prediction.state
    reason = prediction.reason
    enters = prediction.enters_alert_radius
    turning_away = prediction.turning_away
    already_passed = prediction.already_passed
    radius_entry = prediction.radius_entry_s
    time_to_cpa = prediction.time_to_cpa_s
    path_out = prediction.path

    if evidence.ground_evidence:
        stale = False
        state = "Prediction uncertain"
        enters = False
        turning_away = False
        already_passed = False
        radius_entry = None
        time_to_cpa = None
        path_out = []
        reason = "multiple recent observations indicate ground movement; aerial pass prediction withheld"
    elif stale:
        state = "Prediction uncertain"
        enters = False
        turning_away = False
        already_passed = False
        radius_entry = None
        time_to_cpa = None
        path_out = []
        reason = (
            f"position age {evidence.observation_age_s:.1f}s exceeds "
            f"{evidence.freshness_limit_s:.1f}s speed-dependent freshness limit"
        )

    return replace(
        prediction,
        state=state,
        confidence=evidence.label,
        confidence_score=evidence.score,
        time_to_cpa_s=time_to_cpa,
        enters_alert_radius=enters,
        already_passed=already_passed,
        turning_away=turning_away,
        stale=stale,
        radius_entry_s=radius_entry,
        reason=reason,
        path=path_out,
        v46_diagnostics=_Diagnostics(
            evidence, turn, motion.samples, (user_lat, user_lon, alert_radius_km), now=effective_now,
            horizon_s=min(max_horizon_s, _SHADOW_MAX_HORIZON_S), step_s=step_s,
        ),
    )


def install_prediction_v46() -> None:
    global _INSTALLED, _BASE_PREDICT
    if _INSTALLED:
        return
    _BASE_PREDICT = t.predict_trajectory
    t.predict_trajectory = predict_trajectory_v46
    _INSTALLED = True
