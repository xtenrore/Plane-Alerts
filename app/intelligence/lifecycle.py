"""Pure alert lifecycle decisions for Plane Alerts."""
from __future__ import annotations

from dataclasses import dataclass

CANCELLATION_CONFIRMATIONS_REQUIRED = 3
INITIAL_ALERT_CONFIRMATIONS_REQUIRED = 3
INITIAL_ALERT_MAX_OBSERVATION_GAP_S = 75.0
INITIAL_ALERT_MIN_EVIDENCE_S = 9.0
INITIAL_ALERT_LONG_EVIDENCE_S = 20.0
INITIAL_ALERT_ACTIVE_TURN_RATE_DPS = 0.45
INITIAL_ALERT_DESCENDING_VR_MPS = -2.0
INITIAL_ALERT_DESCENDING_COMMIT_ETA_S = 150.0
INITIAL_ALERT_CLIMBING_VR_MPS = 2.5
INITIAL_ALERT_CLIMBING_COMMIT_ETA_S = 120.0
PHOTO_NOW_EXIT_HYSTERESIS_S = 30.0


@dataclass(frozen=True)
class LifecycleDecision:
    stage: str
    should_have_live_message: bool
    reason: str


def decide_lifecycle(prediction, best_start_s: float | None = None, best_end_s: float | None = None) -> LifecycleDecision:
    if getattr(prediction, "stale", False):
        return LifecycleDecision("uncertain", False, "ADS-B position is stale")
    if getattr(prediction, "already_passed", False) or getattr(prediction, "state", "") == "Passed":
        return LifecycleDecision("passed", True, "closest approach has occurred")
    if not getattr(prediction, "enters_alert_radius", False):
        return LifecycleDecision("detection", False, "projected CPA remains outside alert radius")
    cpa = getattr(prediction, "time_to_cpa_s", None)
    start = best_start_s if best_start_s is not None else (max(0.0, cpa - 25.0) if cpa is not None else None)
    end = best_end_s if best_end_s is not None else ((cpa + 10.0) if cpa is not None else None)
    if start is None:
        return LifecycleDecision("candidate", False, "trajectory qualifies but shooting window is uncertain")
    if start <= 0 <= (end if end is not None else 0):
        return LifecycleDecision("photo_now", True, "best shooting window is active")
    if start <= 120:
        return LifecycleDecision("camera_ready", True, "shooting window is within two minutes")
    if start <= 300:
        return LifecycleDecision("prepare", True, "shooting window is within five minutes")
    return LifecycleDecision("candidate", False, "trajectory qualifies but preparation is not yet useful")


def stabilize_lifecycle_stage(
    previous_stage: str | None,
    proposed_stage: str,
    best_start_s: float | None,
) -> str:
    """Prevent PHOTO NOW / CAMERA READY threshold chatter without hiding turns.

    retired external agent seq142 showed a single live message flipping between these two stages
    repeatedly as the predicted shooting-window start jittered around zero. A
    small *exit* band is presentation hysteresis only: physical CPA/ETA is left
    untouched, and a genuinely moved window (>30 s away) may still fall back to
    CAMERA READY. Other stage transitions remain unchanged.
    """
    previous = str(previous_stage or "")
    proposed = str(proposed_stage or "")
    if previous != "photo_now" or proposed != "camera_ready":
        return proposed
    try:
        start = float(best_start_s) if best_start_s is not None else None
    except (TypeError, ValueError):
        return proposed
    if start is not None and 0.0 < start <= PHOTO_NOW_EXIT_HYSTERESIS_S:
        return "photo_now"
    return proposed


def cancelled_latch_allows_reactivation(
    previous_stage: str | None,
    previous_active: bool,
    prediction,
    fresh_observation: bool,
    alert_radius_km: float,
) -> bool:
    """Allow cancelled encounters back only on fresh direct physical presence.

    A confirmed cancellation must not be undone by a later predictive qualify
    cycle. That was the seq143 oscillation class. A permanent strict latch is
    also unsafe, however: if the earlier cancellation was wrong and a fresh
    aircraft position is physically inside the user's radius, that observation
    is stronger evidence and may recover the encounter.
    """
    if bool(previous_active) or str(previous_stage or "") != "cancelled":
        return True
    if not fresh_observation or bool(getattr(prediction, "stale", False)):
        return False
    try:
        current = float(getattr(prediction, "current_distance_km"))
        radius = float(alert_radius_km)
    except (TypeError, ValueError):
        return False
    return current <= radius


def resolve_initial_alert_confirmation(
    previous_count: int,
    previous_cpa_km: float | None,
    previous_time_to_cpa_s: float | None,
    *,
    qualifies: bool,
    fresh_observation: bool,
    prediction,
    alert_radius_km: float,
    observation_gap_s: float | None = None,
    evidence_span_s: float | None = None,
    required: int = INITIAL_ALERT_CONFIRMATIONS_REQUIRED,
    vertical_rate_mps: float | None = None,
) -> tuple[bool, int, float | None, float | None]:
    """Require a short run of stable fresh CPA evidence before the first alert.

    Production telemetry showed valid cancellation logic being asked to clean up
    alerts that were born too early: a first qualifying vector was sent, then a
    provider refresh or normal terminal turn moved CPA far outside the radius.
    This gate acts *before* a Telegram message exists. It never changes CPA
    geometry and never delays an aircraft that is already physically observed
    inside the configured radius.

    What counts is the evidence, not the number of rounds. Enough are three reports
    of the aircraft that agree and lie at least nine seconds apart, or two that are
    twenty seconds apart: a flight that kept its course that long is as sure as
    three quick looks. So it works with a picture every five seconds and with one
    every forty.

    Repeated/stale observations do not advance the run. A material CPA jump, a time
    to CPA that does not run down with the clock, or minutes without a report
    restart it, so unrelated snapshots cannot be stitched together into a new alert.
    """
    required = max(1, int(required))
    count = max(0, int(previous_count))
    try:
        radius = float(alert_radius_km)
        current = float(getattr(prediction, "current_distance_km"))
        new_cpa = float(getattr(prediction, "projected_closest_km"))
    except (TypeError, ValueError):
        return False, 0, None, None

    raw_eta = getattr(prediction, "time_to_cpa_s", None)
    try:
        new_eta = float(raw_eta) if raw_eta is not None else None
    except (TypeError, ValueError):
        new_eta = None

    if not qualifies or bool(getattr(prediction, "stale", False)):
        return False, 0, None, None

    pred_state = str(getattr(prediction, "state", "") or "")
    receding_or_excluded = bool(getattr(prediction, "already_passed", False)) or pred_state in {
        "Moving away",
        "Passed",
        "Turning away",
        "Will not approach",
    }
    if fresh_observation and current <= radius and not receding_or_excluded:
        return True, required, new_cpa, new_eta

    if not fresh_observation:
        return False, count, previous_cpa_km, previous_time_to_cpa_s

    # Outside the alert radius, never start or advance confirmation on an aircraft
    # that is actively turning or still far out on a climbing/descending terminal leg
    # (STAR/SID/ATC vectoring). Straight-and-level cruise passes and in-radius passes
    # keep full lead time.
    raw_turn_rate = getattr(prediction, "turn_rate_deg_s", None)
    try:
        turn_rate_dps = abs(float(raw_turn_rate)) if raw_turn_rate is not None else 0.0
    except (TypeError, ValueError):
        turn_rate_dps = 0.0
    if turn_rate_dps >= INITIAL_ALERT_ACTIVE_TURN_RATE_DPS:
        return False, 0, None, None

    eff_vr = vertical_rate_mps
    if eff_vr is None:
        eff_vr = getattr(prediction, "vertical_rate_mps", None)
    if new_eta is not None and eff_vr is not None:
        try:
            vr_f = float(eff_vr)
        except (TypeError, ValueError):
            vr_f = 0.0
        if vr_f <= INITIAL_ALERT_DESCENDING_VR_MPS and new_eta > INITIAL_ALERT_DESCENDING_COMMIT_ETA_S:
            return False, 0, None, None
        if vr_f >= INITIAL_ALERT_CLIMBING_VR_MPS and new_eta > INITIAL_ALERT_CLIMBING_COMMIT_ETA_S:
            return False, 0, None, None

    if observation_gap_s is not None:
        try:
            gap_s = float(observation_gap_s)
        except (TypeError, ValueError):
            gap_s = float("inf")
        if gap_s > INITIAL_ALERT_MAX_OBSERVATION_GAP_S:
            count = 0
            previous_cpa_km = None
            previous_time_to_cpa_s = None
        elif previous_time_to_cpa_s is not None:
            previous_time_to_cpa_s = max(0.0, float(previous_time_to_cpa_s) - max(0.0, gap_s))

    stable = True
    if count > 0 and previous_cpa_km is not None:
        previous_cpa = float(previous_cpa_km)
        cpa_tolerance = max(1.5, radius * 0.18, abs(previous_cpa) * 0.25)
        if abs(new_cpa - previous_cpa) > cpa_tolerance:
            stable = False

    if count > 0 and previous_time_to_cpa_s is not None and new_eta is not None:
        previous_eta = float(previous_time_to_cpa_s)
        eta_tolerance = max(35.0, abs(previous_eta) * 0.20)
        if abs(new_eta - previous_eta) > eta_tolerance:
            stable = False

    if not stable:
        count = 0

    count = min(required, count + 1)
    if evidence_span_s is None:
        return count >= required, count, new_cpa, new_eta
    span_s = float(evidence_span_s) if count > 1 else 0.0
    ready = count >= required and span_s >= (INITIAL_ALERT_MIN_EVIDENCE_S if required > 1 else 0.0)
    ready = ready or (count >= 2 and span_s >= INITIAL_ALERT_LONG_EVIDENCE_S)
    return ready, count, new_cpa, new_eta


def prediction_changed(previous_cpa_km: float | None, new_cpa_km: float, alert_radius_km: float) -> bool:
    """Flag only a material recalculation, not ordinary CPA jitter."""
    if previous_cpa_km is None:
        return False
    previous = float(previous_cpa_km)
    delta = abs(float(new_cpa_km) - previous)
    threshold = max(3.0, float(alert_radius_km) * 0.35, abs(previous) * 0.50)
    return delta >= threshold


def should_finalize_observed_pass(
    prediction,
    observed_closest_km: float | None,
    alert_radius_km: float,
) -> bool:
    """Return whether an active alert has *observably* completed its pass.

    A projected CPA inside the radius is not ground truth.  We only finalize a
    pass after Plane Alerts has actually observed the aircraft inside the user's
    radius and a later fresh trajectory shows it receding from that observed
    minimum.  This prevents close-looking predictions that later turn away from
    being mislabeled as successful passes, while also preventing a genuine
    observed pass from being emitted as a cancellation after route/CPA evidence
    changes.

    Missing/stale ADS-B remains unresolved: stale observations never finalize a
    pass.
    """
    if getattr(prediction, "stale", False) or observed_closest_km is None:
        return False
    try:
        radius = float(alert_radius_km)
        observed = float(observed_closest_km)
        current = float(getattr(prediction, "current_distance_km"))
    except (TypeError, ValueError):
        return False
    if observed > radius:
        return False

    receded_km = current - observed
    if receded_km < max(0.15, radius * 0.01):
        return False

    trend = getattr(prediction, "distance_trend_km_s", None)
    try:
        moving_away = trend is not None and float(trend) >= 0.002
    except (TypeError, ValueError):
        moving_away = False
    state = str(getattr(prediction, "state", "") or "")
    return bool(
        moving_away
        or state in {"Moving away", "Turning away", "Passed"}
        or getattr(prediction, "already_passed", False)
    )


def should_cancel_active_alert(prediction, previous_cpa_km: float | None, alert_radius_km: float) -> bool:
    """Return whether *this cycle* contains credible cancellation evidence."""
    if getattr(prediction, "stale", False):
        return False
    if getattr(prediction, "already_passed", False) or getattr(prediction, "state", "") == "Passed":
        return False
    if getattr(prediction, "enters_alert_radius", False):
        return False

    radius = float(alert_radius_km)
    new_cpa = float(getattr(prediction, "projected_closest_km", radius))
    hysteresis_km = max(2.0, radius * 0.18)
    if new_cpa <= radius + hysteresis_km:
        return False

    previous = float(previous_cpa_km) if previous_cpa_km is not None else None
    materially_worse = previous is None or new_cpa - previous >= max(2.5, radius * 0.22)
    if not materially_worse:
        return False

    trend = getattr(prediction, "distance_trend_km_s", None)
    moving_away = trend is not None and float(trend) >= 0.004
    turning_away = bool(getattr(prediction, "turning_away", False)) or str(getattr(prediction, "state", "")) == "Turning away"
    confidence_score = float(getattr(prediction, "confidence_score", 1.0) if getattr(prediction, "confidence_score", None) is not None else 1.0)

    if moving_away or turning_away:
        return True

    state = str(getattr(prediction, "state", ""))
    clear_miss_margin_km = max(5.0, radius * 0.50)
    clear_confident_miss = (
        state == "Will not approach"
        and new_cpa >= radius + clear_miss_margin_km
        and confidence_score >= 0.58
    )

    extreme_miss_margin_km = max(10.0, radius * 1.00)
    extreme_repeated_miss = (
        state == "Will not approach"
        and new_cpa >= radius + extreme_miss_margin_km
        and confidence_score >= 0.36
    )

    return clear_confident_miss or extreme_repeated_miss


def advance_cancellation_confirmation(previous_count: int, candidate: bool, *, required: int = CANCELLATION_CONFIRMATIONS_REQUIRED) -> tuple[bool, int]:
    """Accumulate credible cancellation evidence without provider-gap starvation."""
    count = max(0, int(previous_count))
    if not candidate:
        return False, count
    count += 1
    return count >= max(1, int(required)), count


def resolve_cancellation_confirmation(
    previous_count: int,
    candidate: bool,
    *,
    fresh_observation: bool,
    prediction,
    route_suppressed: bool = False,
    required: int = CANCELLATION_CONFIRMATIONS_REQUIRED,
) -> tuple[bool, int]:
    """Stabilize cancellation evidence across feed gaps and fresh uncertainty.

    Ordinary neutral cycles retain the existing hysteresis semantics, and stale
    or repeated provider observations preserve prior evidence. A *fresh*
    trajectory-only `Prediction uncertain` cycle is different: it means the
    physical estimator cannot currently support the miss hypothesis, so prior
    trajectory cancellation strikes are cleared. Independent route suppression
    remains authoritative and is not erased by trajectory uncertainty.
    """
    previous = max(0, int(previous_count))
    confirmed, count = advance_cancellation_confirmation(previous, candidate, required=required)

    if not fresh_observation or bool(getattr(prediction, "stale", False)):
        return bool(candidate and previous >= max(1, int(required))), previous

    state = str(getattr(prediction, "state", "") or "")
    if state == "Prediction uncertain" and not route_suppressed:
        return False, 0

    return confirmed, count
