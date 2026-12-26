"""Prediction Lab records about the running alert round: samples of predictions, changes and outcomes.

The functions called ``enqueue_*`` belong to the round. They decide within microseconds whether something is worth
recording and hand it to the recorder; the records themselves are put together in its thread.
"""
from __future__ import annotations

import hashlib
import logging
import math
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from app.prediction_lab_files_v55 import observer_ref
from app.prediction_lab_recorder import EvidenceShare, recorder
from app.shadow_evaluation_v52 import evaluate_snapshot_outcome, feature_flags
from app.version import PREDICTION_VERSION, VERSION

logger = logging.getLogger(__name__)

_SNAPSHOT_INTERVAL_S = 60.0
_MAX_THROTTLE_KEYS = 20_000
_MAX_CLOSEST_KEYS = 20_000
_CLOSEST_RESET_S = 1800.0
_MAX_RECENT_SNAPSHOT_KEYS = 2048
_SCORED_AGE = timedelta(minutes=30)
_OUTCOME_REPEAT_S = 30.0
_CHANGE_REPEAT_S = 5.0
# Evaluations a minute that are looked at closely: those that matter to an alert, and all the others. Each takes
# 1 to 2 ms of the event loop, so together they stay near 2 % of it however many users there are.
_RELEVANT_PER_MINUTE = 600
_BACKGROUND_PER_MINUTE = 120

_relevant_share = EvidenceShare(_RELEVANT_PER_MINUTE)
_background_share = EvidenceShare(_BACKGROUND_PER_MINUTE)
_last_recorded: OrderedDict[tuple[Any, ...], float] = OrderedDict()
_closest_observation: OrderedDict[tuple[int, str], tuple[float, datetime, float]] = OrderedDict()
# Only the writing thread uses this one.
_recent_snapshots: OrderedDict[tuple[int, str], deque[dict[str, Any]]] = OrderedDict()


def recently_recorded(key: tuple[Any, ...], interval_s: float) -> bool:
    """Whether the same thing was recorded less than ``interval_s`` ago. Remembers it when it was not."""
    now = time.monotonic()
    previous = _last_recorded.get(key)
    if previous is not None and now - previous < interval_s:
        return True
    _last_recorded[key] = now
    _last_recorded.move_to_end(key)
    if len(_last_recorded) > _MAX_THROTTLE_KEYS:
        _last_recorded.popitem(last=False)
    return False


def worth_a_look(user_id: int, icao: str, prediction: Any, alert_radius_km: float, *, matters: bool) -> bool:
    """Whether this evaluation is recorded in detail. ``matters``: it decides about an alert right now."""
    if not matters:
        closest = _safe_float(getattr(prediction, "projected_closest_km", None))
        current = _safe_float(getattr(prediction, "current_distance_km", None))
        nearest = min((km for km in (closest, current) if km is not None), default=math.inf)
        matters = nearest <= 1.5 * float(alert_radius_km)
    return (_relevant_share if matters else _background_share).keep(int(user_id), icao)


def worth_a_background_look(user_id: int, icao: str) -> bool:
    return _background_share.keep(int(user_id), icao.lower().strip())


def _horizon_bucket(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    if seconds < 0:
        return "passed_or_invalid"
    if seconds <= 600:
        return "0-10m"
    if seconds <= 1800:
        return "10-30m"
    if seconds <= 3600:
        return "30-60m"
    return ">60m"


def _safe_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _case_id(user_id: int, icao: str, when: datetime) -> str:
    material = f"{observer_ref(user_id)}|{icao}|{when.date().isoformat()}"
    return "case-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _track_closest_observation(user_id: int, icao: str, current_distance_km: Any, diagnostics: dict | None) -> None:
    distance = _safe_float(current_distance_km)
    observed_epoch = _safe_float((diagnostics or {}).get("last_observation_at"))
    if distance is None or distance < 0 or observed_epoch is None or observed_epoch <= 0:
        return
    now_mono = time.monotonic()
    key = (int(user_id), str(icao).lower().strip())
    previous = _closest_observation.get(key)
    if previous is None or now_mono - previous[2] > _CLOSEST_RESET_S or distance <= previous[0]:
        try:
            _closest_observation[key] = (distance, datetime.fromtimestamp(observed_epoch, tz=timezone.utc), now_mono)
        except (OverflowError, OSError, ValueError):
            return
    else:
        _closest_observation[key] = (previous[0], previous[1], now_mono)
    _closest_observation.move_to_end(key)
    if len(_closest_observation) > _MAX_CLOSEST_KEYS:
        _closest_observation.popitem(last=False)


def _source_freshness_text(aircraft: Any) -> str:
    value = getattr(aircraft, "source_freshness_s", None)
    if value is None:
        legacy = getattr(aircraft, "source_freshness", None)
        return "" if legacy is None else str(legacy)
    if isinstance(value, bool):
        return ""
    num = _safe_float(value)
    if num is not None and math.isfinite(num):
        return str(round(num, 3))
    return str(value)


def _snapshot_diagnostics(aircraft: Any, prediction: Any, diagnostics: dict | None) -> dict:
    merged = dict(diagnostics or {})
    try:
        from app.intelligence.prediction_v46 import diagnostics_for
        v46 = diagnostics_for(prediction)
        if v46:
            merged["v46"] = v46
    except Exception:
        logger.debug("v46_prediction_diagnostics_unavailable", exc_info=True)
    try:
        from app.intelligence.airport_terminal_v47 import diagnostics_for as terminal_diagnostics_for
        v47 = terminal_diagnostics_for(prediction)
        if v47:
            merged["v47"] = v47
    except Exception:
        logger.debug("v47_terminal_diagnostics_unavailable", exc_info=True)

    candidates = getattr(aircraft, "source_candidates", ()) or ()
    if isinstance(candidates, dict):
        candidates = list(candidates)
    elif not isinstance(candidates, (list, tuple, set)):
        candidates = [str(candidates)] if candidates else []
    provenance = getattr(aircraft, "field_provenance", None)
    if not isinstance(provenance, dict):
        provenance = {}
    merge_notes = getattr(aircraft, "merge_notes", ()) or ()
    if not isinstance(merge_notes, (list, tuple, set)):
        merge_notes = [str(merge_notes)] if merge_notes else []

    merged["observation"] = {
        "source": str(getattr(aircraft, "source", "") or ""),
        "source_candidates": [str(item) for item in candidates][:8],
        "source_freshness": _source_freshness_text(aircraft),
        "source_freshness_s": _safe_float(getattr(aircraft, "source_freshness_s", None)),
        "data_quality": str(getattr(aircraft, "data_quality", "") or ""),
        "position_age_s": _safe_float(getattr(aircraft, "position_age_s", None)),
        "field_provenance": {str(key): str(value) for key, value in list(provenance.items())[:16]},
        "merge_notes": [str(item)[:160] for item in list(merge_notes)[:8]],
    }
    merged["proximity_3d"] = {
        "available": bool(getattr(prediction, "three_d_available", False)),
        "observer_altitude_known": bool(getattr(prediction, "observer_altitude_known", False)),
        "current_vertical_separation_m": _safe_float(getattr(prediction, "current_vertical_separation_m", None)),
        "projected_closest_3d_km": _safe_float(getattr(prediction, "projected_closest_3d_km", None)),
        "projected_closest_3d_lower_bound_km": _safe_float(getattr(prediction, "projected_closest_3d_lower_bound_km", None)),
        "time_to_3d_cpa_s": _safe_float(getattr(prediction, "time_to_3d_cpa_s", None)),
        "horizontal_at_3d_cpa_km": _safe_float(getattr(prediction, "horizontal_at_3d_cpa_km", None)),
        "vertical_at_3d_cpa_m": _safe_float(getattr(prediction, "vertical_at_3d_cpa_m", None)),
        "altitude_confidence": str(getattr(prediction, "altitude_confidence", "Unavailable") or "Unavailable"),
        "altitude_uncertainty_m": _safe_float(getattr(prediction, "altitude_uncertainty_m", None)),
        "altitude_relevance_applied": bool(getattr(prediction, "altitude_relevance_applied", False)),
        "altitude_relevance_reason": str(getattr(prediction, "altitude_relevance_reason", "") or "")[:500],
    }
    try:
        from app.intelligence.diagnostics_v6 import classify_observation_freshness
        pos_age = _safe_float(getattr(aircraft, "position_age_s", None))
        has_pos = getattr(aircraft, "latitude", None) is not None and getattr(aircraft, "longitude", None) is not None
        pred_stale = bool(getattr(prediction, "stale", False))
        freshness_status, coverage_status = classify_observation_freshness(
            observation_age_s=pos_age,
            has_position=has_pos,
            prediction_stale=pred_stale,
        )
        merged["v6_diagnostics"] = {
            "freshness_status": freshness_status,
            "coverage_status": coverage_status,
            "terrain_los_status": str(merged.get("v6_terrain_los_status", "unknown")),
            "terrain_data_version": str(merged.get("v6_terrain_data_version", "UNAVAILABLE")),
            "terrain_data_quality": str(merged.get("v6_terrain_data_quality", "missing")),
            "terrain_reason_code": str(merged.get("v6_terrain_reason_code", "TERRAIN_NOT_EVALUATED")),
            "airport_classification": str(merged.get("v6_airport_classification", "OVERFLIGHT")),
            "airport_reason_code": str(merged.get("v6_airport_reason_code", "NO_AIRPORT_EVAL")),
            "eta_cpa_root_cause": str(merged.get("v6_eta_cpa_root_cause", "NOMINAL")),
        }
    except Exception:
        logger.debug("v6_diagnostics_unavailable", exc_info=True)
    return merged


def snapshot_document(*, user_id: int, aircraft: Any, prediction: Any, alert_radius_km: float, qualifies: bool,
                      route_suppressed: bool, now: datetime, route_reason: str = "", diagnostics: dict | None = None) -> dict[str, Any]:
    icao = str(getattr(aircraft, "icao24", "") or "").lower().strip()
    t_cpa = _safe_float(getattr(prediction, "time_to_cpa_s", None))
    return {
        "kind": "prediction", "case_id": _case_id(user_id, icao, now), "release_version": VERSION,
        "prediction_version": PREDICTION_VERSION, "shadow_feature_flags": feature_flags(),
        "diagnostics": diagnostics or {}, "captured_at": now, "expires_at": now + timedelta(days=8),
        "user_id": int(user_id), "aircraft_icao24": icao,
        "callsign": str(getattr(aircraft, "callsign", "") or "").strip(),
        "aircraft_type": str(getattr(aircraft, "aircraft_type", "") or ""),
        "trajectory_observation": {
            "latitude": _safe_float(getattr(aircraft, "latitude", None)), "longitude": _safe_float(getattr(aircraft, "longitude", None)),
            "altitude_m": _safe_float(getattr(aircraft, "altitude", None)), "heading_deg": _safe_float(getattr(aircraft, "heading", None)),
            "speed_kts": _safe_float(getattr(aircraft, "ground_speed", None)), "vertical_rate_mps": _safe_float(getattr(aircraft, "vertical_rate_mps", None)),
            "position_age_s": _safe_float(getattr(aircraft, "position_age_s", None)),
        },
        "current_distance_km": _safe_float(getattr(prediction, "current_distance_km", None)),
        "current_slant_km": _safe_float(getattr(prediction, "current_slant_km", None)),
        "projected_closest_km": _safe_float(getattr(prediction, "projected_closest_km", None)),
        "projected_closest_3d_km": _safe_float(getattr(prediction, "projected_closest_3d_km", None)),
        "projected_closest_3d_lower_bound_km": _safe_float(getattr(prediction, "projected_closest_3d_lower_bound_km", None)),
        "time_to_cpa_s": t_cpa, "time_to_3d_cpa_s": _safe_float(getattr(prediction, "time_to_3d_cpa_s", None)),
        "horizon_bucket": _horizon_bucket(t_cpa), "state": str(getattr(prediction, "state", "") or ""),
        "decision_reason": str(getattr(prediction, "reason", "") or "")[:500], "confidence": str(getattr(prediction, "confidence", "") or ""),
        "confidence_score": _safe_float(getattr(prediction, "confidence_score", None)), "enters_alert_radius": bool(getattr(prediction, "enters_alert_radius", False)),
        "altitude_relevance_applied": bool(getattr(prediction, "altitude_relevance_applied", False)),
        "altitude_confidence": str(getattr(prediction, "altitude_confidence", "Unavailable") or "Unavailable"),
        "alert_radius_km": float(alert_radius_km), "qualifies": bool(qualifies), "route_suppressed": bool(route_suppressed),
        "route_reason": str(route_reason or "")[:500], "coverage_mode": "regional_adsb_current_predictor", "coverage_missing": False, "shadow_only": False,
    }


def _remember_snapshot(doc: dict[str, Any]) -> None:
    """Keep what is needed to compare the predictions with the outcome later (runs in the writing thread)."""
    key = (doc["user_id"], doc["aircraft_icao24"])
    kept = {name: value for name, value in doc.items() if name not in {"diagnostics", "trajectory_observation", "decision_reason", "route_reason"}}
    kept["diagnostics"] = {"v46": doc["diagnostics"].get("v46")}
    _recent_snapshots.setdefault(key, deque(maxlen=24)).append(kept)
    _recent_snapshots.move_to_end(key)
    while len(_recent_snapshots) > _MAX_RECENT_SNAPSHOT_KEYS or next(iter(_recent_snapshots.values()))[-1]["captured_at"] < doc["captured_at"] - _SCORED_AGE:
        _recent_snapshots.popitem(last=False)


def trajectory_change_document(
    *,
    user_id: int,
    aircraft: Any,
    prediction: Any,
    change_kind: str,
    now: datetime,
    notification_id: str | None = None,
    stage: str = "",
    pre_change_mistake: dict[str, Any] | None = None,
    alert_radius_km: float = 0.0,
) -> dict[str, Any]:
    icao = str(getattr(aircraft, "icao24", "") or "").lower().strip()
    return {
        "kind": str(change_kind or "trajectory_updated"),
        "case_id": _case_id(user_id, icao, now),
        "notification_id": str(notification_id or ""),
        "stage": str(stage or ""),
        "release_version": VERSION,
        "prediction_version": PREDICTION_VERSION,
        "captured_at": now,
        "user_id": int(user_id),
        "aircraft_icao24": icao,
        "callsign": str(getattr(aircraft, "callsign", "") or "").strip(),
        "aircraft_type": str(getattr(aircraft, "aircraft_type", "") or ""),
        "alert_radius_km": float(alert_radius_km),
        "projected_closest_km": _safe_float(getattr(prediction, "projected_closest_km", None)),
        "time_to_cpa_s": _safe_float(getattr(prediction, "time_to_cpa_s", None)),
        "state": str(getattr(prediction, "state", "") or ""),
        "confidence": str(getattr(prediction, "confidence", "") or ""),
        "pre_change_mistake": dict(pre_change_mistake or {}),
        "shadow_only": False,
    }


def enqueue_trajectory_change(
    *,
    user_id: int,
    aircraft: Any,
    prediction: Any,
    change_kind: str,
    notification_id: str | None = None,
    stage: str = "",
    pre_change_mistake: dict[str, Any] | None = None,
    alert_radius_km: float = 0.0,
) -> None:
    """Record every change or cancellation of an alert that is already out."""
    ac = _copied(aircraft, ("icao24", "callsign", "aircraft_type"))
    if not str(ac.icao24 or "").strip() or recently_recorded(
        ("change", int(user_id), ac.icao24, str(change_kind), str(notification_id or "")), _CHANGE_REPEAT_S
    ):
        return
    pred = _copied(prediction, ("projected_closest_km", "time_to_cpa_s", "state", "confidence"))
    now = datetime.now(timezone.utc)
    recorder.put(lambda: [trajectory_change_document(
        user_id=user_id,
        aircraft=ac,
        prediction=pred,
        change_kind=change_kind,
        now=now,
        notification_id=notification_id,
        stage=stage,
        pre_change_mistake=pre_change_mistake,
        alert_radius_km=alert_radius_km,
    )])


def outcome_documents(*, user_id: int, aircraft: Any, outcome: str, observed_closest_km: float,
                      final_prediction: Any, now: datetime, observed_closest_at: datetime | None = None,
                      previous_projected_closest_km: float | None = None,
                      route_suppressed: bool = False, route_reason: str = "",
                      notification_id: str | None = None,
                      pre_change_mistake: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """What became of an alert, and how good the predictions of the last half hour were."""
    icao = str(getattr(aircraft, "icao24", "") or "").lower().strip()
    previous_cpa = _safe_float(previous_projected_closest_km)
    observed_pass = str(outcome) == "passed"
    doc = {
        "kind": "outcome", "case_id": _case_id(user_id, icao, now), "notification_id": str(notification_id or ""),
        "release_version": VERSION, "prediction_version": PREDICTION_VERSION,
        "outcome_basis": "observed_in_radius_pass" if observed_pass else "lifecycle_transition_only", "scoreable": bool(observed_pass),
        "captured_at": now, "expires_at": now + timedelta(days=8), "user_id": int(user_id), "aircraft_icao24": icao,
        "callsign": str(getattr(aircraft, "callsign", "") or "").strip(), "aircraft_type": str(getattr(aircraft, "aircraft_type", "") or ""),
        "outcome": str(outcome), "observed_closest_km": float(observed_closest_km), "observed_closest_at": observed_closest_at,
        "previous_projected_closest_km": previous_cpa, "final_projected_closest_km": _safe_float(getattr(final_prediction, "projected_closest_km", None)),
        "final_projected_closest_3d_km": _safe_float(getattr(final_prediction, "projected_closest_3d_km", None)),
        "final_projected_closest_3d_lower_bound_km": _safe_float(getattr(final_prediction, "projected_closest_3d_lower_bound_km", None)),
        "final_time_to_cpa_s": _safe_float(getattr(final_prediction, "time_to_cpa_s", None)), "final_time_to_3d_cpa_s": _safe_float(getattr(final_prediction, "time_to_3d_cpa_s", None)),
        "final_state": str(getattr(final_prediction, "state", "") or ""), "final_confidence": str(getattr(final_prediction, "confidence", "") or ""),
        "final_altitude_relevance_applied": bool(getattr(final_prediction, "altitude_relevance_applied", False)), "route_suppressed": bool(route_suppressed),
        "route_reason": str(route_reason or "")[:500], "pre_change_mistake": dict(pre_change_mistake or {}),
        "coverage_mode": "regional_adsb_current_predictor", "coverage_missing": False, "shadow_only": False,
    }
    documents = [doc]
    if doc["scoreable"]:
        for snapshot in list(_recent_snapshots.get((int(user_id), icao), ())):
            if snapshot["captured_at"] < now - _SCORED_AGE:
                continue
            for row in evaluate_snapshot_outcome(snapshot, doc):
                row["kind"] = "shadow_evaluation"
                row["case_id"] = doc["case_id"]
                row["captured_at"] = now
                row["coverage_missing"] = False
                row["shadow_only"] = row.get("model_role") != "production-control"
                documents.append(row)
    return documents


_AIRCRAFT_FIELDS = ("icao24", "callsign", "aircraft_type", "latitude", "longitude", "altitude", "heading", "ground_speed", "vertical_rate_mps", "position_age_s")
_PREDICTION_FIELDS = (
    "time_to_cpa_s", "time_to_3d_cpa_s", "current_distance_km", "current_slant_km", "projected_closest_km", "projected_closest_3d_km",
    "projected_closest_3d_lower_bound_km", "state", "reason", "confidence", "confidence_score", "enters_alert_radius", "altitude_relevance_applied", "altitude_confidence",
)


def _copied(source: Any, names: tuple[str, ...]) -> SimpleNamespace:
    """The values as they are now. The round goes on changing its objects while the record waits."""
    return SimpleNamespace(**{name: getattr(source, name, None) for name in names})


def enqueue_snapshot(*, user_id, aircraft, prediction, alert_radius_km, qualifies, route_suppressed, route_reason="", diagnostics=None, context=None):
    """Record how the round sees an aircraft, at most once a minute for each view of it.

    ``context`` is the evaluation context of diagnostics_runtime_v6. Its details are worked out only for a
    record that is really made.
    """
    icao = str(getattr(aircraft, "icao24", "") or "").lower().strip()
    if not icao:
        return
    distance = _safe_float(getattr(prediction, "current_distance_km", None))
    if distance is not None and distance <= 1.5 * float(alert_radius_km):  # others cannot end as a pass right now
        _track_closest_observation(user_id, icao, distance, diagnostics)
    kept = context.recorded if context is not None else worth_a_look(
        user_id, icao, prediction, alert_radius_km, matters=bool(qualifies or route_suppressed)
    )
    if not kept or recently_recorded((
        "snapshot", int(user_id), icao, str(getattr(prediction, "state", "") or ""), str(getattr(prediction, "confidence", "") or ""),
        bool(qualifies), bool(route_suppressed), str(route_reason or "")[:100],
    ), _SNAPSHOT_INTERVAL_S):
        return
    details = {**(diagnostics or {}), **(context.snapshot_fields() if context is not None else {})}
    merged = _snapshot_diagnostics(aircraft, prediction, details)
    ac, pred, now = _copied(aircraft, _AIRCRAFT_FIELDS), _copied(prediction, _PREDICTION_FIELDS), datetime.now(timezone.utc)

    def build() -> list[dict[str, Any]]:
        doc = snapshot_document(
            user_id=user_id, aircraft=ac, prediction=pred, alert_radius_km=alert_radius_km, qualifies=qualifies,
            route_suppressed=route_suppressed, now=now, route_reason=route_reason, diagnostics=merged,
        )
        _remember_snapshot(doc)
        return [doc]

    recorder.put(build, routine=True)


def enqueue_outcome(*, user_id, aircraft, outcome, observed_closest_km, final_prediction, **details):
    """Record how an alert ended."""
    icao = str(getattr(aircraft, "icao24", "") or "").lower().strip()
    if not icao:
        return
    tracked = _closest_observation.pop((int(user_id), icao), None)
    if recently_recorded(("outcome", int(user_id), icao, str(outcome)), _OUTCOME_REPEAT_S):
        return
    observed = _safe_float(observed_closest_km)
    if tracked is not None and observed is not None and abs(tracked[0] - observed) <= max(0.05, observed * 0.01):
        details.setdefault("observed_closest_at", tracked[1])
    ac, pred, now = _copied(aircraft, ("icao24", "callsign", "aircraft_type")), _copied(final_prediction, _PREDICTION_FIELDS), datetime.now(timezone.utc)
    recorder.put(lambda: outcome_documents(
        user_id=user_id, aircraft=ac, outcome=outcome, observed_closest_km=observed_closest_km, final_prediction=pred, now=now, **details,
    ))
