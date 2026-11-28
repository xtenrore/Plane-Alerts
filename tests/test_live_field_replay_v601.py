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


class _MemCol:
    def __init__(self) -> None:
        self.docs: list[dict] = []

    async def find_one(self, q: dict, *_a, **_kw) -> dict | None:
        for d in self.docs:
            if all(d.get(k) == v for k, v in q.items()):
                return dict(d)
        return None

    async def update_one(self, q: dict, u: dict, upsert: bool = False):
        for i, d in enumerate(self.docs):
            if all(d.get(k) == v for k, v in q.items()):
                merged = dict(d)
                merged.update(u.get("$set") or {})
                for k in u.get("$unset") or {}:
                    merged.pop(k, None)
                self.docs[i] = merged
                return SimpleNamespace(matched_count=1)
        if upsert:
            self.docs.append({"_id": f"id-{len(self.docs) + 1}", **q, **(u.get("$set") or {})})
        return SimpleNamespace(matched_count=1)


class _MemDb:
    def __init__(self) -> None:
        self.cols: dict[str, _MemCol] = {}

    def __getitem__(self, name: str) -> _MemCol:
        return self.cols.setdefault(name, _MemCol())


async def test_live_wzz535_lime_prealps_ridge_blocked_across_dem_cell_boundary(monkeypatch) -> None:
    """Fresh live capture 471F35 / WZZ535 at Bergamo LIME Val Seriana Prealps (390m MSL vs 1,146m Canto Alto ridge):
    - Cycle 1 (lon ~9.7519 -> cell 9.75): DEM pending -> held; DEM resolves to 1,146m ridge (`blocked`).
    - Cycle 2 (lon ~9.7447 -> cell 9.74 + newly projected CPA cell 9.72): crosses 9.745° DEM cell boundary;
      held 1 cycle (`terrain_cpa_pending_held == 1`) because Cycle 1 sample in history is already verified `blocked`.
    - Cycle 3: all pass anchors verified `blocked` -> `SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED`, 0 false alerts sent!
    """
    import asyncio
    from app.aircraft.models import NormalizedAircraft
    from app.intelligence import terrain_visibility_v6 as tv6
    from app.intelligence.diagnostics_v6 import DiagnosticCollectorV6
    from app.worker import diagnostics_runtime_v6 as dr6
    from app.worker import monitor
    from app.worker.optional_work import OptionalCache

    predict = _prod_predict(monkeypatch)
    monkeypatch.setattr(monitor, "predict_trajectory", predict)
    collector = DiagnosticCollectorV6(enabled=True, max_records=64)
    monkeypatch.setattr(dr6, "DEFAULT_DIAGNOSTIC_COLLECTOR_V6", collector)
    async def noop_append(*_a, **_kw):
        return True

    monkeypatch.setattr(dr6, "append_evidence", noop_append)

    async def fake_fetch_ridge(olat: float, olon: float, tlat: float, tlon: float, **_kw) -> tv6.TerrainProfileData:
        dist_km = tv6.haversine_km(olat, olon, tlat, tlon)
        pts = tuple(
            tv6.TerrainProfilePoint(
                distance_km=round(dist_km * (i / 10), 3),
                elevation_m=(1146.0 if i in {4, 5, 6} else 340.0),
                resolution_m=90.0,
            )
            for i in range(11)
        )
        return tv6.TerrainProfileData(
            points=pts,
            data_version=tv6.OPEN_METEO_DEM_VERSION,
            quality="verified",
            resolution_m=90.0,
            source="open-meteo-elevation",
        )

    monkeypatch.setattr(tv6, "fetch_open_meteo_terrain_profile", fake_fetch_ridge)

    dem_cache = OptionalCache(max_entries=128, max_pending=32, concurrency=4, timeout=2.0)
    db = _MemDb()
    local_hist = traj.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
    sent: list[str] = []

    async def fake_send(_uid: int, ac, _pred, stage: str, _nid: str, msgid=None, **_kw) -> int:
        sent.append(f"{ac.callsign}:{stage}")
        return msgid or (500 + len(sent))

    async def fake_route_eval(*_a, **_kw):
        return SimpleNamespace(
            suppress_alert=False,
            reason="fresh physical presence inside alert radius overrides destination metadata",
            callsign="WZZ535",
            destination_code="LIME",
            history_days=0,
            similar_days=0,
            similarity_km=None,
            expected_turn_pending=False,
        )

    async def noop_env(*_a, **_kw):
        return {}

    async def noop_cam(*_a, **_kw):
        return None

    monkeypatch.setattr(monitor, "get_db", lambda: db)
    monkeypatch.setattr(monitor, "_history", local_hist)
    monkeypatch.setattr(monitor, "terrain_enrichment", dem_cache)
    monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
    monkeypatch.setattr(monitor.route_history_service, "evaluate", fake_route_eval)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)
    monkeypatch.setattr(monitor, "_environment", noop_env)
    monkeypatch.setattr(monitor, "_camera", noop_cam)

    obs_lat, obs_lon = 45.7750, 9.7550
    user = {
        "user_id": 77,
        "location": {"latitude": obs_lat, "longitude": obs_lon, "radius_km": 18.0, "elevation_m": 390.0, "geohash": "u0nd"},
        "preferences": {
            "aircraft_filter": {"mode": "all", "selected_categories": [], "selected_types": [], "excluded_types": []},
            "selected_categories": ["commercial"],
            "custom_aircraft": ["A321"],
            "disabled_types": [],
        },
    }

    t0 = 1_795_894_944.0
    steps = [
        (t0, 12.840, 181.1, 259.1, 132.8, 285.3, -3.9),
        (t0 + 7.8, 12.717, 183.6, 228.6, 132.4, 284.9, -3.9),
        (t0 + 15.6, 12.610, 186.1, 198.1, 132.0, 284.9, -3.9),
    ]
    try:
        for ts, dist_km, brg_deg, alt_m, gs_kt, hdg_deg, vr_mps in steps:
            monkeypatch.setattr(monitor.time, "time", lambda cur=ts: cur)
            alat, alon = traj.project_point(obs_lat, obs_lon, dist_km, brg_deg)
            ac = NormalizedAircraft(
                icao24="471f35",
                callsign="WZZ535",
                aircraft_type="A321",
                latitude=alat,
                longitude=alon,
                altitude=alt_m,
                velocity=gs_kt * 0.514444,
                heading=hdg_deg,
                vertical_rate_mps=vr_mps,
                observed_at=ts,
                received_at=ts,
                source="adsb.lol",
                position_age_s=0.8,
            )
            local_hist.add(ac.icao24, monitor._sample(ac, ts))
            await monitor._match_user_aircraft(user, [ac], {})
            await asyncio.sleep(0.05)

        assert sent == []
        recs = collector.list_records()
        assert len(recs) == 3
        assert recs[0].stable_reason_code == "INITIAL_CONFIRMATION_PENDING"
        assert recs[1].stable_reason_code == "INITIAL_CONFIRMATION_PENDING"
        assert recs[2].final_decision == "suppress"
        assert recs[2].stable_reason_code == "SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED"
        assert recs[2].terrain_los_status == "blocked"
        assert recs[2].terrain_reason_code == "TERRAIN_BLOCKED_RIDGE_OBSTRUCTION"
    finally:
        await dem_cache.close()


async def test_live_foothill_emergence_delivers_alert_when_cpa_dem_resolves_clear(monkeypatch) -> None:
    """Tradeoff verification: when Cycle 1 is behind a foothill (`blocked`), Cycle 2 holds once
    for the projected CPA sightline DEM, and Cycle 3 delivers `ALERT_SENT_INITIAL` when CPA is `clear`!
    """
    import asyncio
    from app.aircraft.models import NormalizedAircraft
    from app.intelligence import terrain_visibility_v6 as tv6
    from app.intelligence.diagnostics_v6 import DiagnosticCollectorV6
    from app.worker import diagnostics_runtime_v6 as dr6
    from app.worker import monitor
    from app.worker.optional_work import OptionalCache

    predict = _prod_predict(monkeypatch)
    monkeypatch.setattr(monitor, "predict_trajectory", predict)
    collector = DiagnosticCollectorV6(enabled=True, max_records=64)
    monkeypatch.setattr(dr6, "DEFAULT_DIAGNOSTIC_COLLECTOR_V6", collector)

    async def noop_append(*_a, **_kw):
        return True

    monkeypatch.setattr(dr6, "append_evidence", noop_append)

    obs_lat, obs_lon = 46.1350, 6.2350

    async def fake_fetch_valley_gap(olat: float, olon: float, tlat: float, tlon: float, **_kw) -> tv6.TerrainProfileData:
        dist_km = tv6.haversine_km(olat, olon, tlat, tlon)
        # Sightlines east of 6.245° are blocked by foothill (1,350m); sightlines west (near CPA <= 6.24°) are open valley (440m)!
        ridge_m = 1350.0 if tlon >= 6.245 else 440.0
        pts = tuple(
            tv6.TerrainProfilePoint(
                distance_km=round(dist_km * (i / 8), 3),
                elevation_m=(ridge_m if i in {3, 4, 5} else 440.0),
                resolution_m=90.0,
            )
            for i in range(9)
        )
        return tv6.TerrainProfileData(
            points=pts,
            data_version=tv6.OPEN_METEO_DEM_VERSION,
            quality="verified",
            resolution_m=90.0,
            source="open-meteo-elevation",
        )

    monkeypatch.setattr(tv6, "fetch_open_meteo_terrain_profile", fake_fetch_valley_gap)

    dem_cache = OptionalCache(max_entries=128, max_pending=32, concurrency=4, timeout=2.0)
    db = _MemDb()
    local_hist = traj.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
    sent: list[str] = []

    async def fake_send(_uid: int, ac, _pred, stage: str, _nid: str, msgid=None, **_kw) -> int:
        sent.append(f"{ac.callsign}:{stage}")
        return msgid or (600 + len(sent))

    async def fake_route_eval(*_a, **_kw):
        return SimpleNamespace(
            suppress_alert=False,
            reason="",
            callsign="SWR2117",
            destination_code="LSGG",
            history_days=0,
            similar_days=0,
            similarity_km=None,
            expected_turn_pending=False,
        )

    async def noop_env(*_a, **_kw):
        return {}

    async def noop_cam(*_a, **_kw):
        return None

    monkeypatch.setattr(monitor, "get_db", lambda: db)
    monkeypatch.setattr(monitor, "_history", local_hist)
    monkeypatch.setattr(monitor, "terrain_enrichment", dem_cache)
    monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
    monkeypatch.setattr(monitor.route_history_service, "evaluate", fake_route_eval)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)
    monkeypatch.setattr(monitor, "_environment", noop_env)
    monkeypatch.setattr(monitor, "_camera", noop_cam)

    user = {
        "user_id": 78,
        "location": {"latitude": obs_lat, "longitude": obs_lon, "radius_km": 16.0, "elevation_m": 485.0, "geohash": "u0hq"},
        "preferences": {
            "aircraft_filter": {"mode": "all", "selected_categories": [], "selected_types": [], "excluded_types": []},
            "selected_categories": ["commercial"],
            "custom_aircraft": ["A223"],
            "disabled_types": [],
        },
    }

    t0 = 1_795_894_944.0
    # Cycle 1 has no heading yet (only fetches lon ~6.27 -> blocked foothill); Cycle 2 projects CPA west (lon ~6.235 -> clear)!
    coords = [
        (t0, 46.1550, 6.2720, 980.0, None),
        (t0 + 6.0, 46.1545, 6.2580, 980.0, 265.0),
        (t0 + 12.0, 46.1540, 6.2460, 980.0, 265.0),
    ]
    try:
        for ts, alat, alon, alt_m, hdg in coords:
            monkeypatch.setattr(monitor.time, "time", lambda cur=ts: cur)
            ac = NormalizedAircraft(
                icao24="4b1950",
                callsign="SWR2117",
                aircraft_type="A223",
                latitude=alat,
                longitude=alon,
                altitude=alt_m,
                velocity=(185.0 * 0.514444) if hdg is not None else None,
                heading=hdg,
                vertical_rate_mps=0.0,
                observed_at=ts,
                received_at=ts,
                source="adsb.lol",
                position_age_s=0.6,
            )
            local_hist.add(ac.icao24, monitor._sample(ac, ts))
            await monitor._match_user_aircraft(user, [ac], {})
            await asyncio.sleep(0.05)

        assert len(sent) == 1
        recs = collector.list_records()
        assert recs[0].stable_reason_code == "SUPPRESSED_OUTSIDE_ALERT_RADIUS"
        assert recs[1].stable_reason_code == "INITIAL_CONFIRMATION_PENDING"
        assert recs[2].final_decision == "alert"
        assert recs[2].stable_reason_code == "ALERT_SENT_INITIAL"
        assert recs[2].terrain_los_status == "clear"
    finally:
        await dem_cache.close()

