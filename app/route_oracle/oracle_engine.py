"""Complex Route History Matching, Branch Clustering, Go-Around Isolation & T_last Decision Engine.

Solves the real-world flight trajectory prediction mystery by combining:
1. Timezone-aware active-flight exclusion (excludes the plane's active trip including
   UTC-midnight straddles without blindly discarding completed prior flights on the same date).
2. 7d -> 30d -> exact rolling 365d waterfall (e.g. 2025-12-11 -> 2026-12-11 across year repos),
   callsign-first (never aircraft/ICAO24-based) with O->D corridor secondary fallback.
3. Multi-feature prefix alignment (cross-track distance, heading delta, phase-aware altitude,
   vertical phase, exponential recency decay, IATA season, wind/runway regime, local diurnal hour).
4. Future-continuation simulation against user's alert radius with segment-accurate CPA and
   curved-path ETA scaling.
5. Go-around & holding-pattern branch isolation (rare historical go-arounds NEVER trigger
   early false alerts unless live telemetry confirms an active go-around).
6. Spatial future-branch clustering & physics-grounded Last Turn Point (`T_last`) computation
   with turn-radius + latency commitment margin.
7. Batched `/next60` curved-path projection & 365d corridor cadence discovery (zero cold-start).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import math
from statistics import median
import time
from typing import Any, Iterable, Sequence

from .anomaly_detector import AirportLookupFn, detect_live_go_around
from .geo_math import (
    KNOTS_TO_KM_S,
    abs_angle_diff_deg,
    bbox_for_radius,
    bearing_deg,
    circular_hour_diff,
    destination_point,
    haversine_km,
    iata_season_for_ts,
    local_operational_hour,
    point_to_segment_distance_km,
    turn_commitment_buffer_km,
    wind_regime_bucket,
)
from .index_store import RouteIndexStore
from .landing import landing_place
from .leg_segmenter import normalize_callsign
from .models import (
    BranchClusterSummary,
    EarlierPass,
    FlightLeg,
    LastTurnPoint,
    LiveSampleInput,
    MatchedLegEvaluation,
    Next60AircraftInput,
    Next60CorridorCadence,
    Next60ProjectionResult,
    RouteOracleDecision,
    RouteOracleQuery,
    TracePoint,
)

# Active-flight exclusion guard windows (seconds)
_ACTIVE_SAME_CALLSIGN_WINDOW_S = 12.0 * 3600.0
_ACTIVE_SAME_AIRFRAME_WINDOW_S = 15.0 * 3600.0

# Prefix matching tolerances
_MAX_ANCHOR_DIST_KM = 12.0
_MAX_PREFIX_MEDIAN_ERR_KM = 7.5
_MAX_HEADING_DELTA_DEG = 40.0
_MAX_FUTURE_HORIZON_S = 3600.0

# Decision thresholds
_CONFIDENT_HIT_PROB = 0.90
_CONFIDENT_MISS_PROB = 0.90
_MIN_CREDIBLE_BRANCH_SHARE = 0.08
_BRANCH_CLUSTER_DIST_KM = 6.5
_MIN_FLIGHTS_TO_HOLD_BACK = 3  # fewer than this are an anecdote, and an alert is not held back for one
_TIERS = (("7d", 7), ("30d", 30), ("365d", 365))
_SOON_S, _LATE_S = 360.0, 3780.0  # the stretch of the clock that /next60 asks about
_READ_AHEAD_S = 900.0
_USUAL_DAYS = 14  # on recorded days this names five times as many of the real flights as 30 days, and more of them come
_PLACES_IN_MEMORY = 300

CADENCE_MIN_DAY_SHARE = 0.5  # a flight seen on fewer than half of the recorded days is not a schedule


def is_active_current_flight_leg(
    leg: FlightLeg,
    *,
    now_utc: float,
    live_icao24: str = "",
    live_callsign: str = "",
) -> bool:
    """Return True if `leg` belongs to the aircraft's CURRENT active trip and MUST be excluded.

    Timezone-aware by design: operates strictly on UTC epoch separation rather than
    naive calendar-date string exclusion, so:
    - A live flight straddling UTC midnight (partly in yesterday's UTC file) IS excluded.
    - A completed flight of the same route ~20-24h earlier IS INCLUDED even when timezone
      offsets (e.g. UTC+3 or UTC-8) place it on the same UTC or local calendar date!
    """
    # Exclude any leg whose timestamp is in the future or within +/-12h of the active flight
    if leg.end_ts >= (now_utc - _ACTIVE_SAME_CALLSIGN_WINDOW_S) and leg.start_ts <= (now_utc + 3600.0):
        return True
    # Extra guard for ultra-long-haul flights (>12h) flown by the same airframe across UTC midnight
    if live_icao24 and leg.icao24_hint and leg.icao24_hint.lower() == live_icao24.lower():
        if live_callsign and leg.callsign == live_callsign:
            if leg.end_ts >= (now_utc - _ACTIVE_SAME_AIRFRAME_WINDOW_S) and leg.start_ts <= (now_utc + 3600.0):
                return True
    return False


def _segment_heading(points: Sequence[TracePoint], idx: int) -> float | None:
    p = points[idx]
    if p.track_deg is not None:
        return p.track_deg
    if idx + 1 < len(points):
        return bearing_deg(p.latitude, p.longitude, points[idx + 1].latitude, points[idx + 1].longitude)
    if idx > 0:
        return bearing_deg(points[idx - 1].latitude, points[idx - 1].longitude, p.latitude, p.longitude)
    return None


def _outcome_unknown(points: Sequence[TracePoint], closest_km: float, query: RouteOracleQuery) -> bool:
    """The flight was lost in the air while it was still coming closer, so nobody knows whether it came over."""
    last = points[-1]
    if haversine_km(query.user_lat, query.user_lon, last.latitude, last.longitude) >= closest_km + 0.5:
        return False
    before = next((p for p in reversed(points[:-1]) if haversine_km(p.latitude, p.longitude, last.latitude, last.longitude) >= 0.5), None)
    climb_fpm = last.vertical_rate_fpm
    landed = landing_place(
        last.latitude, last.longitude, None if last.altitude_ft is None else last.altitude_ft * 0.3048,
        bearing_deg(before.latitude, before.longitude, last.latitude, last.longitude) if before is not None else last.track_deg,
        None if climb_fpm is None else climb_fpm * 0.00508, on_ground=last.on_ground,
    )
    if landed is None:
        return True
    # The last bit from there to the runway was not recorded. It may have led past the user.
    km, _ = point_to_segment_distance_km(query.user_lat, query.user_lon, last.latitude, last.longitude, *landed)
    return km <= query.alert_radius_km


def _recency_weight(age_days: float) -> float:
    """Two-regime exponential decay: crisp 7d half-life within 30d, gentler tail across 365d."""
    age = max(0.0, float(age_days))
    if age <= 30.0:
        return 0.5 ** (age / 7.0)
    # Continuous transition at day 30 so 31-365d seasonal evidence stays meaningful without overpowering 7d
    base_30 = 0.5 ** (30.0 / 7.0)
    return base_30 * (0.5 ** ((age - 30.0) / 120.0))


def _altitude_compatibility(live_alt_ft: float | None, hist_alt_ft: float | None) -> tuple[bool, float, float | None]:
    """Return (compatible, weight_multiplier, abs_diff_ft)."""
    if live_alt_ft is None or hist_alt_ft is None:
        return (True, 0.92, None)
    diff = abs(float(live_alt_ft) - float(hist_alt_ft))
    # Tighter altitude discrimination in terminal airspace (<15,000 ft) than high cruise
    terminal = min(live_alt_ft, hist_alt_ft) < 15000.0
    max_diff = 6500.0 if terminal else 12500.0
    if diff > max_diff:
        return (False, 0.0, diff)
    scale = 2500.0 if terminal else 5500.0
    mult = math.exp(-0.5 * (diff / scale) ** 2)
    return (True, max(0.25, mult), diff)


def _align_prefix_to_leg(
    leg: FlightLeg,
    query: RouteOracleQuery,
    *,
    tier: str,
    source_mode: str,
    active_season: str,
    active_wind: str,
    live_local_hour: float,
) -> MatchedLegEvaluation | None:
    """Align live aircraft + recent prefix samples onto `leg` and simulate its future continuation."""
    pts = leg.points
    n = len(pts)
    if n < 3:
        return None

    # 1. Find best matching anchor point k_now along historical leg
    best_idx = -1
    best_score = math.inf
    best_dist_km = math.inf
    best_hdg_err = 0.0

    far_lat = _MAX_ANCHOR_DIST_KM / 110.0
    for i, pt in enumerate(pts):
        if abs(pt.latitude - query.latitude) > far_lat:
            continue
        if pt.on_ground and (query.altitude_ft is not None and query.altitude_ft > 1500.0):
            continue
        d_km = haversine_km(query.latitude, query.longitude, pt.latitude, pt.longitude)
        if d_km > _MAX_ANCHOR_DIST_KM:
            continue
        hist_hdg = _segment_heading(pts, i)
        hdg_err = 0.0
        if query.track_deg is not None and hist_hdg is not None:
            hdg_err = abs_angle_diff_deg(query.track_deg, hist_hdg)
            if hdg_err > _MAX_HEADING_DELTA_DEG:
                continue
        score = d_km + (hdg_err / 18.0)
        if score < best_score:
            best_score = score
            best_idx = i
            best_dist_km = d_km
            best_hdg_err = hdg_err

    if best_idx < 0:
        return None

    anchor = pts[best_idx]
    alt_ok, alt_mult, alt_diff_ft = _altitude_compatibility(query.altitude_ft, anchor.altitude_ft)
    if not alt_ok:
        return None

    # 2. Evaluate recent live prefix samples against historical track segment leading into best_idx
    prefix_errors: list[float] = [best_dist_km]
    if query.recent_samples:
        lo_hist = max(0, best_idx - 28)
        hist_window = pts[lo_hist : best_idx + 1]
        if len(hist_window) >= 2:
            for sample in query.recent_samples[-10:]:
                s_min = math.inf
                for j in range(len(hist_window) - 1):
                    d_seg, _ = point_to_segment_distance_km(
                        sample.latitude,
                        sample.longitude,
                        hist_window[j].latitude,
                        hist_window[j].longitude,
                        hist_window[j + 1].latitude,
                        hist_window[j + 1].longitude,
                    )
                    if d_seg < s_min:
                        s_min = d_seg
                if math.isfinite(s_min):
                    prefix_errors.append(s_min)

    prefix_med_km = float(median(prefix_errors))
    prefix_max_km = float(max(prefix_errors))
    if prefix_med_km > _MAX_PREFIX_MEDIAN_ERR_KM:
        return None

    # 3. Extract future continuation from best_idx forward and evaluate against user's radius
    future_pts = list(pts[best_idx:])
    if len(future_pts) < 2:
        # Leg already ended right at aircraft's current position — no future continuation info
        return None

    t0 = future_pts[0].timestamp
    live_gs_kms = (
        max(0.06, float(query.ground_speed_kt) * KNOTS_TO_KM_S)
        if query.ground_speed_kt is not None and query.ground_speed_kt > 40.0
        else None
    )

    best_cpa_km = haversine_km(query.user_lat, query.user_lon, future_pts[0].latitude, future_pts[0].longitude)
    best_cpa_along_km = 0.0
    best_cpa_idx = 0
    best_cpa_hist_dt_s = 0.0

    first_entry_along_km: float | None = None
    first_entry_idx: int | None = None
    first_entry_hist_dt_s: float | None = None
    if best_cpa_km <= query.alert_radius_km:
        first_entry_along_km = 0.0
        first_entry_idx = 0
        first_entry_hist_dt_s = 0.0

    cum_dist_km = 0.0
    trimmed_future: list[TracePoint] = [future_pts[0]]

    for k in range(len(future_pts) - 1):
        pa = future_pts[k]
        pb = future_pts[k + 1]
        if pb.timestamp - t0 > _MAX_FUTURE_HORIZON_S:
            break
        trimmed_future.append(pb)
        seg_len = haversine_km(pa.latitude, pa.longitude, pb.latitude, pb.longitude)
        d_seg_km, frac = point_to_segment_distance_km(
            query.user_lat,
            query.user_lon,
            pa.latitude,
            pa.longitude,
            pb.latitude,
            pb.longitude,
        )
        along_at_cpa = cum_dist_km + frac * seg_len
        hist_dt_at_cpa = (pa.timestamp - t0) + frac * max(0.0, pb.timestamp - pa.timestamp)

        if d_seg_km < best_cpa_km:
            best_cpa_km = d_seg_km
            best_cpa_along_km = along_at_cpa
            best_cpa_idx = k + 1
            best_cpa_hist_dt_s = hist_dt_at_cpa

        if first_entry_along_km is None and d_seg_km <= query.alert_radius_km:
            # Estimate entry point slightly upstream of segment closest point using chord geometry
            chord_half = math.sqrt(max(0.0, query.alert_radius_km**2 - d_seg_km**2))
            entry_along = max(0.0, along_at_cpa - chord_half)
            first_entry_along_km = entry_along
            first_entry_idx = k + 1
            if along_at_cpa > 1e-4:
                first_entry_hist_dt_s = hist_dt_at_cpa * (entry_along / along_at_cpa)
            else:
                first_entry_hist_dt_s = hist_dt_at_cpa

        cum_dist_km += seg_len

    hits_radius = best_cpa_km <= query.alert_radius_km
    if not hits_radius and len(trimmed_future) == len(future_pts) and _outcome_unknown(future_pts, best_cpa_km, query):
        return None

    # Curved-path ETA scaled by live groundspeed (blending historical elapsed time when speeds match)
    curved_eta_cpa_s: float | None = None
    curved_eta_entry_s: float | None = None
    if live_gs_kms is not None:
        kin_cpa_s = best_cpa_along_km / live_gs_kms
        if best_cpa_hist_dt_s > 5.0 and abs(kin_cpa_s - best_cpa_hist_dt_s) <= max(90.0, 0.45 * kin_cpa_s):
            curved_eta_cpa_s = 0.65 * kin_cpa_s + 0.35 * best_cpa_hist_dt_s
        else:
            curved_eta_cpa_s = kin_cpa_s
        if first_entry_along_km is not None:
            kin_entry_s = first_entry_along_km / live_gs_kms
            if first_entry_hist_dt_s is not None and first_entry_hist_dt_s > 5.0:
                curved_eta_entry_s = 0.65 * kin_entry_s + 0.35 * first_entry_hist_dt_s
            else:
                curved_eta_entry_s = kin_entry_s
    else:
        curved_eta_cpa_s = best_cpa_hist_dt_s
        curved_eta_entry_s = first_entry_hist_dt_s

    # 4. Go-around isolation check:
    # If this historical leg executed a go-around AFTER k_now AND it only entered the user's
    # radius AFTER the go-around point, isolate it so normal approaches don't falsely alert!
    is_go_around_hit = False
    if hits_radius and leg.has_go_around and leg.go_around_idx is not None:
        rel_ga_idx = leg.go_around_idx - best_idx
        hit_rel_idx = first_entry_idx if first_entry_idx is not None else best_cpa_idx
        if rel_ga_idx >= 0 and hit_rel_idx >= rel_ga_idx:
            is_go_around_hit = True

    # 5. Compute divergence / turn-away point for MISS legs relative to live straight-line course
    div_dist_km: float | None = None
    div_lat: float | None = None
    div_lon: float | None = None
    div_eta_s: float | None = None
    if not hits_radius and query.track_deg is not None and len(trimmed_future) >= 2:
        ref_brg = float(query.track_deg)
        ref_end_lat, ref_end_lon = destination_point(query.latitude, query.longitude, ref_brg, 180.0)
        along_acc = 0.0
        sustained = 0
        cand_idx: int | None = None
        cand_along = 0.0
        for k in range(1, len(trimmed_future)):
            prev_p = trimmed_future[k - 1]
            cur_p = trimmed_future[k]
            seg_d = haversine_km(prev_p.latitude, prev_p.longitude, cur_p.latitude, cur_p.longitude)
            along_acc += seg_d
            # Cross-track offset from live straight-line projection
            off_km, _ = point_to_segment_distance_km(
                cur_p.latitude,
                cur_p.longitude,
                query.latitude,
                query.longitude,
                ref_end_lat,
                ref_end_lon,
            )
            seg_brg = bearing_deg(prev_p.latitude, prev_p.longitude, cur_p.latitude, cur_p.longitude)
            hdg_div = abs_angle_diff_deg(seg_brg, ref_brg)
            if off_km >= 1.25 or hdg_div >= 14.0:
                sustained += 1
                if cand_idx is None:
                    cand_idx = k - 1
                    cand_along = max(0.0, along_acc - seg_d)
                if sustained >= 2 or off_km >= 2.5 or hdg_div >= 22.0:
                    div_pt = trimmed_future[cand_idx]
                    div_dist_km = cand_along
                    div_lat = div_pt.latitude
                    div_lon = div_pt.longitude
                    if live_gs_kms is not None:
                        div_eta_s = div_dist_km / live_gs_kms
                    else:
                        div_eta_s = max(0.0, div_pt.timestamp - t0)
                    break
            else:
                sustained = 0
                cand_idx = None

    # 6. Composite weighting: recency x prefix fit x heading x altitude x season x wind x diurnal x source
    age_days = max(0.0, (query.now_utc - anchor.timestamp) / 86400.0)
    w_recency = _recency_weight(age_days)
    w_prefix = math.exp(-0.5 * (prefix_med_km / 2.6) ** 2)
    w_hdg = math.exp(-0.5 * (best_hdg_err / 18.0) ** 2)
    w_season = 1.15 if (leg.iata_season and leg.iata_season == active_season) else 0.85
    if active_wind != "CALM" and leg.wind_regime not in {"", "UNK"}:
        w_wind = 1.20 if leg.wind_regime == active_wind else 0.80
    else:
        w_wind = 1.0
    hist_local_hr = local_operational_hour(anchor.timestamp, query.longitude)
    hr_diff = circular_hour_diff(live_local_hour, hist_local_hr)
    w_diurnal = 0.75 + 0.35 * math.exp(-0.5 * (hr_diff / 3.0) ** 2)
    w_source = 1.0 if source_mode == "callsign" else 0.65

    composite_weight = max(
        1e-5,
        w_recency * w_prefix * w_hdg * alt_mult * w_season * w_wind * w_diurnal * w_source,
    )

    return MatchedLegEvaluation(
        leg_id=leg.leg_id,
        utc_date=leg.utc_date,
        age_days=round(age_days, 2),
        source_mode=source_mode,
        tier=tier,
        matched_index=best_idx,
        prefix_median_error_km=round(prefix_med_km, 3),
        prefix_max_error_km=round(prefix_max_km, 3),
        heading_error_deg=round(best_hdg_err, 2),
        altitude_error_ft=round(alt_diff_ft, 1) if alt_diff_ft is not None else None,
        composite_weight=composite_weight,
        hits_radius=hits_radius,
        historical_cpa_km=round(best_cpa_km, 3),
        curved_distance_to_entry_km=round(first_entry_along_km, 3) if first_entry_along_km is not None else None,
        curved_distance_to_cpa_km=round(best_cpa_along_km, 3),
        curved_eta_to_entry_s=round(curved_eta_entry_s, 1) if curved_eta_entry_s is not None else None,
        curved_eta_to_cpa_s=round(curved_eta_cpa_s, 1) if curved_eta_cpa_s is not None else None,
        is_go_around_hit=is_go_around_hit,
        is_holding_leg=leg.has_holding_pattern,
        future_points=trimmed_future,
        divergence_distance_km=round(div_dist_km, 3) if div_dist_km is not None else None,
        divergence_lat=div_lat,
        divergence_lon=div_lon,
        divergence_eta_s=round(div_eta_s, 1) if div_eta_s is not None else None,
        dest_icao=leg.dest_icao,
    )


def _sample_future_signature(points: Sequence[TracePoint], count: int = 8) -> list[tuple[float, float]]:
    """Sample evenly-spaced (lat, lon) points along a future continuation for corridor clustering."""
    if not points:
        return []
    if len(points) <= count:
        return [(p.latitude, p.longitude) for p in points]
    out: list[tuple[float, float]] = []
    step = (len(points) - 1) / float(count - 1)
    for i in range(count):
        p = points[min(len(points) - 1, int(round(i * step)))]
        out.append((p.latitude, p.longitude))
    return out


def _future_corridor_distance_km(sig_a: list[tuple[float, float]], sig_b: list[tuple[float, float]]) -> float:
    if not sig_a or not sig_b:
        return 999.0
    n = min(len(sig_a), len(sig_b))
    dists = [haversine_km(sig_a[i][0], sig_a[i][1], sig_b[i][0], sig_b[i][1]) for i in range(n)]
    return float(median(dists))


def _cluster_future_branches(
    matches: Sequence[MatchedLegEvaluation],
    *,
    include_go_arounds_in_prob: bool,
) -> list[BranchClusterSummary]:
    """Cluster matched future continuations into distinct spatial corridor branches."""
    if not matches:
        return []

    # Separate normal legs from isolated go-around hits
    buckets: dict[str, list[MatchedLegEvaluation]] = {
        "HIT": [],
        "MISS": [],
        "GO_AROUND_HIT": [],
    }
    for m in matches:
        if m.is_go_around_hit:
            buckets["GO_AROUND_HIT"].append(m)
        elif m.hits_radius:
            buckets["HIT"].append(m)
        else:
            buckets["MISS"].append(m)

    prob_denom = sum(m.composite_weight for m in buckets["HIT"]) + sum(m.composite_weight for m in buckets["MISS"])
    if include_go_arounds_in_prob:
        prob_denom += sum(m.composite_weight for m in buckets["GO_AROUND_HIT"])
    prob_denom = max(prob_denom, 1e-9)

    summaries: list[BranchClusterSummary] = []
    next_branch_id = 1

    for outcome_label in ("HIT", "MISS", "GO_AROUND_HIT"):
        group = sorted(buckets[outcome_label], key=lambda x: x.composite_weight, reverse=True)
        if not group:
            continue
        clusters: list[tuple[list[tuple[float, float]], list[MatchedLegEvaluation]]] = []
        for item in group:
            sig = _sample_future_signature(item.future_points, count=8)
            placed = False
            for rep_sig, members in clusters:
                if _future_corridor_distance_km(sig, rep_sig) <= _BRANCH_CLUSTER_DIST_KM:
                    members.append(item)
                    placed = True
                    break
            if not placed:
                clusters.append((sig, [item]))

        for _rep_sig, members in clusters:
            total_w = sum(m.composite_weight for m in members)
            rep = max(members, key=lambda m: m.composite_weight)
            prob = (
                (total_w / prob_denom)
                if (outcome_label != "GO_AROUND_HIT" or include_go_arounds_in_prob)
                else 0.0
            )
            etas = [m.curved_eta_to_cpa_s for m in members if m.curved_eta_to_cpa_s is not None]
            divs = [m for m in members if m.divergence_distance_km is not None and m.divergence_lat is not None]
            div_rep = max(divs, key=lambda m: m.divergence_distance_km or 0.0) if divs else None
            dest_votes = Counter(m.dest_icao for m in members if m.dest_icao)
            dom_dest = dest_votes.most_common(1)[0][0] if dest_votes else ""
            dates = sorted({m.utc_date for m in members}, reverse=True)[:8]

            summaries.append(
                BranchClusterSummary(
                    branch_id=next_branch_id,
                    outcome=outcome_label,
                    leg_count=len(members),
                    total_weight=round(total_w, 5),
                    probability=round(prob, 4),
                    representative_leg_id=rep.leg_id,
                    representative_date=rep.utc_date,
                    median_cpa_km=round(float(median(m.historical_cpa_km for m in members)), 2),
                    median_curved_eta_s=round(float(median(etas)), 1) if etas else None,
                    divergence_distance_km=div_rep.divergence_distance_km if div_rep else None,
                    divergence_lat=div_rep.divergence_lat if div_rep else None,
                    divergence_lon=div_rep.divergence_lon if div_rep else None,
                    divergence_eta_s=div_rep.divergence_eta_s if div_rep else None,
                    dominant_dest_icao=dom_dest,
                    sample_dates=dates,
                )
            )
            next_branch_id += 1

    summaries.sort(key=lambda b: (b.outcome == "GO_AROUND_HIT", -b.total_weight))
    return summaries


class RouteOracleEngine:
    """Full mystery-solving Route History & Trajectory Branching Oracle."""

    def __init__(
        self,
        store: RouteIndexStore,
        *,
        airport_lookup: AirportLookupFn | None = None,
        oracle_source: str = "homelab",
    ) -> None:
        self.store = store
        self._airport_lookup = airport_lookup
        self.oracle_source = oracle_source
        self._passes: dict[tuple[float, float, float], tuple[float, float, list[EarlierPass], int]] = {}

    def _tiers(
        self, query: RouteOracleQuery, *, callsign: str, mode: str, active_season: str, active_wind: str, live_local_hour: float
    ) -> Iterable[tuple[str, list[MatchedLegEvaluation], int]]:
        """Comparable flights of the last 7, 30 and 365 days, each step with everything found so far. No day is read twice."""
        near_bbox = bbox_for_radius(query.latitude, query.longitude, 28.0)
        # Today is included: a completed earlier flight may lie on today's UTC date. The trip under way is left out below.
        today = datetime.fromtimestamp(float(query.now_utc), tz=timezone.utc).date()
        limit = 90 if mode == "callsign" else 70
        legs: list[FlightLeg] = []
        judged: dict[str, MatchedLegEvaluation | None] = {}
        active: set[str] = set()
        newest = 0
        for tier, days in _TIERS:
            span = {
                "start_date_iso": (today - timedelta(days=days)).isoformat(),
                "end_date_iso": (today - timedelta(days=newest)).isoformat(),
                "near_bbox": near_bbox,
                "limit": limit - len(legs),
            }
            if len(legs) >= limit:
                more = []
            elif mode == "callsign":
                more = self.store.query_callsign_legs(callsign, **span)
            else:
                more = self.store.query_od_corridor_legs(query.origin_icao, query.dest_icao, exclude_callsign=callsign, **span)
            newest = days + 1
            if more:
                legs = self.store.whole_flights([*legs, *more])
            for leg in legs:
                if leg.leg_id in judged or leg.leg_id in active:
                    continue
                if is_active_current_flight_leg(leg, now_utc=query.now_utc, live_icao24=query.icao24, live_callsign=normalize_callsign(query.callsign)):
                    active.add(leg.leg_id)
                    continue
                judged[leg.leg_id] = _align_prefix_to_leg(
                    leg, query, tier=tier, source_mode=mode, active_season=active_season, active_wind=active_wind,
                    live_local_hour=live_local_hour,
                )
            yield tier, [ev for leg in legs if (ev := judged.get(leg.leg_id)) is not None], len(active)

    @staticmethod
    def _tier_is_sufficient(matches: Sequence[MatchedLegEvaluation], *, tier: str) -> bool:
        normal = [m for m in matches if not m.is_go_around_hit]
        if len(normal) < 3:
            return False
        best_err = min(m.prefix_median_error_km for m in normal)
        if best_err > 4.5:
            return False
        hit_w = sum(m.composite_weight for m in normal if m.hits_radius)
        tot_w = sum(m.composite_weight for m in normal)
        if tot_w <= 0.0:
            return False
        p_hit = hit_w / tot_w
        # Stop at 7d only if clearly decisive OR we already have rich 7d sample coverage (>=5 matches)
        if p_hit >= 0.88 or p_hit <= 0.12:
            return True
        if tier == "7d" and len(normal) >= 6:
            return True
        if tier == "30d" and len(normal) >= 5:
            return True
        return False

    def evaluate_route(self, query: RouteOracleQuery) -> RouteOracleDecision:
        """Run the full 7d -> 30d -> rolling 365d waterfall & branching decision state machine."""
        started = time.perf_counter()
        cs = normalize_callsign(query.callsign)
        active_season = iata_season_for_ts(query.now_utc)
        active_wind = wind_regime_bucket(query.wind_dir_deg, query.wind_speed_kmh)
        live_local_hr = local_operational_hour(query.now_utc, query.longitude)
        live_go_around = detect_live_go_around(
            query.recent_samples,
            query.latitude,
            query.longitude,
            query.altitude_ft,
            query.vertical_rate_fpm,
            airport_lookup=self._airport_lookup,
        )

        if not cs and not (query.origin_icao and query.dest_icao):
            return self._fallback_decision(
                query,
                callsign=cs,
                reason_code="ORACLE_NO_ROUTE_KEY",
                explanation="No commercial flight callsign or origin/destination corridor available; relying on live ETA.",
                live_go_around=live_go_around,
                started=started,
            )

        selected_matches: list[MatchedLegEvaluation] = []
        tier_used = "none"
        match_mode = "none"
        excluded_total = 0

        # ------------------------------------------------------------------
        # Stage 1: Exact Callsign Waterfall (7d -> 30d -> rolling 365d)
        # ------------------------------------------------------------------
        conditions = {"active_season": active_season, "active_wind": active_wind, "live_local_hour": live_local_hr}
        if cs:
            for tier_label, matches, excl in self._tiers(query, callsign=cs, mode="callsign", **conditions):
                excluded_total = max(excluded_total, excl)
                if matches:
                    selected_matches = matches
                    tier_used = tier_label
                    match_mode = "callsign"
                if self._tier_is_sufficient(matches, tier=tier_label):
                    break

        # ------------------------------------------------------------------
        # Stage 2: Origin -> Destination Corridor Fallback (only if callsign
        # history across all 365d yielded < 2 normal matched legs)
        # ------------------------------------------------------------------
        normal_cs_count = sum(1 for m in selected_matches if not m.is_go_around_hit)
        if normal_cs_count < 2 and query.origin_icao and query.dest_icao:
            of_this_flight = list(selected_matches)
            for tier_label, od_matches, excl in self._tiers(query, callsign=cs, mode="od_corridor", **conditions):
                excluded_total = max(excluded_total, excl)
                combined = of_this_flight + od_matches
                if od_matches:
                    selected_matches = combined
                    tier_used = tier_label
                    match_mode = "od_corridor" if normal_cs_count == 0 else "callsign"
                if self._tier_is_sufficient(combined, tier=tier_label):
                    break

        if not selected_matches:
            return self._fallback_decision(
                query,
                callsign=cs,
                reason_code="ORACLE_NO_HISTORICAL_MATCH",
                explanation=f"No matching historical prefix found across 7d/30d/365d for {cs or 'route'}; relying on live ETA.",
                live_go_around=live_go_around,
                excluded_active_legs=excluded_total,
                started=started,
            )

        # ------------------------------------------------------------------
        # Stage 3: Branch Clustering & Go-Around Anomaly Isolation
        # ------------------------------------------------------------------
        branches = _cluster_future_branches(
            selected_matches,
            include_go_arounds_in_prob=live_go_around,
        )
        normal_matches = [m for m in selected_matches if not m.is_go_around_hit]
        go_around_matches = [m for m in selected_matches if m.is_go_around_hit]
        isolated_ga_count = len(go_around_matches)

        # Closest single historical prefix match (for diagnostics & explanation)
        closest = min(selected_matches, key=lambda m: m.prefix_median_error_km)

        # Special case: ONLY go-around historical hits exist and live plane is NOT going around
        if not normal_matches and len(go_around_matches) >= _MIN_FLIGHTS_TO_HOLD_BACK and not live_go_around:
            return RouteOracleDecision(
                action="SUPPRESS_TURN_EXPECTED",
                callsign=cs,
                tier_used=tier_used,
                match_mode=match_mode,
                matched_leg_count=len(selected_matches),
                excluded_active_legs=excluded_total,
                weighted_hit_probability=0.0,
                weighted_miss_probability=1.0,
                isolated_go_around_count=isolated_ga_count,
                live_go_around_detected=False,
                closest_match_date=closest.utc_date,
                closest_match_error_km=closest.prefix_median_error_km,
                fused_eta_to_cpa_s=query.live_eta_to_cpa_s,
                fused_cpa_km=query.live_projected_cpa_km,
                confidence_delta=-0.25,
                reason_code="ORACLE_GO_AROUND_ONLY_ISOLATED",
                explanation=(
                    f"Only historical go-around tracks ({isolated_ga_count}) reached your radius; "
                    "holding unless live missed-approach climb is observed."
                ),
                telegram_hint="",
                last_turn_point=None,
                branches=branches,
                oracle_source=self.oracle_source,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )

        # Weighted probabilities over active decision pool
        active_pool = list(normal_matches) + (list(go_around_matches) if live_go_around else [])
        hit_weight = sum(m.composite_weight for m in active_pool if m.hits_radius)
        miss_weight = sum(m.composite_weight for m in active_pool if not m.hits_radius)
        total_weight = max(hit_weight + miss_weight, 1e-9)
        p_hit = hit_weight / total_weight
        p_miss = miss_weight / total_weight

        # Fuse curved-path ETA & CPA with live ETA system (live ETA remains primary backbone!)
        hit_legs = [m for m in active_pool if m.hits_radius]
        fused_eta_s = query.live_eta_to_cpa_s
        fused_cpa_km = query.live_projected_cpa_km
        if hit_legs:
            hist_eta_med = median(m.curved_eta_to_cpa_s for m in hit_legs if m.curved_eta_to_cpa_s is not None) if any(m.curved_eta_to_cpa_s is not None for m in hit_legs) else None
            hist_cpa_med = median(m.historical_cpa_km for m in hit_legs)
            if query.live_eta_to_cpa_s is not None and hist_eta_med is not None:
                # 65% live kinematic ETA + 35% historical curved-path ETA
                fused_eta_s = round(0.65 * float(query.live_eta_to_cpa_s) + 0.35 * float(hist_eta_med), 1)
            elif hist_eta_med is not None:
                fused_eta_s = round(float(hist_eta_med), 1)
            if query.live_projected_cpa_km is not None:
                fused_cpa_km = round(0.60 * float(query.live_projected_cpa_km) + 0.40 * float(hist_cpa_med), 2)
            else:
                fused_cpa_km = round(float(hist_cpa_med), 2)

        # ------------------------------------------------------------------
        # Stage 4: Compute Last Turn Point (T_last) across all credible MISS branches
        # ------------------------------------------------------------------
        credible_miss_branches = [
            b
            for b in branches
            if b.outcome == "MISS" and (b.probability >= _MIN_CREDIBLE_BRANCH_SHARE or len(normal_matches) <= 4)
        ]
        last_turn: LastTurnPoint | None = None
        commit_margin_km = turn_commitment_buffer_km(query.ground_speed_kt)
        dist_to_user_now = (
            float(query.live_current_distance_km)
            if query.live_current_distance_km is not None
            else haversine_km(query.latitude, query.longitude, query.user_lat, query.user_lon)
        )

        miss_with_div = [
            b for b in credible_miss_branches if b.divergence_distance_km is not None and b.divergence_lat is not None
        ]
        if miss_with_div:
            # Furthest downstream turn point before the user's alert radius
            furthest = max(miss_with_div, key=lambda b: float(b.divergence_distance_km or 0.0))
            div_dist = float(furthest.divergence_distance_km or 0.0)
            eff_clear = div_dist + commit_margin_km
            # If the furthest historical turn was supposed to happen right here (<= 0.5 km ahead)
            # AND the live aircraft is still pointing straight at user past the corridor, or already
            # closer to user than the turn margin, treat as passed!
            passed_margin = bool(
                div_dist <= 0.3
                and query.live_projected_cpa_km is not None
                and query.live_projected_cpa_km <= query.alert_radius_km
                and (
                    dist_to_user_now <= query.alert_radius_km + commit_margin_km
                    or (furthest.divergence_eta_s is not None and furthest.divergence_eta_s <= 3.0)
                )
            )
            last_turn = LastTurnPoint(
                latitude=float(furthest.divergence_lat),
                longitude=float(furthest.divergence_lon),
                distance_from_aircraft_km=round(div_dist, 2),
                eta_to_turn_s=furthest.divergence_eta_s,
                commitment_margin_km=round(commit_margin_km, 2),
                effective_clear_distance_km=round(eff_clear, 2),
                passed_commitment_margin=passed_margin,
                miss_branch_count=len(credible_miss_branches),
                miss_branch_probability=round(p_miss, 4),
                dominant_miss_dest_icao=furthest.dominant_dest_icao,
            )

        # ------------------------------------------------------------------
        # Stage 5: Final Decision State Machine
        # ------------------------------------------------------------------
        dest_tag = ""
        if last_turn and last_turn.dominant_miss_dest_icao:
            dest_tag = f" ({last_turn.dominant_miss_dest_icao})"
        elif query.dest_icao:
            dest_tag = f" ({query.dest_icao})"

        # Case A: Live go-around detected! Evaluate specifically against historical go-around
        # branches (do NOT dilute a confirmed live go-around with normal non-GA landings!)
        if live_go_around and go_around_matches:
            ga_hit_w = sum(m.composite_weight for m in go_around_matches if m.hits_radius)
            ga_tot_w = max(1e-9, sum(m.composite_weight for m in go_around_matches))
            ga_p_hit = ga_hit_w / ga_tot_w
            if ga_p_hit >= 0.50:
                return RouteOracleDecision(
                    action="CONFIRM_NOTIFY",
                    callsign=cs,
                    tier_used=tier_used,
                    match_mode=match_mode,
                    matched_leg_count=len(selected_matches),
                    excluded_active_legs=excluded_total,
                    weighted_hit_probability=round(ga_p_hit, 4),
                    weighted_miss_probability=round(1.0 - ga_p_hit, 4),
                    isolated_go_around_count=isolated_ga_count,
                    live_go_around_detected=True,
                    closest_match_date=closest.utc_date,
                    closest_match_error_km=closest.prefix_median_error_km,
                    fused_eta_to_cpa_s=fused_eta_s,
                    fused_cpa_km=fused_cpa_km,
                    confidence_delta=+0.15,
                    reason_code="ORACLE_LIVE_GO_AROUND_CONFIRMED",
                    explanation=f"Live go-around confirmed matching {isolated_ga_count} historical missed-approach path(s).",
                    telegram_hint=f"Route history ({tier_used}): live go-around corridor match",
                    last_turn_point=last_turn,
                    branches=branches,
                    oracle_source=self.oracle_source,
                    latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                )

        # Case B: Unanimous / >=90% weighted normal HIT -> confirm immediately!
        if p_hit >= _CONFIDENT_HIT_PROB:
            hit_cnt = len(hit_legs)
            tot_cnt = len(active_pool)
            mode_note = "O→D corridor" if match_mode == "od_corridor" else "same route"
            return RouteOracleDecision(
                action="CONFIRM_NOTIFY",
                callsign=cs,
                tier_used=tier_used,
                match_mode=match_mode,
                matched_leg_count=len(selected_matches),
                excluded_active_legs=excluded_total,
                weighted_hit_probability=round(p_hit, 4),
                weighted_miss_probability=round(p_miss, 4),
                isolated_go_around_count=isolated_ga_count,
                live_go_around_detected=live_go_around,
                closest_match_date=closest.utc_date,
                closest_match_error_km=closest.prefix_median_error_km,
                fused_eta_to_cpa_s=fused_eta_s,
                fused_cpa_km=fused_cpa_km,
                confidence_delta=+0.12 if match_mode == "callsign" else +0.06,
                reason_code="ORACLE_CONFIRMED_CORRIDOR_HIT",
                explanation=(
                    f"{hit_cnt}/{tot_cnt} matching {mode_note} tracks in {tier_used} history "
                    f"({p_hit * 100:.0f}% weighted) cross alert radius."
                ),
                telegram_hint=f"Route history ({tier_used}, {hit_cnt}/{tot_cnt} {mode_note})",
                last_turn_point=last_turn,
                branches=branches,
                oracle_source=self.oracle_source,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )

        # Case C: Aircraft has ALREADY passed the last credible turn point + commitment margin!
        if last_turn is not None and last_turn.passed_commitment_margin:
            return RouteOracleDecision(
                action="CONFIRM_NOTIFY",
                callsign=cs,
                tier_used=tier_used,
                match_mode=match_mode,
                matched_leg_count=len(selected_matches),
                excluded_active_legs=excluded_total,
                weighted_hit_probability=round(p_hit, 4),
                weighted_miss_probability=round(p_miss, 4),
                isolated_go_around_count=isolated_ga_count,
                live_go_around_detected=live_go_around,
                closest_match_date=closest.utc_date,
                closest_match_error_km=closest.prefix_median_error_km,
                fused_eta_to_cpa_s=fused_eta_s,
                fused_cpa_km=fused_cpa_km,
                confidence_delta=+0.08,
                reason_code="ORACLE_CONFIRMED_PAST_LAST_TURN",
                explanation=(
                    f"Aircraft passed last historical turn point{dest_tag} while still committed "
                    "toward your alert radius."
                ),
                telegram_hint=f"Confirmed past turn point{dest_tag} ({tier_used} history)",
                last_turn_point=last_turn,
                branches=branches,
                oracle_source=self.oracle_source,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )

        if len(normal_matches) < _MIN_FLIGHTS_TO_HOLD_BACK:
            return replace(
                self._fallback_decision(
                    query, callsign=cs, reason_code="ORACLE_TOO_FEW_FLIGHTS",
                    explanation=f"Only {len(normal_matches)} comparable flight(s) recorded, too few to hold back an alert; relying on live ETA.",
                    live_go_around=live_go_around, excluded_active_legs=excluded_total, started=started,
                ),
                tier_used=tier_used, match_mode=match_mode, matched_leg_count=len(selected_matches),
                weighted_hit_probability=round(p_hit, 4), weighted_miss_probability=round(p_miss, 4),
                isolated_go_around_count=isolated_ga_count, closest_match_date=closest.utc_date,
                closest_match_error_km=closest.prefix_median_error_km, branches=branches,
            )

        # Case D: Overwhelming MISS consensus (>=90% normal branches turn away before user)
        if p_miss >= _CONFIDENT_MISS_PROB:
            ga_note = f" ({isolated_ga_count} isolated go-around(s) ignored)" if isolated_ga_count else ""
            turn_note = (
                f" (~{last_turn.distance_from_aircraft_km:.1f} km ahead)"
                if last_turn is not None
                else ""
            )
            return RouteOracleDecision(
                action="SUPPRESS_TURN_EXPECTED",
                callsign=cs,
                tier_used=tier_used,
                match_mode=match_mode,
                matched_leg_count=len(selected_matches),
                excluded_active_legs=excluded_total,
                weighted_hit_probability=round(p_hit, 4),
                weighted_miss_probability=round(p_miss, 4),
                isolated_go_around_count=isolated_ga_count,
                live_go_around_detected=live_go_around,
                closest_match_date=closest.utc_date,
                closest_match_error_km=closest.prefix_median_error_km,
                fused_eta_to_cpa_s=fused_eta_s,
                fused_cpa_km=fused_cpa_km,
                confidence_delta=-0.25,
                reason_code="ORACLE_SUPPRESSED_EXPECTED_TURN",
                explanation=(
                    f"{p_miss * 100:.0f}% weighted {tier_used} tracks turn away{dest_tag}{turn_note} "
                    f"before your radius{ga_note}."
                ),
                telegram_hint="",
                last_turn_point=last_turn,
                branches=branches,
                oracle_source=self.oracle_source,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )

        # Case E: Genuine multi-branch split -> HOLD until aircraft passes T_last!
        turn_desc = (
            f"last turn point {last_turn.distance_from_aircraft_km:.1f} km ahead"
            if last_turn is not None
            else "route divergence resolves"
        )
        return RouteOracleDecision(
            action="HOLD_UNTIL_LAST_TURN",
            callsign=cs,
            tier_used=tier_used,
            match_mode=match_mode,
            matched_leg_count=len(selected_matches),
            excluded_active_legs=excluded_total,
            weighted_hit_probability=round(p_hit, 4),
            weighted_miss_probability=round(p_miss, 4),
            isolated_go_around_count=isolated_ga_count,
            live_go_around_detected=live_go_around,
            closest_match_date=closest.utc_date,
            closest_match_error_km=closest.prefix_median_error_km,
            fused_eta_to_cpa_s=fused_eta_s,
            fused_cpa_km=fused_cpa_km,
            confidence_delta=0.0,
            reason_code="ORACLE_HOLD_BRANCH_DIVERGENCE",
            explanation=(
                f"Historical {tier_used} branches split ({p_hit * 100:.0f}% hit / {p_miss * 100:.0f}% turn away{dest_tag}); "
                f"holding until {turn_desc}."
            ),
            telegram_hint="",
            last_turn_point=last_turn,
            branches=branches,
            oracle_source=self.oracle_source,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )

    def _fallback_decision(
        self,
        query: RouteOracleQuery,
        *,
        callsign: str,
        reason_code: str,
        explanation: str,
        live_go_around: bool,
        started: float,
        excluded_active_legs: int = 0,
    ) -> RouteOracleDecision:
        return RouteOracleDecision(
            action="FALLBACK_LIVE_ETA",
            callsign=callsign,
            tier_used="none",
            match_mode="none",
            matched_leg_count=0,
            excluded_active_legs=excluded_active_legs,
            weighted_hit_probability=None,
            weighted_miss_probability=None,
            isolated_go_around_count=0,
            live_go_around_detected=live_go_around,
            closest_match_date=None,
            closest_match_error_km=None,
            fused_eta_to_cpa_s=query.live_eta_to_cpa_s,
            fused_cpa_km=query.live_projected_cpa_km,
            confidence_delta=0.0,
            reason_code=reason_code,
            explanation=explanation,
            telegram_hint="",
            last_turn_point=None,
            branches=[],
            oracle_source=self.oracle_source,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )

    # ------------------------------------------------------------------
    # Batched /next60 Curved-Path Projection & Zero-Cold-Start Cadence
    # ------------------------------------------------------------------
    def project_next60_batch(
        self,
        *,
        user_lat: float,
        user_lon: float,
        alert_radius_km: float,
        now_utc: float,
        aircraft_list: Sequence[Next60AircraftInput],
        wind_dir_deg: float | None = None,
        wind_speed_kmh: float | None = None,
        include_corridor_cadence: bool = True,
    ) -> tuple[list[Next60ProjectionResult], list[Next60CorridorCadence]]:
        """Project live regional aircraft along historical branches for `/next60` (0-60 min)."""
        projections: list[Next60ProjectionResult] = []
        corridor_radius = float(alert_radius_km) + max(2.0, float(alert_radius_km) * 0.15)

        for ac in aircraft_list[:60]:
            cs = normalize_callsign(ac.callsign)
            if not cs and not (ac.origin_icao and ac.dest_icao):
                continue
            q = RouteOracleQuery(
                callsign=cs,
                icao24=ac.icao24,
                now_utc=now_utc,
                latitude=ac.latitude,
                longitude=ac.longitude,
                altitude_ft=ac.altitude_ft,
                ground_speed_kt=ac.ground_speed_kt,
                track_deg=ac.track_deg,
                vertical_rate_fpm=ac.vertical_rate_fpm,
                user_lat=user_lat,
                user_lon=user_lon,
                alert_radius_km=corridor_radius,
                origin_icao=ac.origin_icao,
                dest_icao=ac.dest_icao,
                wind_dir_deg=wind_dir_deg,
                wind_speed_kmh=wind_speed_kmh,
            )
            dec = self.evaluate_route(q)
            if dec.matched_leg_count == 0 or dec.weighted_hit_probability is None:
                continue

            p_hit = float(dec.weighted_hit_probability)
            eta_s = dec.fused_eta_to_cpa_s
            cpa_km = dec.fused_cpa_km if dec.fused_cpa_km is not None else 999.0
            dom_dest = ""
            if dec.branches:
                dom_dest = dec.branches[0].dominant_dest_icao or ac.dest_icao

            too_few = dec.action == "FALLBACK_LIVE_ETA"
            suppressed_by_turn = bool(dec.action == "SUPPRESS_TURN_EXPECTED" or (p_hit <= 0.15 and not too_few))
            will_cross = bool(
                not suppressed_by_turn
                and p_hit >= 0.45
                and eta_s is not None
                and 120.0 <= eta_s <= 3600.0
                and cpa_km <= corridor_radius
            )
            if will_cross or suppressed_by_turn:
                detail = (
                    f"Route history ({dec.tier_used}, {p_hit * 100:.0f}% corridor hit)"
                    if will_cross
                    else f"Expected turn away ({dec.tier_used}, {dom_dest or 'corridor'})"
                )
                projections.append(
                    Next60ProjectionResult(
                        callsign=cs,
                        icao24=ac.icao24,
                        aircraft_type=ac.aircraft_type,
                        will_cross_radius=will_cross,
                        suppressed_by_turn=suppressed_by_turn,
                        tier_used=dec.tier_used,
                        match_mode=dec.match_mode,
                        matched_leg_count=dec.matched_leg_count,
                        hit_probability=round(p_hit, 3),
                        projected_cpa_km=round(float(cpa_km), 2),
                        projected_eta_s=round(float(eta_s or 0.0), 1),
                        isolated_go_around_count=dec.isolated_go_around_count,
                        dominant_dest_icao=dom_dest,
                        reason_code=dec.reason_code,
                        detail=detail,
                    )
                )

        cadences: list[Next60CorridorCadence] = []
        if include_corridor_cadence:
            cadences = self._discover_next60_cadence(
                user_lat=user_lat,
                user_lon=user_lon,
                alert_radius_km=alert_radius_km,
                now_utc=now_utc,
                active_wind=wind_regime_bucket(wind_dir_deg, wind_speed_kmh),
            )
        return (projections, cadences)

    def passes_near(
        self,
        callsigns: Sequence[str],
        *,
        user_lat: float,
        user_lon: float,
        radius_km: float,
        now_utc: float,
        days: int = 28,
        with_path: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """When, and how close, each flight number passed this place on earlier days, latest first.

        ``with_path`` adds the recorded way as ``[seconds before (-) or after the pass, lat, lon, altitude_ft]``.
        """
        today = datetime.fromtimestamp(float(now_utc), tz=timezone.utc).date()
        out: dict[str, list[dict[str, Any]]] = {}
        for callsign in list(dict.fromkeys(normalize_callsign(c) for c in callsigns))[:60]:
            found: list[dict[str, Any]] = []
            for leg in self.store.query_callsign_legs(
                callsign,
                start_date_iso=(today - timedelta(days=days)).isoformat(),
                end_date_iso=today.isoformat(),
                near_bbox=bbox_for_radius(user_lat, user_lon, radius_km),
                limit=60,
            ):
                best_km, best_ts = math.inf, 0.0
                for a, b in zip(leg.points, leg.points[1:]):
                    if b.timestamp > now_utc:
                        break
                    km, along = point_to_segment_distance_km(
                        user_lat, user_lon, a.latitude, a.longitude, b.latitude, b.longitude
                    )
                    if km < best_km:
                        best_km, best_ts = km, a.timestamp + along * (b.timestamp - a.timestamp)
                if best_km > radius_km:
                    continue
                row: dict[str, Any] = {"at": round(best_ts, 1), "km": round(best_km, 2)}
                if with_path:
                    row["path"] = [
                        [round(p.timestamp - best_ts), round(p.latitude, 5), round(p.longitude, 5), p.altitude_ft]
                        for p in leg.points
                        if -5400.0 <= p.timestamp - best_ts <= 900.0 and not p.on_ground
                    ]
                found.append(row)
            if found:
                out[callsign] = found
        return out

    def _passes_at_this_hour(
        self, lat: float, lon: float, radius_km: float, from_ts: float, to_ts: float
    ) -> tuple[list[EarlierPass], int]:
        """Read a little more than asked for, so that the next minutes of the same place are answered from memory."""
        place = round(lat, 4), round(lon, 4), round(radius_km, 1)
        known = self._passes.get(place)
        if known is None or not known[0] <= from_ts or not to_ts <= known[1]:
            known = (from_ts, to_ts + _READ_AHEAD_S, *self.store.passes_at_this_hour(
                lat, lon, radius_km, from_ts=from_ts, to_ts=to_ts + _READ_AHEAD_S, days=_USUAL_DAYS
            ))
            self._passes.pop(place, None)
            self._passes[place] = known
            while len(self._passes) > _PLACES_IN_MEMORY:
                self._passes.pop(next(iter(self._passes)), None)
        return known[2], known[3]

    def _discover_next60_cadence(
        self,
        *,
        user_lat: float,
        user_lon: float,
        alert_radius_km: float,
        now_utc: float,
        active_wind: str,
    ) -> list[Next60CorridorCadence]:
        """Discover recurring flights historically crossing `(user_lat, user_lon)` within the next 60 min."""
        from_ts, to_ts = now_utc + _SOON_S, now_utc + _LATE_S
        passes, days_recorded = self._passes_at_this_hour(user_lat, user_lon, alert_radius_km, from_ts, to_ts)
        active_season = iata_season_for_ts(now_utc)
        grouped: dict[str, list[tuple[float, float, float, str, str]]] = defaultdict(list)
        for p in passes:
            if not from_ts <= p.at + p.days_ago * 86400.0 <= to_ts:
                continue
            w = _recency_weight(max(0.0, (now_utc - p.at) / 86400.0))
            if p.iata_season == active_season:
                w *= 1.15
            if active_wind != "CALM" and p.wind_regime == active_wind:
                w *= 1.20
            grouped[p.callsign].append((p.at + p.days_ago * 86400.0 - now_utc, p.km, w, p.origin_icao, p.dest_icao))

        out: list[Next60CorridorCadence] = []
        for cs, rows in grouped.items():
            if len(rows) < 2 or len(rows) < CADENCE_MIN_DAY_SHARE * days_recorded:
                continue
            total_w = sum(r[2] for r in rows)
            if total_w < 0.75:
                continue
            exp_eta = float(median(r[0] for r in rows))
            exp_cpa = float(median(r[1] for r in rows))
            orig = Counter(r[3] for r in rows if r[3]).most_common(1)
            dest = Counter(r[4] for r in rows if r[4]).most_common(1)
            orig_code = orig[0][0] if orig else ""
            dest_code = dest[0][0] if dest else ""
            route_str = f" ({orig_code}→{dest_code})" if orig_code and dest_code else (f" (→{dest_code})" if dest_code else "")
            out.append(
                Next60CorridorCadence(
                    callsign=cs,
                    origin_icao=orig_code,
                    dest_icao=dest_code,
                    expected_cpa_km=round(exp_cpa, 2),
                    expected_eta_s=round(exp_eta, 1),
                    weighted_support=round(total_w, 3),
                    sample_count=len(rows),
                    tier_used="30d",
                    detail=f"Historical corridor cadence{route_str} ({len(rows)} passes)",
                )
            )
        out.sort(key=lambda c: c.expected_eta_s)
        return out[:60]
