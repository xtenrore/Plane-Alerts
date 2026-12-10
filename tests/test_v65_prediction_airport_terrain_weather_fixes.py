"""Regression and randomized geographic replay tests for v6.5.0 prediction,
airport, terrain, and weather fixes.
"""
from __future__ import annotations

import io
import math
import random
from types import SimpleNamespace

import pytest
from PIL import Image

from app.aircraft.models import NormalizedAircraft
from app.intelligence import (
    airport_arrival_v6,
    airport_repository as ar,
    airport_terminal_v47 as terminal_v47,
    direct_presence_guard_v44 as v44,
    prediction_v46 as v46,
    terrain_horizon_v61 as th61,
    terrain_visibility_v6 as tv6,
    trajectory as traj,
    trajectory_hotfix_v43 as v43,
    trajectory_scale_v53 as scale_v53,
    weather_visibility_v61 as wv61,
)
from app.worker import critical_timing
from app.worker.optional_work import OptionalCache


NOW = 1_796_751_000.0


def _prod_chain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(v43, "_ORIGINAL_PREDICT", scale_v53.predict_trajectory)
    monkeypatch.setattr(v44, "_BASE_PREDICT", v43.predict_trajectory_v43)
    monkeypatch.setattr(v46, "_BASE_PREDICT", v44.predict_trajectory_v44)
    monkeypatch.setattr(critical_timing, "_ORIGINAL_PREDICT_TRAJECTORY", v46.predict_trajectory_v46)
    return critical_timing._critical_predict_trajectory


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return traj.bearing_deg(lat1, lon1, lat2, lon2)


def _offset_heading(
    origin_lat: float,
    origin_lon: float,
    axis_heading_deg: float,
    along_km: float,
    cross_right_km: float,
) -> tuple[float, float]:
    dist_km = math.hypot(along_km, cross_right_km)
    if dist_km < 1e-6:
        return origin_lat, origin_lon
    rel_deg = math.degrees(math.atan2(cross_right_km, along_km))
    return traj.project_point(origin_lat, origin_lon, dist_km, (axis_heading_deg + rel_deg) % 360.0)


def _sample_commercial_airports(
    *,
    count: int = 24,
    seed: int = 42,
    min_elev_m: float = -100.0,
    max_elev_m: float = 3500.0,
):
    repo = ar.airport_repository
    conn = repo._connection()
    assert conn is not None
    rows = conn.execute(
        """
        SELECT DISTINCT a.ident
        FROM airports a
        JOIN runways r ON r.airport_ident = a.ident
        WHERE a.closed = 0
          AND a.scheduled_service = 1
          AND a.airport_type IN ('large_airport', 'medium_airport')
          AND r.closed = 0
          AND r.length_m >= 1800
          AND r.le_latitude_deg IS NOT NULL AND r.le_longitude_deg IS NOT NULL
          AND r.he_latitude_deg IS NOT NULL AND r.he_longitude_deg IS NOT NULL
          AND a.elevation_m IS NOT NULL
          AND a.elevation_m BETWEEN ? AND ?
        ORDER BY a.ident
        """,
        (min_elev_m, max_elev_m),
    ).fetchall()
    rng = random.Random(seed)
    idents = [str(row[0]) for row in rows]
    rng.shuffle(idents)
    airports = []
    for ident in idents:
        ap = repo.by_code(ident)
        if ap is None or not ap.runways:
            continue
        usable = [
            rw
            for rw in ap.runways
            if traj.haversine_km(rw.le_latitude_deg, rw.le_longitude_deg, rw.he_latitude_deg, rw.he_longitude_deg) >= 1.5
        ]
        if usable:
            airports.append((ap, usable[0]))
            if len(airports) >= count:
                break
    return airports


# ---------------------------------------------------------------------------
# Bug [3d] & [4]: TrajectoryHistoryStore jitter & HistorySample.on_ground
# ---------------------------------------------------------------------------


def test_history_sample_on_ground_optional_field_and_jitter_store_update() -> None:
    # 8-arg positional callers stay compatible and default on_ground=None.
    legacy = traj.HistorySample(NOW, 51.5, -0.1, 1200.0, 220.0, 90.0, 0.0, 0.5)
    assert legacy.on_ground is None

    store = traj.TrajectoryHistoryStore()
    s1 = traj.HistorySample(NOW + 0.22, 51.5000, -0.1000, 1200.0, 220.0, 90.0, 0.0, 0.3)
    s2 = traj.HistorySample(NOW, 51.5005, -0.1000, 1205.0, 221.0, 90.5, 0.0, 0.5)
    assert store.transition_is_plausible(s1, s2) is True

    store.add("4b1801", s1)
    hist = store.add("4b1801", s2)
    assert len(hist) == 1
    assert hist[-1] == s2

    # Larger out-of-order skew (< -0.25s) must still be rejected.
    too_old = traj.HistorySample(NOW - 0.50, 51.5010, -0.1000, 1205.0, 221.0, 90.5, 0.0, 1.0)
    assert store.transition_is_plausible(s2, too_old) is False
    hist_after = store.add("4b1801", too_old)
    assert hist_after[-1] == s2


def test_ground_evidence_detects_on_ground_without_baro_altitude_and_keeps_takeoff_free() -> None:
    obs_lat, obs_lon = 52.42, 4.76
    # Ground tug / taxiing jet reporting on_ground=True and altitude_m=None at 23.5 and 42 kt
    for spd in (23.5, 42.0):
        step_deg = (spd * traj.KNOTS_TO_KM_S * 10.0) / 111.32
        samples = [
            traj.HistorySample(NOW - 21.0, 52.320, 4.76, None, spd, 0.0, None, 1.0, on_ground=True),
            traj.HistorySample(NOW - 11.0, 52.320 + step_deg, 4.76, None, spd, 0.0, None, 1.0, on_ground=True),
            traj.HistorySample(NOW - 1.0, 52.320 + 2 * step_deg, 4.76, None, spd, 0.0, None, 1.0, on_ground=True),
        ]
        pred = v46.predict_trajectory_v46(samples, obs_lat, obs_lon, 15.0, now=NOW, user_altitude_m=-3.0)
        diag = v46.diagnostics_for(pred)
        assert diag["confidence"]["ground_evidence"] is True
        assert pred.state == "Prediction uncertain"
        assert pred.enters_alert_radius is False
        assert pred.confidence_score <= 0.20

    # High-speed accelerating takeoff roll must NOT be suppressed as taxiing ground clutter.
    takeoff = [
        traj.HistorySample(NOW - 16.0, 52.310, 4.76, None, 85.0, 0.0, 0.0, 0.5, on_ground=True),
        traj.HistorySample(NOW - 8.0, 52.314, 4.76, None, 118.0, 0.0, 1.5, 0.5, on_ground=True),
        traj.HistorySample(NOW, 52.320, 4.76, 45.0, 148.0, 0.0, 8.0, 0.5, on_ground=False),
    ]
    pred_to = v46.predict_trajectory_v46(takeoff, obs_lat, obs_lon, 15.0, now=NOW, user_altitude_m=-3.0)
    assert v46.diagnostics_for(pred_to)["confidence"]["ground_evidence"] is False


# ---------------------------------------------------------------------------
# Bug [5a, 5b, 5c]: Age-shifted CPA clamp, below-observer slant, reason string
# ---------------------------------------------------------------------------


def test_age_shifted_cpa_clamp_below_observer_slant_and_reason_string(monkeypatch: pytest.MonkeyPatch) -> None:
    prod_predict = _prod_chain(monkeypatch)
    obs_lat, obs_lon, obs_alt = 46.50, 8.00, 1500.0
    # Aircraft approaching at 300 kt from 9.205 km -> CPA 8.799 km (unshifted CPA_t ~ 17.4s), age = 18.0s
    cpa_lat, cpa_lon = traj.project_point(obs_lat, obs_lon, 8.80, 0.0)
    p2_lat, p2_lon = traj.project_point(cpa_lat, cpa_lon, 2.685, 270.0)
    p1_lat, p1_lon = traj.project_point(p2_lat, p2_lon, 0.772, 270.0)
    samples = [
        traj.HistorySample(NOW - 23.0, p1_lat, p1_lon, 800.0, 300.0, 90.0, 0.0, 0.5),
        traj.HistorySample(NOW - 18.0, p2_lat, p2_lon, 800.0, 300.0, 90.0, 0.0, 18.0),
    ]
    pred = prod_predict(samples, obs_lat, obs_lon, 9.0, now=NOW, user_altitude_m=obs_alt)
    assert pred.stale is False
    assert pred.enters_alert_radius is True
    assert pred.state == "Passing nearby"
    assert pred.current_distance_km <= 9.0
    assert pred.projected_closest_km <= 9.0
    assert "remains outside" not in pred.reason
    # Below-observer vertical slant must preserve 700 m vertical separation.
    expected_slant = math.hypot(pred.projected_closest_km, 0.700)
    assert pred.projected_closest_slant_km == pytest.approx(expected_slant, abs=0.05)

    # Receding cold-start inside radius must stay enters=False and never emit contradictory "remains outside" reason.
    away_lat, away_lon = traj.project_point(obs_lat, obs_lon, 3.20, 45.0)
    receding = [traj.HistorySample(NOW - 1.0, away_lat, away_lon, 5500.0, 340.0, 45.0, 0.0, 1.0)]
    for fn in (traj.predict_trajectory, scale_v53.predict_trajectory, v43.predict_trajectory_v43):
        p_rec = fn(receding, obs_lat, obs_lon, 15.0, now=NOW, user_altitude_m=obs_alt)
        assert p_rec.enters_alert_radius is False
        assert p_rec.projected_closest_km <= 15.0
        assert "remains outside" not in p_rec.reason


def test_age_shifted_cpa_and_below_observer_slant_across_real_airports(monkeypatch: pytest.MonkeyPatch) -> None:
    prod_predict = _prod_chain(monkeypatch)
    sites = _sample_commercial_airports(count=16, seed=101, min_elev_m=1200.0, max_elev_m=3500.0)
    assert len(sites) >= 12
    for ap, rw in sites:
        obs_lat, obs_lon, obs_alt = ap.latitude_deg, ap.longitude_deg, ap.elevation_m
        hdg = rw.le_heading_deg
        cpa_lat, cpa_lon = _offset_heading(obs_lat, obs_lon, hdg, 0.0, 8.80)
        p2_lat, p2_lon = _offset_heading(cpa_lat, cpa_lon, hdg, -2.685, 0.0)
        p1_lat, p1_lon = _offset_heading(cpa_lat, cpa_lon, hdg, -3.457, 0.0)
        ac_alt = max(0.0, obs_alt - 700.0)
        samples = [
            traj.HistorySample(NOW - 23.0, p1_lat, p1_lon, ac_alt, 300.0, hdg, 0.0, 0.5),
            traj.HistorySample(NOW - 18.0, p2_lat, p2_lon, ac_alt, 300.0, hdg, 0.0, 18.0),
        ]
        pred = prod_predict(samples, obs_lat, obs_lon, 9.0, now=NOW, user_altitude_m=obs_alt)
        assert pred.enters_alert_radius is True, f"{ap.ident} failed enters under 18s lag: {pred.state} / {pred.reason}"
        assert pred.projected_closest_slant_km is not None
        assert pred.projected_closest_slant_km > pred.projected_closest_km + 0.01, f"{ap.ident} zeroed below-observer slant"


# ---------------------------------------------------------------------------
# Bug [6]: <3-sample out-of-radius cap & Prediction uncertain cap
# ---------------------------------------------------------------------------


def test_short_out_of_radius_and_uncertain_predictions_stay_below_low_threshold() -> None:
    obs_lat, obs_lon = 40.58, -3.57
    p1_lat, p1_lon = traj.project_point(obs_lat, obs_lon, 72.0, 270.0)
    p2_lat, p2_lon = traj.project_point(obs_lat, obs_lon, 71.0, 270.0)
    p3_lat, p3_lon = traj.project_point(obs_lat, obs_lon, 70.0, 270.0)
    one = [traj.HistorySample(NOW - 1.0, p1_lat, p1_lon, 11582.4, 424.0, 90.0, 0.0, 1.0)]
    two = [
        traj.HistorySample(NOW - 6.0, p1_lat, p1_lon, 11582.4, 424.0, 90.0, 0.0, 1.0),
        traj.HistorySample(NOW - 1.0, p2_lat, p2_lon, 11582.4, 424.0, 90.0, 0.0, 1.0),
    ]
    for fn in (traj.predict_trajectory, scale_v53.predict_trajectory):
        for hist in (one, two):
            pred = fn(hist, obs_lat, obs_lon, 10.0, now=NOW)
            assert pred.confidence == "Uncertain"
            assert pred.confidence_score <= 0.35

    # In v4.6, 3-cycle confirmation in monitor.py remains the out-of-radius gate so
    # 3-step live alerts confirm in 3 cycles while uncertain states stay < 0.36.
    three = [
        traj.HistorySample(NOW - 11.0, p1_lat, p1_lon, 11582.4, 424.0, 90.0, 0.0, 1.0),
        traj.HistorySample(NOW - 6.0, p2_lat, p2_lon, 11582.4, 424.0, 90.0, 0.0, 1.0),
        traj.HistorySample(NOW - 1.0, p3_lat, p3_lon, 11582.4, 424.0, 90.0, 0.0, 1.0),
    ]
    p_three = v46.predict_trajectory_v46(three, obs_lat, obs_lon, 10.0, now=NOW)
    assert p_three.confidence_score >= 0.36

    uncertain = [traj.HistorySample(NOW - 1.0, 40.47, -3.57, None, 0.58, None, None, 1.0)]
    for fn in (traj.predict_trajectory, scale_v53.predict_trajectory, v46.predict_trajectory_v46):
        p_unc = fn(uncertain, obs_lat, obs_lon, 10.0, now=NOW)
        assert p_unc.state == "Prediction uncertain"
        assert p_unc.confidence == "Uncertain"
        assert p_unc.confidence_score < 0.36


# ---------------------------------------------------------------------------
# Bug [7a, 7b, 7c, 7d]: Airport DB headings, threshold vs ARP, neg baro AGL, StatisticsError
# ---------------------------------------------------------------------------


def test_airport_repository_recovers_null_heading_runways_and_skips_degenerate() -> None:
    repo = ar.airport_repository
    for icao in ("SBCG", "LTFO", "HALA", "SBAR"):
        ap = repo.by_code(icao)
        assert ap is not None
        assert ap.runways, f"{icao} runway lost due to NULL heading column"
        rw = ap.runways[0]
        expected_le = _bearing_deg(rw.le_latitude_deg, rw.le_longitude_deg, rw.he_latitude_deg, rw.he_longitude_deg)
        expected_he = _bearing_deg(rw.he_latitude_deg, rw.he_longitude_deg, rw.le_latitude_deg, rw.le_longitude_deg)
        assert abs(traj._angle_delta(rw.le_heading_deg, expected_le)) < 2.5
        assert abs(traj._angle_delta(rw.he_heading_deg, expected_he)) < 2.5

    # Degenerate identical-coordinate runways with NULL headings remain skipped.
    efpr = repo.by_code("EFPR")
    assert efpr is not None
    assert efpr.runways == ()


def test_short_final_arrival_threshold_geometry_across_failing_and_random_airports() -> None:
    specific_icaos = ["URSS", "KVPS", "OIGG", "EKCH", "DAOR", "ZUCK", "KSBD", "SBCG", "LTFO", "HALA", "SBAR"]
    pairs = []
    for icao in specific_icaos:
        ap = ar.airport_repository.by_code(icao)
        assert ap is not None and ap.runways
        rw = max(
            ap.runways,
            key=lambda r: traj.haversine_km(r.le_latitude_deg, r.le_longitude_deg, r.he_latitude_deg, r.he_longitude_deg),
        )
        pairs.append((ap, rw))
    pairs.extend(_sample_commercial_airports(count=30, seed=42))

    glide = math.tan(math.radians(3.0))
    spd_kts = 145.0
    spd_km_s = spd_kts * traj.KNOTS_TO_KM_S
    vr_mps = -spd_kts * 0.514444 * glide

    for ap, rw in pairs:
        hdg = rw.le_heading_deg
        obs_lat, obs_lon = _offset_heading(rw.le_latitude_deg, rw.le_longitude_deg, hdg, 5.5, 0.2)
        samples = []
        for step in range(6):
            dt = step * 10.0
            dist_before = 6.5 - spd_km_s * dt
            lat, lon = _offset_heading(rw.le_latitude_deg, rw.le_longitude_deg, hdg, -dist_before, 0.0)
            alt_m = ap.elevation_m + max(25.0, dist_before * 1000.0 * glide + 15.0)
            samples.append(traj.HistorySample(NOW - (50.0 - dt), lat, lon, alt_m, spd_kts, hdg, vr_mps, 1.0))

        pred = scale_v53.predict_trajectory(samples, obs_lat, obs_lon, 3.0, now=NOW, user_altitude_m=ap.elevation_m)
        ac = NormalizedAircraft(
            icao24="4bb111",
            callsign="TST111",
            latitude=samples[-1].latitude,
            longitude=samples[-1].longitude,
            altitude=samples[-1].altitude_m,
            ground_speed=spd_kts,
            velocity=spd_kts * 0.514444,
            heading=hdg,
            vertical_rate_mps=vr_mps,
            position_age_s=1.0,
        )
        res = airport_arrival_v6.evaluate_airport_arrival_v6(
            aircraft=ac, prediction=pred, samples=samples,
            user_lat=obs_lat, user_lon=obs_lon, alert_radius_km=3.0, now=NOW,
        )
        assert res.suppress_alert is True, f"{ap.ident}/{rw.le_ident} failed short_final suppression: {res.reason_code}"
        assert res.classification == "ARRIVAL"
        assert res.landing_path_enters_observer_radius is False


def test_negative_baro_agl_high_qnh_arrivals_across_real_airports_and_none_heading_guard() -> None:
    # 7b: LEMD IBE0436 reproducer with negative baro AGL (-174.7 m)
    lemd = ar.airport_repository.by_code("LEMD")
    assert lemd is not None
    rw = next(r for r in lemd.runways if r.he_ident == "36R")
    obs_lat, obs_lon = _offset_heading(rw.he_latitude_deg, rw.he_longitude_deg, rw.he_heading_deg, 5.5, 0.15)
    samples = [
        traj.HistorySample(NOW - 10.0, 40.425, -3.553, 470.0, 134.0, 359.0, -3.5, 1.0),
        traj.HistorySample(NOW - 5.0, 40.432, -3.553, 452.0, 133.0, 359.0, -3.5, 1.0),
        traj.HistorySample(NOW - 1.0, 40.438, -3.553, 434.3, 131.8, 359.0, -3.5, 1.0),
    ]
    pred = traj.predict_trajectory(samples, obs_lat, obs_lon, 3.0, now=NOW, user_altitude_m=lemd.elevation_m)
    ac = NormalizedAircraft(
        icao24="34260e", callsign="IBE0436", latitude=40.438, longitude=-3.553,
        altitude=434.3, velocity=67.8, heading=359.0, vertical_rate_mps=-3.5, position_age_s=1.0,
    )
    ap_eval = airport_arrival_v6.evaluate_airport_arrival_v6(
        aircraft=ac, prediction=pred, samples=samples,
        user_lat=obs_lat, user_lon=obs_lon, alert_radius_km=3.0, now=NOW,
    )
    assert ap_eval.matched_airport_icao == "LEMD"
    assert ap_eval.classification == "ARRIVAL"
    assert ap_eval.suppress_alert is True

    # 7b randomized geographic replay with -200m high-QNH pressure offset across 16 real airports
    sites = _sample_commercial_airports(count=16, seed=77)
    glide = math.tan(math.radians(3.0))
    for ap, rw_item in sites:
        hdg = rw_item.le_heading_deg
        olat, olon = _offset_heading(rw_item.le_latitude_deg, rw_item.le_longitude_deg, hdg, 5.5, 0.15)
        spd = 140.0
        vr = -spd * 0.514444 * glide
        trk = []
        for idx, dist_before in enumerate((3.5, 2.8, 2.1)):
            lat, lon = _offset_heading(rw_item.le_latitude_deg, rw_item.le_longitude_deg, hdg, -dist_before, 0.0)
            # True 3 deg glidepath minus 200 m high-QNH baro offset -> negative AGL (-90..-17 m)
            baro_alt = ap.elevation_m + dist_before * 1000.0 * glide - 200.0
            trk.append(traj.HistorySample(NOW - (10.0 - idx * 5.0), lat, lon, baro_alt, spd, hdg, vr, 1.0))
        p = traj.predict_trajectory(trk, olat, olon, 3.0, now=NOW, user_altitude_m=ap.elevation_m)
        ac_r = NormalizedAircraft(
            icao24="abc999", callsign="QNH999", latitude=trk[-1].latitude, longitude=trk[-1].longitude,
            altitude=trk[-1].altitude_m, velocity=spd * 0.514444, heading=hdg, vertical_rate_mps=vr, position_age_s=1.0,
        )
        res_r = airport_arrival_v6.evaluate_airport_arrival_v6(
            aircraft=ac_r, prediction=p, samples=trk,
            user_lat=olat, user_lon=olon, alert_radius_km=3.0, now=NOW,
        )
        assert res_r.classification == "ARRIVAL", f"{ap.ident} failed negative baro AGL arrival: {res_r.classification}"
        assert res_r.suppress_alert is True

    # 7c: None -> heading transitions in >=4-sample track must never raise StatisticsError
    egll_geom = airport_arrival_v6._candidate_airports_near(51.47, -0.46, max_distance_km=25.0)[0]
    t_samples = [
        terminal_v47.TerminalSample(NOW - 15.0, 51.471, -0.461, None, 0.0, None, None, 0.5),
        terminal_v47.TerminalSample(NOW - 10.0, 51.471, -0.462, None, 12.8, None, None, 0.5),
        terminal_v47.TerminalSample(NOW - 5.0, 51.470, -0.470, 50.0, 75.0, None, 1.0, 0.5),
        terminal_v47.TerminalSample(NOW, 51.465, -0.510, 342.9, 158.0, 268.19, 7.48, 0.5),
    ]
    assessment = terminal_v47.assess_terminal(t_samples, egll_geom, now=NOW)
    assert assessment.airport_icao == "EGLL"


# ---------------------------------------------------------------------------
# Bug [8]: Terrain Horizon Mask false-clear (<2 km bump & distant peak)
# ---------------------------------------------------------------------------


def test_horizon_mask_intervening_ridge_and_sub_2km_bump_never_false_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Legacy 4-arg HorizonMask with <2km bump (az=90) and 36km peak (az=180) must NOT fast-path clear
    sec = [(0.0, 0.0)] * 360
    sec[90] = (8.0, 1.0)
    sec[180] = (7.0, 36.0)
    legacy_mask = th61.HorizonMask(46.0, 7.0, 500.0, tuple(sec))
    monkeypatch.setattr(th61, "load_horizon_mask_sync", lambda *_a, **_kw: legacy_mask)
    monkeypatch.setattr(th61, "schedule_horizon_mask_warmup", lambda *_a, **_kw: None)

    isolated = OptionalCache(max_entries=16, max_pending=4, concurrency=2, timeout=1.0)
    monkeypatch.setattr(tv6, "_default_terrain_cache", lambda: isolated)

    ac_lat_s, ac_lon_s = traj.project_point(46.0, 7.0, 15.0, 180.0)
    res_south = tv6.evaluate_cached_terrain_los(
        observer_lat=46.0, observer_lon=7.0, observer_elevation_m=500.0,
        aircraft_lat=ac_lat_s, aircraft_lon=ac_lon_s, aircraft_altitude_m=1100.0,
        trigger_fetch=False,
    )
    assert res_south.status != "clear"
    assert res_south.reason_code != "TERRAIN_CLEAR_HORIZON_MASK"

    ac_lat_e, ac_lon_e = traj.project_point(46.0, 7.0, 15.0, 90.0)
    res_east = tv6.evaluate_cached_terrain_los(
        observer_lat=46.0, observer_lon=7.0, observer_elevation_m=500.0,
        aircraft_lat=ac_lat_e, aircraft_lon=ac_lon_e, aircraft_altitude_m=850.0,
        trigger_fetch=False,
    )
    assert res_east.status != "clear"
    assert res_east.reason_code != "TERRAIN_CLEAR_HORIZON_MASK"

    # 2. Cumulative profile HorizonMask blocks 15 km aircraft behind 6.5 km ridge even with 36 km peak & <2km bump
    profiles = tuple(
        ((5.5, 6.5), (7.0, 36.0)) if az == 180 else ((4.5, 8.0),) if az == 90 else ((0.2, 20.0),)
        for az in range(360)
    )
    profiled_mask = th61.HorizonMask(46.0, 7.0, 500.0, tuple(sec), sector_profiles=profiles)
    blocked_s, _, dist_s = th61.check_horizon_mask_los(
        profiled_mask,
        observer_lat=46.0, observer_lon=7.0,
        aircraft_lat=ac_lat_s, aircraft_lon=ac_lon_s,
        aircraft_altitude_m=1100.0, horizontal_distance_km=15.0,
    )
    assert blocked_s is True
    assert dist_s == pytest.approx(6.5, abs=0.1)

    # Across 16 real high-terrain airports, cumulative ridge at 6.5 km blocks 15 km low pass despite 36 km higher peak
    sites = _sample_commercial_airports(count=16, seed=88, min_elev_m=400.0, max_elev_m=3000.0)
    for ap, _ in sites:
        p_lat, p_lon = traj.project_point(ap.latitude_deg, ap.longitude_deg, 15.0, 180.0)
        p_mask = th61.HorizonMask(
            ap.latitude_deg, ap.longitude_deg, ap.elevation_m, tuple(sec), sector_profiles=profiles
        )
        # Aircraft 550m above observer at 15 km -> ~2.0 deg elevation < 5.5 deg ridge at 6.5 km
        blk, _, d_blk = th61.check_horizon_mask_los(
            p_mask,
            observer_lat=ap.latitude_deg, observer_lon=ap.longitude_deg,
            aircraft_lat=p_lat, aircraft_lon=p_lon,
            aircraft_altitude_m=ap.elevation_m + 550.0, horizontal_distance_km=15.0,
        )
        assert blk is True, f"{ap.ident} failed intervening ridge block"
        assert d_blk == pytest.approx(6.5, abs=0.1)


@pytest.mark.asyncio
async def test_compute_and_store_horizon_mask_persists_profile_and_ignores_sub_2km_bump(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    monkeypatch.setattr(th61, "_mem_cache", {})

    obs_lat, obs_lon, obs_elev = 46.0, 7.0, 500.0

    def _encode_rgb(elev_m: float) -> tuple[int, int, int]:
        v = max(0.0, float(elev_m) + 32768.0)
        r = int(v // 256.0)
        rem = v - r * 256.0
        g = int(rem)
        b = int(round((rem - g) * 256.0))
        return max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))

    # Build a synthetic elevation lookup encoded into Terrarium tile pixels:
    # - az ~ 90 deg: 1.0 km bump at 750 m (~14 deg, inside 2 km buffer -> ignored),
    #                11.0 km ridge at 1600 m (~5.6 deg) -> MUST block 20 km aircraft at 1100 m!
    # - az ~ 180 deg: 6.5 km ridge at 1130 m (~5.5 deg) AND 36.0 km peak at 5000 m (~7.0 deg)
    #                 -> MUST block 15 km aircraft at 1100 m at the 6.5 km ridge!
    def _synth_elev_at_px(tx: int, ty: int, px: int, py: int) -> float:
        return obs_elev

    class _FakeResp:
        def __init__(self, content: bytes) -> None:
            self.status_code = 200
            self.content = content

    # Patch _latlon_to_tile_px / _destination_latlon via exact tile pixel lookup
    center_tx, center_ty, _, _ = th61._latlon_to_tile_px(obs_lat, obs_lon, th61.TERRARIUM_ZOOM)
    # Precompute target pixel coordinates for the exact test rays
    pixel_elevs: dict[tuple[int, int, int, int], float] = {}
    for d_km, az, elev_m in (
        (1.0, 90.0, 750.0),
        (11.0, 90.0, 1600.0),
        (6.5, 180.0, 1130.0),
        (36.0, 180.0, 5000.0),
    ):
        slat, slon = th61._destination_latlon(obs_lat, obs_lon, az, d_km)
        pixel_elevs[th61._latlon_to_tile_px(slat, slon, th61.TERRARIUM_ZOOM)] = elev_m

    tile_bytes: dict[tuple[int, int], bytes] = {}
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            tx, ty = center_tx + dx, center_ty + dy
            img = Image.new("RGB", (256, 256), _encode_rgb(obs_elev))
            for (ptx, pty, px, py), elev_m in pixel_elevs.items():
                if (ptx, pty) == (tx, ty):
                    img.putpixel((px, py), _encode_rgb(elev_m))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            tile_bytes[(tx, ty)] = buf.getvalue()

    class _FakeClient:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def get(self, url: str):
            parts = url.rstrip(".png").split("/")
            tx, ty = int(parts[-2]), int(parts[-1])
            return _FakeResp(tile_bytes[(tx, ty)])

    monkeypatch.setattr(th61.httpx, "AsyncClient", _FakeClient)

    mask = await th61.compute_and_store_horizon_mask(obs_lat, obs_lon)
    assert mask is not None
    assert mask.sector_profiles is not None

    # Verify SQLite persistence survives memory cache clear
    monkeypatch.setattr(th61, "_mem_cache", {})
    reloaded = th61.load_horizon_mask_sync(obs_lat, obs_lon)
    assert reloaded is not None
    assert reloaded.sector_profiles is not None

    # Due East (90 deg): 1.0 km bump did not eclipse the 11.0 km ridge -> blocks 20 km @ 1100 m
    e_lat, e_lon = traj.project_point(obs_lat, obs_lon, 20.0, 90.0)
    blk_e, _, dist_e = th61.check_horizon_mask_los(
        reloaded, observer_lat=obs_lat, observer_lon=obs_lon,
        aircraft_lat=e_lat, aircraft_lon=e_lon,
        aircraft_altitude_m=1100.0, horizontal_distance_km=20.0,
    )
    assert blk_e is True
    assert dist_e == pytest.approx(11.0, abs=0.1)

    # Due South (180 deg): 36.0 km higher peak did not hide the 6.5 km ridge -> blocks 15 km @ 1100 m
    s_lat, s_lon = traj.project_point(obs_lat, obs_lon, 15.0, 180.0)
    blk_s, _, dist_s = th61.check_horizon_mask_los(
        reloaded, observer_lat=obs_lat, observer_lon=obs_lon,
        aircraft_lat=s_lat, aircraft_lon=s_lon,
        aircraft_altitude_m=1100.0, horizontal_distance_km=15.0,
    )
    assert blk_s is True
    assert dist_s == pytest.approx(6.5, abs=0.1)


# ---------------------------------------------------------------------------
# Bug [9]: Weather visibility MSL vs AGL & pt.altitude_m == 0.0
# ---------------------------------------------------------------------------


def test_weather_visibility_subtracts_elevation_for_metar_and_handles_zero_alt() -> None:
    # 1. Explicit KDEN case (5,431 ft = 1,655 m; aircraft at 6,500 ft MSL = 1,069 ft AGL under 2,500 ft OVC)
    kden_sky = wv61.CellSkySnapshot(
        weather_code=3,
        cloud_cover_total_pct=None,
        metar=wv61.MetarObservation(
            station_icao="KDEN",
            clouds=[wv61.CloudLayerCeiling("OVC", 2500.0, 0.96)],
            lowest_ceiling_ft=2500.0,
        ),
    )
    adv_kden = wv61.evaluate_spotting_sky_advisory(
        sky=kden_sky,
        aircraft_altitude_m=6500.0 / 3.28084,
        prediction=None,
        observer_lat=39.8617,
        observer_lon=-104.6732,
    )
    assert adv_kden.condition_label == "Below Ceiling"
    assert (adv_kden.visibility_probability_pct or 0) >= 85

    # 2. Explicit observer_elevation_m argument overrides for custom stations
    custom_sky = wv61.CellSkySnapshot(
        weather_code=3,
        cloud_cover_total_pct=95.0,
        metar=wv61.MetarObservation(
            station_icao="ZZZZ",
            clouds=[wv61.CloudLayerCeiling("OVC", 1500.0, 0.96)],
            lowest_ceiling_ft=1500.0,
        ),
    )
    adv_custom = wv61.evaluate_spotting_sky_advisory(
        sky=custom_sky,
        aircraft_altitude_m=914.0,  # ~3,000 ft MSL -> 1,000 ft AGL above 610 m observer
        prediction=None,
        observer_lat=40.58,
        observer_lon=-3.57,
        observer_elevation_m=609.0,
    )
    assert adv_custom.condition_label == "Below Ceiling"
    assert (adv_custom.visibility_probability_pct or 0) >= 85

    # 3. pt.altitude_m == 0.0 with aircraft_altitude_m=None must not substitute 9000 m
    pred_zero = traj.TrajectoryPrediction(
        "Approaching", "High", 0.9, 5.0, 5.0, -0.1, 1.0, 1.0, 30.0, 0.0,
        True, False, False, False, 0.0, 0.0, 1.0, 1.0, "ok",
        path=[traj.ProjectedPoint(0.0, 51.47, -0.45, 5.0, 5.0, 0.0, 270.0)],
    )
    sky_mid_cloud = wv61.CellSkySnapshot(
        weather_code=3,
        cloud_cover_total_pct=95.0,
        cloud_cover_low_pct=5.0,
        cloud_cover_mid_pct=95.0,
        metar=wv61.MetarObservation(
            station_icao="EGLL",
            clouds=[wv61.CloudLayerCeiling("OVC", 2000.0, 0.96)],
            lowest_ceiling_ft=2000.0,
        ),
    )
    adv_zero = wv61.evaluate_spotting_sky_advisory(
        sky=sky_mid_cloud,
        aircraft_altitude_m=None,
        prediction=pred_zero,
        observer_lat=51.47,
        observer_lon=-0.45,
        observer_elevation_m=0.0,
    )
    assert adv_zero.condition_label == "Below Ceiling"
    assert (adv_zero.visibility_probability_pct or 0) >= 85

    # 4. Randomized high-elevation (>= 600 m) airports worldwide
    high_sites = _sample_commercial_airports(count=20, seed=99, min_elev_m=600.0, max_elev_m=3200.0)
    assert len(high_sites) >= 15
    for ap, _ in high_sites:
        sky_ap = wv61.CellSkySnapshot(
            weather_code=3,
            cloud_cover_total_pct=95.0,
            metar=wv61.MetarObservation(
                station_icao=ap.gps_code or ap.ident,
                clouds=[wv61.CloudLayerCeiling("OVC", 1500.0, 0.96)],
                lowest_ceiling_ft=1500.0,
            ),
        )
        ac_alt_m = ap.elevation_m + 1000.0 / 3.28084
        adv = wv61.evaluate_spotting_sky_advisory(
            sky=sky_ap,
            aircraft_altitude_m=ac_alt_m,
            prediction=None,
            observer_lat=ap.latitude_deg,
            observer_lon=ap.longitude_deg,
        )
        assert adv.condition_label == "Below Ceiling", f"{ap.ident} elev={ap.elevation_m}m gave {adv.condition_label}"
        assert (adv.visibility_probability_pct or 0) >= 85
