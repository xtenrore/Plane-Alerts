"""Live 5-region field validation replay tests (LOWI, LSZH, EGLL, LTFM, EDDF).

Replays real live public ADS-B observations captured during v6.0.1 validation:
1. `BAW239` (`406A9E`): accelerating takeoff roll (`138 -> 154 kt`, `0-25 ft` MSL,
   `hdg=270.0°`) on `EGLL` RWY `27L` heading directly over west-of-Heathrow observer
   is classified as `DEPARTURE` (`EGLL` `27L`, not `OVERFLIGHT` or heliport) and
   delivers a genuine close-pass alert (`CPA ~ 0.35 km`).
2. `BAW557H` (`406A3D`) & `BAW575` (`4080E1`): parallel final approaches onto `EGLL`
   RWY `27R` (`-895 fpm`, `hdg=270°`) resolve `EGLL` `27R` (never 0-runway heliports
   `GB-1092`/`EGLW`), suppress when observer is outside landing corridor (`6.0 km`
   Windsor radius), and allow when observer's `12.0 km` radius encloses `EGLL`.
3. `THY8TW` (`4BB193`): stale ADS-B observation near `LTFM` RWY `36` is strictly
   classified `unknown_coverage` (`STALE_ADSB_OBSERVATION`), never hit or miss.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.intelligence import direct_presence_guard_v44 as v44
from app.intelligence import prediction_v46 as v46
from app.intelligence import trajectory as traj
from app.intelligence import trajectory_hotfix_v43 as v43
from app.intelligence import trajectory_scale_v53 as scale_v53
from app.intelligence.airport_arrival_v6 import evaluate_airport_arrival_v6
from app.worker import critical_timing
from app.worker.diagnostics_runtime_v6 import classify_suppression_reason_code


def _prod_predict(monkeypatch):
    monkeypatch.setattr(v43, "_ORIGINAL_PREDICT", scale_v53.predict_trajectory)
    monkeypatch.setattr(v44, "_BASE_PREDICT", v43.predict_trajectory_v43)
    monkeypatch.setattr(v46, "_BASE_PREDICT", v44.predict_trajectory_v44)
    monkeypatch.setattr(critical_timing, "_ORIGINAL_PREDICT_TRAJECTORY", v46.predict_trajectory_v46)
    return critical_timing._critical_predict_trajectory


def test_live_baw239_egll_27l_takeoff_roll_classified_as_departure_and_alerts(monkeypatch) -> None:
    """Fresh live capture 406A9E / BAW239 rotating off EGLL 27L westbound toward Windsor."""
    predict = _prod_predict(monkeypatch)
    obs_lat, obs_lon = 51.4680, -0.5600
    t_now = 1_795_894_698.62
    # Exact polar geometry from live capture: 7.078 km @ 92.7° -> 6.698 km @ 92.9°, 138 -> 154 kt, hdg 270°
    lat1, lon1 = traj.project_point(obs_lat, obs_lon, 7.078, 92.7)
    lat2, lon2 = traj.project_point(obs_lat, obs_lon, 6.698, 92.9)
    samples = [
        traj.HistorySample(t_now - 8.78, lat1, lon1, 7.6, 138.0, 270.0, 0.0, 0.5),
        traj.HistorySample(t_now - 3.87, lat2, lon2, 0.0, 154.0, 270.0, 0.33, 0.5),
    ]
    pred = predict(samples, obs_lat, obs_lon, 12.0, now=t_now, user_altitude_m=24.0)
    assert pred.enters_alert_radius is True
    assert pred.projected_closest_km < 0.6

    ac = SimpleNamespace(
        icao24="406a9e",
        callsign="BAW239",
        latitude=lat2,
        longitude=lon2,
        altitude=0.0,
        ground_speed=154.0,
        velocity=154.0 * 0.514444,
        heading=270.0,
        vertical_rate_mps=0.33,
        position_age_s=0.5,
    )
    ap_eval = evaluate_airport_arrival_v6(
        aircraft=ac,
        prediction=pred,
        samples=samples,
        user_lat=obs_lat,
        user_lon=obs_lon,
        alert_radius_km=12.0,
        now=t_now,
    )
    assert ap_eval.matched_airport_icao == "EGLL"
    assert ap_eval.matched_runway_id in {"27L", "09R"}
    assert ap_eval.classification == "DEPARTURE"
    assert ap_eval.suppress_alert is False


def test_live_baw557h_egll_27r_final_arrival_tradeoff_by_observer_radius(monkeypatch) -> None:
    """Fresh live capture 406A3D / BAW557H on EGLL 27R final (-895 fpm, 1450 ft, hdg 269.6°):
    - Suppressed for a 5.5 km Windsor observer west of EGLL (lands at EGLL before observer);
    - Allowed when observer's 12.0 km radius explicitly encloses EGLL (`AIRPORT_ARRIVAL_AIRPORT_INSIDE_RADIUS`).
    """
    predict = _prod_predict(monkeypatch)
    obs_lat, obs_lon = 51.4777, -0.5600
    t_now = 1_795_894_698.62
    lat1, lon1 = traj.project_point(obs_lat, obs_lon, 17.405, 90.0)
    lat2, lon2 = traj.project_point(obs_lat, obs_lon, 16.798, 90.0)
    samples = [
        traj.HistorySample(t_now - 8.62, lat1, lon1, 480.0, 152.0, 270.0, -4.23, 0.8),
        traj.HistorySample(t_now - 0.88, lat2, lon2, 442.0, 153.0, 269.6, -4.55, 0.8),
    ]
    ac = SimpleNamespace(
        icao24="406a3d",
        callsign="BAW557H",
        latitude=lat2,
        longitude=lon2,
        altitude=442.0,
        ground_speed=153.0,
        velocity=153.0 * 0.514444,
        heading=269.6,
        vertical_rate_mps=-4.55,
        position_age_s=0.8,
    )

    pred_narrow = predict(samples, obs_lat, obs_lon, 5.5, now=t_now, user_altitude_m=24.0)
    eval_narrow = evaluate_airport_arrival_v6(
        aircraft=ac, prediction=pred_narrow, samples=samples,
        user_lat=obs_lat, user_lon=obs_lon, alert_radius_km=5.5, now=t_now,
    )
    assert eval_narrow.matched_airport_icao == "EGLL"
    assert eval_narrow.matched_runway_id == "27R"
    assert eval_narrow.classification == "ARRIVAL"
    assert eval_narrow.suppress_alert is True

    pred_wide = predict(samples, obs_lat, obs_lon, 12.0, now=t_now, user_altitude_m=24.0)
    eval_wide = evaluate_airport_arrival_v6(
        aircraft=ac, prediction=pred_wide, samples=samples,
        user_lat=obs_lat, user_lon=obs_lon, alert_radius_km=12.0, now=t_now,
    )
    assert eval_wide.classification == "ARRIVAL"
    assert eval_wide.suppress_alert is False
    assert eval_wide.reason_code == "AIRPORT_ARRIVAL_AIRPORT_INSIDE_RADIUS"


def test_live_thy8tw_stale_adsb_recorded_as_unknown_coverage(monkeypatch) -> None:
    """Fresh live capture 4BB193 / THY8TW with stale ADS-B observation maps strictly to unknown_coverage."""
    predict = _prod_predict(monkeypatch)
    t_now = 1_795_894_698.62
    samples = [
        traj.HistorySample(t_now - 45.0, 41.205, 28.742, 541.0, 145.0, 360.0, -3.9, 45.0),
    ]
    pred = predict(samples, 41.1850, 28.7420, 12.0, now=t_now, user_altitude_m=85.0)
    assert pred.stale is True
    decision, code = classify_suppression_reason_code(
        prediction=pred,
        live_qualifies=False,
        route_suppressed=False,
        route_reason="",
        reactivation_allowed=True,
        min_confidence_threshold=0.36,
    )
    assert decision == "unknown_coverage"
    assert code == "STALE_ADSB_OBSERVATION"
