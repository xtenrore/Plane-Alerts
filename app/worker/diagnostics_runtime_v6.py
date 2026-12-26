"""Phase 1 pure runtime decision-diagnostic capture for Plane Alerts.

Records per-evaluation evidence (observation freshness/source/relative geometry/track
history, predicted CPA/ETA/confidence/uncertainty, explainable airport/arrival
classification, non-blocking terrain LOS status, and final decision + stable reason
code) without altering qualification, suppression, cancellation, ETA, CPA, or
notification timing.

Working out that evidence costs more than a millisecond for each user and aircraft, so it happens only for the
evaluations that are recorded: every step in the life of an alert, and as many others as the server can afford
(prediction_lab_audit.worth_a_look).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
import time
from typing import Any, Mapping, Sequence

from app.intelligence import airport_terminal_v47 as terminal_v47
from app.intelligence import route_guard, route_history as route_mod
from app.intelligence.airport_arrival_v6 import AirportArrivalExplanation, evaluate_airport_arrival_v6
from app.intelligence.diagnostics_v6 import (
    DEFAULT_DIAGNOSTIC_COLLECTOR_V6,
    DecisionDiagnosticRecord,
    DiagnosticCollectorV6,
    anonymize_observer_reference,
    is_diagnostics_v6_enabled,
    normalize_v6_feedback_reason,
)
from app.intelligence.eta_cpa_v6 import EtaCpaDiagnosis, diagnose_eta_cpa
from app.intelligence.terrain_visibility_v6 import (
    TerrainLineOfSightResult,
    evaluate_pass_terrain_visibility,
)
from app.intelligence.trajectory import HistorySample, bearing_deg, haversine_km
from app.prediction_lab_audit import recently_recorded, worth_a_background_look, worth_a_look
from app.prediction_lab_files_v55 import observer_ref as spool_observer_ref
from app.prediction_lab_recorder import recorder
from app.version import PREDICTION_VERSION, VERSION

logger = logging.getLogger(__name__)

_SPOOL_THROTTLE_S = 45.0


@dataclass(slots=True)
class Phase1Evidence:
    """What was seen and worked out about one aircraft evaluation."""

    observation_source: str
    observed_at_s: float | None
    effective_age_s: float
    airport_eval: AirportArrivalExplanation
    terrain_eval: TerrainLineOfSightResult
    eta_cpa_eval: EtaCpaDiagnosis


@dataclass(slots=True)
class Phase1EvaluationContext:
    """The inputs of one aircraft evaluation. The evidence is worked out when somebody asks for it."""

    user_id: int
    user_lat: float
    user_lon: float
    observer_elevation_m: float | None
    alert_radius_km: float
    aircraft: Any
    prediction: Any
    samples: list[HistorySample]
    results_by_provider: Mapping[str, Sequence[Any]] | None
    live_qualifies: bool
    active: bool
    live_route_suppressed: bool
    live_route_reason: str
    initial_confirmations_pending: int
    now_epoch_s: float
    terrain_cache: Any | None
    precomputed_terrain_eval: TerrainLineOfSightResult | None
    recorded: bool  # among the evaluations that are looked at closely
    _evidence: Phase1Evidence | None = field(default=None, repr=False)

    def evidence(self) -> Phase1Evidence | None:
        if self._evidence is None:
            try:
                self._evidence = _collect_evidence(self)
            except Exception:
                logger.debug("phase1_evidence_failed", exc_info=True)
        return self._evidence

    def snapshot_fields(self) -> dict[str, Any]:
        found = self.evidence() if self.recorded else None
        if found is None:
            return {}
        terrain, airport, eta_cpa = found.terrain_eval, found.airport_eval, found.eta_cpa_eval
        return {
            "v6_terrain_los_status": terrain.status,
            "v6_terrain_data_version": terrain.terrain_data_version,
            "v6_terrain_data_quality": terrain.terrain_data_quality if hasattr(terrain, "terrain_data_quality") else terrain.terrain_quality,
            "v6_terrain_reason_code": terrain.reason_code,
            "v6_airport_classification": airport.classification,
            "v6_airport_code": airport.matched_airport_icao or airport.matched_airport_iata,
            "v6_runway_id": airport.matched_runway_id,
            "v6_airport_reason_code": airport.reason_code,
            "v6_eta_cpa_root_cause": eta_cpa.primary_driver,
            "v6_eta_uncertainty_s": eta_cpa.eta_uncertainty_s,
            "v6_cpa_uncertainty_km": eta_cpa.cpa_uncertainty_km,
        }


def _finite(value: Any) -> float | None:
    try:
        if value is None:
            return None
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _resolve_observation_source(aircraft: Any, results_by_provider: Mapping[str, Sequence[Any]] | None) -> str:
    for attr in ("source_provider", "source"):
        raw = str(getattr(aircraft, attr, "") or "").strip()
        if raw:
            return raw
    icao = str(getattr(aircraft, "icao24", "") or "").lower().strip()
    if icao and isinstance(results_by_provider, Mapping):
        for provider_name, items in results_by_provider.items():
            try:
                if any(str(getattr(item, "icao24", "") or "").lower().strip() == icao for item in (items or ())):
                    return str(provider_name)
            except Exception:
                continue
    return "adsb_regional"


def _resolve_observer_ref(user_id: int, user_lat: float, user_lon: float) -> str:
    try:
        return spool_observer_ref(int(user_id))
    except Exception:
        return anonymize_observer_reference(user_lat, user_lon, f"u{int(user_id)}")


def _build_relative_track_summary(
    samples: Sequence[HistorySample],
    *,
    user_lat: float,
    user_lon: float,
    reference_now_s: float,
) -> list[dict[str, Any]]:
    """Build privacy-safe observer-relative polar track points (never raw coordinates)."""
    summary: list[dict[str, Any]] = []
    for sample in list(samples)[-6:]:
        s_lat = _finite(getattr(sample, "latitude", None))
        s_lon = _finite(getattr(sample, "longitude", None))
        s_ts = _finite(getattr(sample, "timestamp", None))
        if None in (s_lat, s_lon, s_ts):
            continue
        dist_km = haversine_km(float(user_lat), float(user_lon), float(s_lat), float(s_lon))
        brg_deg = bearing_deg(float(user_lat), float(user_lon), float(s_lat), float(s_lon))
        alt_m = _finite(getattr(sample, "altitude_m", None))
        spd_kt = _finite(getattr(sample, "speed_kts", None))
        hdg_deg = _finite(getattr(sample, "heading_deg", None))
        summary.append(
            {
                "dt_s": round(float(s_ts) - float(reference_now_s), 2),
                "dist_km": round(dist_km, 3),
                "bearing_deg": round(brg_deg, 1),
                "alt_ft": round(alt_m * 3.28084, 0) if alt_m is not None else None,
                "gs_kt": round(spd_kt, 1) if spd_kt is not None else None,
                "hdg_deg": round(hdg_deg, 1) if hdg_deg is not None else None,
            }
        )
    return summary


def _describe_trajectory_evidence(
    *,
    prediction: Any,
    alert_radius_km: float,
    sample_count: int,
) -> str:
    stale = bool(getattr(prediction, "stale", False))
    current_km = _finite(getattr(prediction, "current_distance_km", None))
    three_d = bool(getattr(prediction, "three_d_available", False))
    alt_rel = bool(getattr(prediction, "altitude_relevance_applied", False))
    state = str(getattr(prediction, "state", "") or "unknown")
    if stale:
        mode = "stale_freshness_guard"
    elif current_km is not None and current_km <= float(alert_radius_km):
        mode = "direct_in_radius_v44"
    elif alt_rel:
        mode = "midpoint_age_aware_3d_suppressed_v53"
    elif three_d:
        mode = "midpoint_age_aware_3d_v53"
    else:
        mode = "midpoint_age_aware_2d_v53"
    return f"{mode}:samples={int(sample_count)}:state={state}"


def prepare_phase1_evaluation_context(
    *,
    user_id: int,
    user_lat: float,
    user_lon: float,
    observer_elevation_m: float | None,
    alert_radius_km: float,
    aircraft: Any,
    prediction: Any,
    samples: Sequence[HistorySample],
    results_by_provider: Mapping[str, Sequence[Any]] | None,
    live_qualifies: bool,
    active: bool,
    live_route_suppressed: bool,
    live_route_reason: str,
    initial_confirmations_pending: int = 0,
    now_epoch_s: float | None = None,
    terrain_cache: Any | None = None,
    precomputed_terrain_eval: TerrainLineOfSightResult | None = None,
) -> Phase1EvaluationContext | None:
    """Note the inputs of an evaluation. Never changes a live alert decision."""
    if not is_diagnostics_v6_enabled():
        return None
    return Phase1EvaluationContext(
        user_id=int(user_id),
        user_lat=float(user_lat),
        user_lon=float(user_lon),
        observer_elevation_m=observer_elevation_m,
        alert_radius_km=float(alert_radius_km),
        aircraft=aircraft,
        prediction=prediction,
        samples=list(samples or ()),
        results_by_provider=results_by_provider,
        live_qualifies=bool(live_qualifies),
        active=bool(active),
        live_route_suppressed=bool(live_route_suppressed),
        live_route_reason=str(live_route_reason or ""),
        initial_confirmations_pending=int(initial_confirmations_pending),
        now_epoch_s=float(now_epoch_s if now_epoch_s is not None else time.time()),
        terrain_cache=terrain_cache,
        precomputed_terrain_eval=precomputed_terrain_eval,
        recorded=worth_a_look(
            int(user_id), str(getattr(aircraft, "icao24", "") or "").lower().strip(), prediction, float(alert_radius_km),
            matters=bool(live_qualifies or active or live_route_suppressed),
        ),
    )


def _collect_evidence(ctx: Phase1EvaluationContext) -> Phase1Evidence:
    aircraft, prediction, radius_km = ctx.aircraft, ctx.prediction, ctx.alert_radius_km
    observed_at = max((float(sample.timestamp) for sample in ctx.samples), default=None)
    raw_age = _finite(getattr(aircraft, "position_age_s", None)) or 0.0

    # Read-only lookup of already-cached destination info (never triggers HTTP).
    dest_airport = None
    route_plausible = False
    flight_key = route_mod.normalize_flight_key(getattr(aircraft, "callsign", ""))
    cached_entry = route_guard.destination_resolver.cached(flight_key) if flight_key else None
    if cached_entry is not None and cached_entry.resolution is not None:
        dest_airport = cached_entry.resolution.route.destination
        route_plausible = bool(cached_entry.resolution.route.plausible)

    airport_eval = evaluate_airport_arrival_v6(
        aircraft=aircraft,
        prediction=prediction,
        samples=ctx.samples,
        user_lat=ctx.user_lat,
        user_lon=ctx.user_lon,
        alert_radius_km=radius_km,
        candidate_airport=terminal_v47.airport_for_info(dest_airport) if dest_airport is not None else None,
        destination_airport=dest_airport,
        route_plausible=route_plausible,
        now=ctx.now_epoch_s,
    )

    terrain_eval = ctx.precomputed_terrain_eval
    if terrain_eval is None:
        ac_lat = _finite(getattr(aircraft, "latitude", None))
        ac_lon = _finite(getattr(aircraft, "longitude", None))
        cur_dist = _finite(getattr(prediction, "current_distance_km", None))
        if cur_dist is None and ac_lat is not None and ac_lon is not None:
            cur_dist = haversine_km(ctx.user_lat, ctx.user_lon, ac_lat, ac_lon)
        terrain_eval = evaluate_pass_terrain_visibility(
            observer_lat=ctx.user_lat,
            observer_lon=ctx.user_lon,
            observer_elevation_m=ctx.observer_elevation_m,
            aircraft_lat=ac_lat,
            aircraft_lon=ac_lon,
            aircraft_altitude_m=_finite(getattr(aircraft, "altitude", None)),
            prediction=prediction,
            alert_radius_km=radius_km,
            cache=ctx.terrain_cache,
            trigger_fetch=bool(ctx.live_qualifies or ctx.active or (cur_dist is not None and cur_dist <= radius_km)),
            altitude_uncertainty_m=_finite(getattr(prediction, "altitude_uncertainty_m", None)) or 75.0,
        )

    return Phase1Evidence(
        observation_source=_resolve_observation_source(aircraft, ctx.results_by_provider),
        observed_at_s=observed_at,
        effective_age_s=max(raw_age, ctx.now_epoch_s - observed_at) if observed_at is not None else raw_age,
        airport_eval=airport_eval,
        terrain_eval=terrain_eval,
        eta_cpa_eval=diagnose_eta_cpa(
            prediction=prediction,
            samples=ctx.samples,
            alert_radius_km=radius_km,
            now=ctx.now_epoch_s,
            airport_classification=airport_eval.classification,
            airport_alert_changed=ctx.live_route_suppressed,
            initial_confirmations_pending=ctx.initial_confirmations_pending,
        ),
    )


def _is_alert_step(final_decision: str, stable_reason_code: str) -> bool:
    """A new alert, its end, or a message that did not get through: always recorded."""
    return final_decision in {"alert", "cancel", "delivery_failure"} and stable_reason_code != "ALERT_UPDATED_ACTIVE_STAGE"


def _should_spool_record(final_decision: str, stable_reason_code: str, live_route_suppressed: bool) -> bool:
    if final_decision in {"alert", "cancel", "delivery_failure"}:
        return True
    if live_route_suppressed:
        return True
    if stable_reason_code in {
        "SUPPRESSED_ROUTE_DESTINATION_GATE",
        "SUPPRESSED_ROUTE_LOOKUP_PENDING_HOLD",
        "SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED",
        "SUPPRESSED_SINGLE_SAMPLE_RECEDING_IN_RADIUS",
        "SUPPRESSED_CANCELLED_LATCH",
        "SUPPRESSED_ALTITUDE_3D_RELEVANCE",
        "SUPPRESSED_LOW_CONFIDENCE",
    }:
        return True
    return False


def _enqueue_spool_diagnostic(user_id: int, record: DecisionDiagnosticRecord) -> None:
    alert_step = _is_alert_step(record.final_decision, record.stable_reason_code)
    if not alert_step and recently_recorded(
        ("diagnostic", int(user_id), record.icao, record.final_decision, record.stable_reason_code), _SPOOL_THROTTLE_S
    ):
        return
    now_dt = datetime.now(timezone.utc)

    def build() -> list[dict[str, Any]]:
        case_seed = f"{record.observer_ref}|{record.icao.lower()}|{now_dt.date().isoformat()}"
        return [{
            "kind": "diagnostic_v6",
            "case_id": "case-" + hashlib.sha256(case_seed.encode("utf-8")).hexdigest()[:24],
            "release_version": VERSION,
            "prediction_version": PREDICTION_VERSION,
            "captured_at": now_dt,
            "expires_at": now_dt + timedelta(days=8),
            "observer_ref": record.observer_ref,
            "aircraft_icao24": record.icao.lower(),
            "callsign": record.callsign or "",
            "coverage_missing": record.coverage_status == "unknown",
            "shadow_only": False,
            "diagnostic_record": record.to_dict(),
        }]

    recorder.put(build, routine=not alert_step)


def finalize_phase1_decision(
    ctx: Phase1EvaluationContext | None,
    *,
    final_decision: str,
    stable_reason_code: str,
    notification_id: str | None = None,
    collector: DiagnosticCollectorV6 | None = None,
) -> DecisionDiagnosticRecord | None:
    """Finalize and store a privacy-safe Phase 1 `DecisionDiagnosticRecord`."""
    target_collector = collector or DEFAULT_DIAGNOSTIC_COLLECTOR_V6
    if ctx is None or not target_collector.is_active():
        return None
    if collector is None and not ctx.recorded and not _is_alert_step(final_decision, stable_reason_code):
        return None
    found = ctx.evidence()
    if found is None:
        return None
    try:
        ac = ctx.aircraft
        pred = ctx.prediction
        ac_lat = _finite(getattr(ac, "latitude", None))
        ac_lon = _finite(getattr(ac, "longitude", None))
        has_pos = ac_lat is not None and ac_lon is not None
        rel_dist = _finite(getattr(pred, "current_distance_km", None))
        if rel_dist is None and has_pos:
            rel_dist = haversine_km(ctx.user_lat, ctx.user_lon, float(ac_lat), float(ac_lon))
        rel_brg = (
            bearing_deg(ctx.user_lat, ctx.user_lon, float(ac_lat), float(ac_lon))
            if has_pos
            else None
        )
        alt_m = _finite(getattr(ac, "altitude", None))
        vr_mps = _finite(getattr(ac, "vertical_rate_mps", None))
        gs_kt = _finite(getattr(ac, "ground_speed", None))
        if gs_kt is None:
            vel_mps = _finite(getattr(ac, "velocity", None))
            if vel_mps is not None:
                gs_kt = vel_mps * 1.9438444924406
        hdg_deg = _finite(getattr(ac, "heading", None))

        obs_ref = _resolve_observer_ref(ctx.user_id, ctx.user_lat, ctx.user_lon)
        track_summary = _build_relative_track_summary(
            ctx.samples,
            user_lat=ctx.user_lat,
            user_lon=ctx.user_lon,
            reference_now_s=ctx.now_epoch_s,
        )
        track_evidence = _describe_trajectory_evidence(
            prediction=pred,
            alert_radius_km=ctx.alert_radius_km,
            sample_count=len(ctx.samples),
        )

        record = target_collector.capture(
            icao=str(getattr(ac, "icao24", "") or "UNKNOWN"),
            callsign=getattr(ac, "callsign", None),
            observer_ref_override=obs_ref,
            observation_timestamp_s=found.observed_at_s,
            observation_source=found.observation_source,
            observation_age_s=found.effective_age_s,
            has_position=has_pos,
            prediction_stale=bool(getattr(pred, "stale", False)),
            live_freshness_limit_s=found.eta_cpa_eval.freshness_limit_s,
            relative_distance_km=rel_dist,
            relative_bearing_deg=rel_brg,
            altitude_ft=(alt_m * 3.28084) if alt_m is not None else None,
            vertical_rate_fpm=(vr_mps * 196.850394) if vr_mps is not None else None,
            ground_speed_kt=gs_kt,
            heading_deg=hdg_deg,
            track_history_points=len(ctx.samples),
            track_history_summary=track_summary,
            track_evidence_used=track_evidence,
            predicted_cpa_km=_finite(getattr(pred, "projected_closest_km", None)),
            predicted_cpa_3d_km=_finite(getattr(pred, "projected_closest_3d_km", None)),
            predicted_eta_s=_finite(getattr(pred, "time_to_cpa_s", None)),
            predicted_radius_entry_s=_finite(getattr(pred, "radius_entry_s", None)),
            confidence=_finite(getattr(pred, "confidence_score", None)),
            confidence_label=str(getattr(pred, "confidence", "") or "") or None,
            uncertainty_km=found.eta_cpa_eval.cpa_uncertainty_km,
            eta_uncertainty_s=found.eta_cpa_eval.eta_uncertainty_s,
            airport_eval=found.airport_eval,
            live_route_suppressed=ctx.live_route_suppressed,
            live_route_reason=ctx.live_route_reason,
            terrain_eval=found.terrain_eval,
            eta_cpa_eval=found.eta_cpa_eval,
            final_decision=final_decision,
            stable_reason_code=stable_reason_code,
            notification_id=notification_id,
            now_epoch_s=ctx.now_epoch_s,
        )
        if record is not None and collector is None and _should_spool_record(
            record.final_decision,
            record.stable_reason_code,
            ctx.live_route_suppressed,
        ):
            _enqueue_spool_diagnostic(ctx.user_id, record)
        return record
    except Exception:
        logger.debug("phase1_finalize_decision_failed", exc_info=True)
        return None


def record_missing_coverage_diagnostic(
    *,
    user_id: int,
    user_lat: float,
    user_lon: float,
    aircraft: Any,
    results_by_provider: Mapping[str, Sequence[Any]] | None = None,
    stable_reason_code: str = "MISSING_ADSB_POSITION",
    collector: DiagnosticCollectorV6 | None = None,
    now_epoch_s: float | None = None,
) -> DecisionDiagnosticRecord | None:
    """Record missing aircraft position/coverage strictly as `unknown`, never hit or miss."""
    target_collector = collector or DEFAULT_DIAGNOSTIC_COLLECTOR_V6
    if not target_collector.is_active():
        return None
    if collector is None and not worth_a_background_look(user_id, str(getattr(aircraft, "icao24", "") or "")):
        return None
    try:
        obs_ref = _resolve_observer_ref(user_id, user_lat, user_lon)
        return target_collector.capture(
            icao=str(getattr(aircraft, "icao24", "") or "UNKNOWN"),
            callsign=getattr(aircraft, "callsign", None),
            observer_ref_override=obs_ref,
            observation_timestamp_s=None,
            observation_source=_resolve_observation_source(aircraft, results_by_provider),
            observation_age_s=None,
            has_position=False,
            prediction_stale=True,
            track_history_points=0,
            track_evidence_used="missing_position_coverage_unknown",
            final_decision="unknown_coverage",
            stable_reason_code=stable_reason_code,
            now_epoch_s=now_epoch_s,
        )
    except Exception:
        logger.debug("phase1_missing_coverage_failed", exc_info=True)
        return None


def classify_suppression_reason_code(
    *,
    prediction: Any,
    live_qualifies: bool,
    route_suppressed: bool,
    route_reason: str,
    reactivation_allowed: bool,
    min_confidence_threshold: float,
    terrain_suppressed: bool = False,
) -> tuple[str, str]:
    """Map a non-qualifying evaluation to a deterministic `(final_decision, stable_reason_code)`."""
    if bool(getattr(prediction, "stale", False)):
        return ("unknown_coverage", "STALE_ADSB_OBSERVATION")
    if live_qualifies and route_suppressed:
        if "lookup pending" in str(route_reason or "").lower():
            return ("hold", "SUPPRESSED_ROUTE_LOOKUP_PENDING_HOLD")
        return ("suppress", "SUPPRESSED_ROUTE_DESTINATION_GATE")
    if live_qualifies and terrain_suppressed:
        return ("suppress", "SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED")
    if live_qualifies and not reactivation_allowed:
        return ("suppress", "SUPPRESSED_CANCELLED_LATCH")
    if "single cold-start observation" in str(getattr(prediction, "reason", "") or ""):
        return ("suppress", "SUPPRESSED_SINGLE_SAMPLE_RECEDING_IN_RADIUS")
    enters = bool(getattr(prediction, "enters_alert_radius", False))
    score = _finite(getattr(prediction, "confidence_score", None)) or 0.0
    if enters and score < float(min_confidence_threshold):
        return ("suppress", "SUPPRESSED_LOW_CONFIDENCE")
    if bool(getattr(prediction, "altitude_relevance_applied", False)):
        return ("suppress", "SUPPRESSED_ALTITUDE_3D_RELEVANCE")
    return ("suppress", "SUPPRESSED_OUTSIDE_ALERT_RADIUS")


def enqueue_feedback_diagnostic_v6(
    *,
    user_id: int,
    notification_id: str,
    feedback_reason: str,
    icao24: str = "",
    user_note: str = "",
    alert_snapshot: dict | None = None,
    collector: DiagnosticCollectorV6 | None = None,
) -> DecisionDiagnosticRecord | None:
    """Attach 5-way user feedback (+ optional free-text note & alert snapshot) to Prediction Lab."""
    normalized = normalize_v6_feedback_reason(feedback_reason)
    target_collector = collector or DEFAULT_DIAGNOSTIC_COLLECTOR_V6
    updated = target_collector.record_feedback_by_notification(
        str(notification_id),
        normalized,
    )
    if collector is None and is_diagnostics_v6_enabled():
        try:
            obs_ref = updated.observer_ref if updated is not None else spool_observer_ref(int(user_id))
            icao_clean = (updated.icao if updated is not None else str(icao24 or "unknown")).lower().strip() or "unknown"
            now_dt = datetime.now(timezone.utc)
            case_seed = f"{obs_ref}|{icao_clean}|{now_dt.date().isoformat()}"
            case_id = "case-" + hashlib.sha256(case_seed.encode("utf-8")).hexdigest()[:24]
            payload = {
                "kind": "diagnostic_feedback_v6",
                "case_id": case_id,
                "release_version": VERSION,
                "prediction_version": PREDICTION_VERSION,
                "captured_at": now_dt,
                "expires_at": now_dt + timedelta(days=14),
                "observer_ref": obs_ref,
                "aircraft_icao24": icao_clean,
                "notification_id": str(notification_id),
                "feedback_v6": normalized,
                "user_note": str(user_note or "").strip()[:500] or None,
                "alert_snapshot": dict(alert_snapshot) if isinstance(alert_snapshot, dict) else None,
                "priority_hint": "high" if normalized == "unsure" else "normal",
                "linked_record_id": updated.record_id if updated is not None else None,
                "coverage_missing": (updated.coverage_status == "unknown") if updated is not None else False,
                "shadow_only": False,
            }
            recorder.put(lambda: [payload])
        except Exception:
            logger.debug("phase1_feedback_spool_failed", exc_info=True)
    return updated
