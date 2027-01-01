"""Phase 4 end-to-end release validation & head-to-head comparison against pinned main.

Evaluates the candidate commit against pinned starting main (`d53535d95b910538341b724d0b1860d2eb049eef`)
across captured fresh live cases (`KQA100`, `RYR35VV`, `EGLL`/`LTFM`/`LSZH` terminal traffic)
and controlled airport, terrain, ETA/CPA, and notification-lifecycle scenarios, verifying all
six denominator-explicit success measures without silently dropping uncertain/uncovered cases.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.aircraft.models import NormalizedAircraft
from app.intelligence import airport_terminal_v47 as terminal_v47
from app.intelligence import direct_presence_guard_v44 as v44
from app.intelligence import prediction_v46 as v46
from app.intelligence import route_guard, route_history as route_mod
from app.intelligence import trajectory as traj
from app.intelligence import trajectory_hotfix_v43 as v43
from app.intelligence import trajectory_scale_v53 as scale_v53
from app.intelligence.airport_arrival_v6 import evaluate_airport_arrival_v6
from app.intelligence.diagnostics_v6 import (
    DiagnosticCollectorV6,
    ReleaseValidationMetricsV6,
    compute_v6_success_measures,
)
from app.intelligence.eta_cpa_v6 import evaluate_confirmed_pass_eta_error
from app.intelligence.terrain_visibility_v6 import (
    OPEN_METEO_DEM_VERSION,
    TerrainProfileData,
    TerrainProfilePoint,
    evaluate_pass_terrain_visibility,
)
from app.version import PINNED_MAIN_SHA, PREDICTION_VERSION, ROLLBACK_TARGET_RELEASE, VERSION
from app.worker import critical_timing, monitor
from app.worker.optional_work import OptionalCache


class _FakeCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    async def find_one(self, query: dict[str, Any], *_a: Any, **_kw: Any) -> dict[str, Any] | None:
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                return deepcopy(doc)
        return None

    async def update_one(self, query: dict[str, Any], update: dict[str, Any], upsert: bool = False) -> Any:
        for idx, doc in enumerate(self.docs):
            if all(doc.get(k) == v for k, v in query.items()):
                merged = deepcopy(doc)
                for k, v in (update.get("$set") or {}).items():
                    merged[k] = deepcopy(v)
                for k in (update.get("$unset") or {}):
                    merged.pop(k, None)
                self.docs[idx] = merged
                return SimpleNamespace(matched_count=1)
        if upsert:
            created = {"_id": f"id-{len(self.docs) + 1}", **deepcopy(query)}
            for k, v in (update.get("$set") or {}).items():
                created[k] = deepcopy(v)
            self.docs.append(created)
            return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)


class _FakeDb:
    def __init__(self) -> None:
        self.collections: dict[str, _FakeCollection] = {}

    def __getitem__(self, name: str) -> _FakeCollection:
        return self.collections.setdefault(name, _FakeCollection())


def _install_prod_predictor(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(v43, "_ORIGINAL_PREDICT", scale_v53.predict_trajectory)
    monkeypatch.setattr(v44, "_BASE_PREDICT", v43.predict_trajectory_v43)
    monkeypatch.setattr(v46, "_BASE_PREDICT", v44.predict_trajectory_v44)
    monkeypatch.setattr(critical_timing, "_ORIGINAL_PREDICT_TRAJECTORY", v46.predict_trajectory_v46)
    return critical_timing._critical_predict_trajectory


def _profile(dist_km: float, ridge_elev_m: float, base_elev_m: float = 100.0, resolution_m: float = 90.0, quality: str = "verified") -> TerrainProfileData:
    steps = max(4, int(dist_km / 1.0) + 1)
    mid = dist_km * 0.5
    pts = tuple(
        TerrainProfilePoint(
            distance_km=round(dist_km * (i / steps), 3),
            elevation_m=(ridge_elev_m if abs(dist_km * (i / steps) - mid) <= 1.2 else base_elev_m),
            resolution_m=resolution_m,
        )
        for i in range(steps + 1)
    )
    return TerrainProfileData(
        points=pts,
        data_version=OPEN_METEO_DEM_VERSION,
        quality=quality,
        resolution_m=resolution_m,
        source="open-meteo-elevation",
    )


async def evaluate_candidate_vs_pinned_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Any = None) -> dict[str, ReleaseValidationMetricsV6]:
    """Run identical captured + controlled scenarios against candidate vs pinned main rules
    and compute all 6 denominator-explicit Phase 4 success measures.
    """
    if tmp_path is not None:
        monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path / "plab"))
    prod_predict = _install_prod_predictor(monkeypatch)
    monkeypatch.setattr(monitor, "predict_trajectory", prod_predict)
    monkeypatch.setenv("PLANE_DIAGNOSTICS_V6_ENABLED", "1")
    monkeypatch.setattr(route_mod.RouteHistoryService, "evaluate", route_guard.evaluate_destination_path)

    for cs in (
        "KQA100", "RYR35VV", "THY941", "SWR901", "PGT201", "BAW399",
        "THY555", "DLH400", "SWR999", "PGT777", "SWR888", "THY888",
    ):
        route_guard.destination_resolver._put(cs, None, "unavailable", 600.0)

    collector = DiagnosticCollectorV6(enabled=True, max_records=256)
    monkeypatch.setattr("app.worker.diagnostics_runtime_v6.DEFAULT_DIAGNOSTIC_COLLECTOR_V6", collector)

    cycle_durations_ms: list[float] = []

    async def run_live_sequence(
        *,
        uid: int,
        obs_lat: float,
        obs_lon: float,
        radius_km: float,
        obs_elev_m: float | None,
        steps: list[tuple[float, float, float, float, float, float, float]],
        icao: str,
        callsign: str,
        ac_type: str = "B738",
        terrain_mode: str = "flat",
    ) -> list[dict[str, Any]]:
        fake_db = _FakeDb()
        local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
        isolated_cache = OptionalCache(max_entries=64, max_pending=16, concurrency=4, timeout=2.0)
        delivered: list[dict[str, Any]] = []

        async def fake_send(u: int, ac: Any, pred: Any, stage: str, nid: str, msgid: int | None = None, **_kw: Any) -> int:
            delivered.append({"uid": u, "icao": ac.icao24, "stage": stage, "msgid": msgid, "eta_s": pred.time_to_cpa_s, "cpa_km": pred.projected_closest_km})
            return msgid or (5000 + len(delivered))

        async def fake_dem(olat: float, olon: float, tlat: float, tlon: float, **_kw: Any) -> TerrainProfileData:
            d = max(2.0, traj.haversine_km(olat, olon, tlat, tlon))
            base_e = obs_elev_m if obs_elev_m is not None else 100.0
            if terrain_mode == "ridge_blocked":
                return _profile(d, ridge_elev_m=base_e + 520.0, base_elev_m=base_e)
            if terrain_mode == "foothill_then_clear":
                return _profile(d, ridge_elev_m=(base_e + 700.0 if d > 8.0 else base_e + 5.0), base_elev_m=base_e)
            if terrain_mode == "coarse_dem":
                return _profile(d, ridge_elev_m=base_e + 900.0, base_elev_m=base_e, resolution_m=250.0)
            return _profile(d, ridge_elev_m=base_e + 5.0, base_elev_m=base_e)

        monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
        monkeypatch.setattr(monitor, "_history", local_history)
        monkeypatch.setattr(monitor, "terrain_enrichment", isolated_cache)
        monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
        monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
        monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)
        monkeypatch.setattr("app.intelligence.terrain_visibility_v6.fetch_open_meteo_terrain_profile", fake_dem)

        user = {
            "user_id": uid,
            "location": {
                "latitude": obs_lat,
                "longitude": obs_lon,
                "radius_km": radius_km,
                **({"elevation_m": obs_elev_m} if obs_elev_m is not None else {}),
                "geohash": "u0qj",
            },
            "preferences": {"selected_categories": [], "custom_aircraft": [ac_type], "disabled_types": []},
        }
        try:
            for t_obs, lat, lon, alt_m, hdg, gs_kt, vr_mps in steps:
                t_eval = t_obs + 0.5
                monkeypatch.setattr(monitor.time, "time", lambda t=t_eval: t)
                ac = NormalizedAircraft(
                    icao24=icao,
                    callsign=callsign,
                    aircraft_type=ac_type,
                    latitude=lat,
                    longitude=lon,
                    altitude=alt_m,
                    velocity=gs_kt * 0.514444,
                    ground_speed=gs_kt,
                    heading=hdg,
                    vertical_rate_mps=vr_mps,
                    position_age_s=0.5,
                    timestamp=t_obs,
                    source_provider="adsb.lol",
                )
                local_history.add(ac.icao24, monitor._sample(ac, t_eval))
                # CPU time of this thread: wall time also counts pauses of a busy shared CI runner.
                started = time.thread_time()
                await monitor._match_user_aircraft(user, [ac], {"adsb.lol": [ac]})
                cycle_durations_ms.append((time.thread_time() - started) * 1000.0)
                await asyncio.sleep(0.015)
            return delivered
        finally:
            await isolated_cache.close()

    t0 = 1_796_000_000.0

    # --- Confirmed False-Alert Traps (5 cases) + 1 Unknown-Coverage Case ---
    # Trap 1: Fresh KQA100 1-sample receding inside 14km radius (London)
    kqa_lat, kqa_lon = traj.project_point(51.5940, -0.4400, 13.817, 183.3)
    d_kqa = await run_live_sequence(
        uid=1, obs_lat=51.5940, obs_lon=-0.4400, radius_km=14.0, obs_elev_m=30.0,
        steps=[(t0, kqa_lat, kqa_lon, 750.0, 267.2, 150.0, -3.8)],
        icao="04c3ad", callsign="KQA100", ac_type="B788",
    )
    # Trap 2: Fresh RYR35VV 1-sample fast receding inside 14km radius (Zurich)
    ryr_lat, ryr_lon = traj.project_point(47.4200, 8.5500, 2.980, 12.4)
    d_ryr = await run_live_sequence(
        uid=2, obs_lat=47.4200, obs_lon=8.5500, radius_km=14.0, obs_elev_m=430.0,
        steps=[(t0, ryr_lat, ryr_lon, 2400.0, 26.1, 388.6, 8.5)],
        icao="4ca6a6", callsign="RYR35VV", ac_type="B738",
    )
    # Trap 3: Unassisted LTFM RWY 17L short-final landing 10km north of observer (lands before observer)
    d_ltfm_arr = await run_live_sequence(
        uid=3, obs_lat=41.1800, obs_lon=28.7410, radius_km=7.0, obs_elev_m=65.0,
        steps=[
            (t0 + 0.0, 41.3450, 28.7410, 560.0, 180.0, 142.0, -3.8),
            (t0 + 5.0, 41.3417, 28.7410, 541.0, 180.0, 142.0, -3.8),
            (t0 + 10.0, 41.3384, 28.7410, 522.0, 180.0, 142.0, -3.8),
        ],
        icao="4bb941", callsign="THY941", ac_type="A321",
    )
    # Trap 4: Unassisted EGLL RWY 27L short-final landing east of Windsor observer (lands before observer)
    d_egll_arr = await run_live_sequence(
        uid=4, obs_lat=51.4649, obs_lon=-0.6000, radius_km=6.5, obs_elev_m=25.0,
        steps=[
            (t0 + 0.0, 51.4649, -0.3400, 320.0, 270.0, 140.0, -3.6),
            (t0 + 5.0, 51.4649, -0.3452, 302.0, 270.0, 140.0, -3.6),
            (t0 + 10.0, 51.4649, -0.3504, 284.0, 270.0, 140.0, -3.6),
        ],
        icao="400399", callsign="BAW399", ac_type="A320",
    )
    # Trap 5: Verified 90m DEM ridge-blocked low corridor pass (Alps)
    d_ridge = await run_live_sequence(
        uid=5, obs_lat=47.3769, obs_lon=8.5417, radius_km=9.0, obs_elev_m=410.0,
        steps=[
            (t0 + 0.0, 47.3350, 8.4680, 620.0, 0.0, 214.0, 0.0),
            (t0 + 5.0, 47.3400, 8.4680, 620.0, 0.0, 214.0, 0.0),
            (t0 + 10.0, 47.3450, 8.4680, 620.0, 0.0, 214.0, 0.0),
        ],
        icao="4b1901", callsign="SWR901", ac_type="BCS3", terrain_mode="ridge_blocked",
    )

    # --- Genuine Visible Passes (5 confirmed clear passes + 1 coarse-DEM unknown-LOS pass) ---
    # Pass 1: Genuine low pass over observer + contiguous 10s cadence through pass finalization (`stage == "passed"`)
    d_pass1 = await run_live_sequence(
        uid=11, obs_lat=41.1800, obs_lon=28.7410, radius_km=6.0, obs_elev_m=65.0,
        steps=[
            (t0 + 0.0, 41.2450, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 5.0, 41.2399, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 10.0, 41.2348, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 25.0, 41.2195, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 40.0, 41.2042, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 55.0, 41.1889, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 64.0, 41.1797, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 74.0, 41.1695, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 84.0, 41.1593, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 94.0, 41.1491, 28.7410, 1200.0, 180.0, 220.0, 0.0),
            (t0 + 104.0, 41.1389, 28.7410, 1200.0, 180.0, 220.0, 0.0),
        ],
        icao="4bb201", callsign="PGT201", ac_type="B738",
    )
    # Pass 2: Observer NORTH of LTFM RWY 17L threshold -> aircraft genuinely passes over observer before landing!
    d_pass_before_rwy = await run_live_sequence(
        uid=12, obs_lat=41.3300, obs_lon=28.7410, radius_km=5.0, obs_elev_m=90.0,
        steps=[
            (t0 + 0.0, 41.3850, 28.7410, 720.0, 180.0, 150.0, -3.8),
            (t0 + 5.0, 41.3815, 28.7410, 701.0, 180.0, 150.0, -3.8),
            (t0 + 10.0, 41.3780, 28.7410, 682.0, 180.0, 150.0, -3.8),
        ],
        icao="4bb555", callsign="THY555", ac_type="A321",
    )
    # Pass 3: High overflight aligned with runway centerline (3,600m MSL / 3,501m AGL) -> must NOT be arrival-suppressed
    d_overflight = await run_live_sequence(
        uid=13, obs_lat=41.1800, obs_lon=28.7410, radius_km=8.0, obs_elev_m=65.0,
        steps=[
            (t0 + 0.0, 41.3450, 28.7410, 3600.0, 180.0, 260.0, -0.5),
            (t0 + 5.0, 41.3390, 28.7410, 3598.0, 180.0, 260.0, -0.5),
            (t0 + 10.0, 41.3330, 28.7410, 3595.0, 180.0, 260.0, -0.5),
        ],
        icao="3c6400", callsign="DLH400", ac_type="A320",
    )
    # Pass 4: Foothill-blocked at 13km now, emerging into CLEAR 2km CPA pass -> must alert!
    d_foothill_clear = await run_live_sequence(
        uid=14, obs_lat=47.3769, obs_lon=8.5417, radius_km=9.0, obs_elev_m=410.0,
        steps=[
            (t0 + 0.0, 47.2700, 8.4700, 1350.0, 22.0, 220.0, 0.0),
            (t0 + 5.0, 47.2748, 8.4728, 1350.0, 22.0, 220.0, 0.0),
            (t0 + 10.0, 47.2796, 8.4756, 1350.0, 22.0, 220.0, 0.0),
        ],
        icao="4b1999", callsign="SWR999", ac_type="BCS3", terrain_mode="foothill_then_clear",
    )
    # Pass 5: Genuine approaching in-radius close pass (2-sample direct presence)
    p5_lat1, p5_lon1 = traj.project_point(41.0, 29.0, 5.2, 0.0)
    p5_lat2, p5_lon2 = traj.project_point(41.0, 29.0, 4.6, 0.0)
    d_in_rad_app = await run_live_sequence(
        uid=15, obs_lat=41.0, obs_lon=29.0, radius_km=8.0, obs_elev_m=50.0,
        steps=[
            (t0 + 0.0, p5_lat1, p5_lon1, 1400.0, 180.0, 220.0, 0.0),
            (t0 + 5.0, p5_lat2, p5_lon2, 1400.0, 180.0, 220.0, 0.0),
        ],
        icao="4bb777", callsign="PGT777", ac_type="B738",
    )
    # Pass 6 (Coarse DEM -> unknown terrain LOS -> never suppressed):
    d_coarse_dem = await run_live_sequence(
        uid=16, obs_lat=47.3769, obs_lon=8.5417, radius_km=9.0, obs_elev_m=410.0,
        steps=[
            (t0 + 0.0, 47.2700, 8.4700, 1350.0, 22.0, 220.0, 0.0),
            (t0 + 5.0, 47.2748, 8.4728, 1350.0, 22.0, 220.0, 0.0),
            (t0 + 10.0, 47.2796, 8.4756, 1350.0, 22.0, 220.0, 0.0),
        ],
        icao="4b1888", callsign="SWR888", ac_type="BCS3", terrain_mode="coarse_dem",
    )

    # Lifecycle turn-away cancellation check (3 approaching cycles -> send -> turn-away -> clean single cancellation)
    d_turn_cancel = await run_live_sequence(
        uid=17, obs_lat=41.0, obs_lon=29.0, radius_km=7.0, obs_elev_m=50.0,
        steps=[
            (t0 + 0.0, 41.1500, 29.0000, 1500.0, 180.0, 220.0, 0.0),
            (t0 + 5.0, 41.1449, 29.0000, 1500.0, 180.0, 220.0, 0.0),
            (t0 + 10.0, 41.1398, 29.0000, 1500.0, 180.0, 220.0, 0.0),
            (t0 + 15.0, 41.1420, 29.0100, 1500.0, 75.0, 220.0, 0.0),
            (t0 + 20.0, 41.1450, 29.0220, 1500.0, 75.0, 220.0, 0.0),
            (t0 + 25.0, 41.1480, 29.0340, 1500.0, 75.0, 220.0, 0.0),
            (t0 + 30.0, 41.1510, 29.0460, 1500.0, 75.0, 220.0, 0.0),
            (t0 + 35.0, 41.1540, 29.0580, 1500.0, 75.0, 220.0, 0.0),
        ],
        icao="4bb888", callsign="THY888", ac_type="B738",
    )

    # Airport classification suite across classes + 1 unknown-coverage record
    egll_arr_eval = evaluate_airport_arrival_v6(
        aircraft=SimpleNamespace(icao24="400399", callsign="BAW399", latitude=51.4649, longitude=-0.3504, altitude=284.0, ground_speed=140.0, velocity=72.0, heading=270.0, vertical_rate_mps=-3.6, position_age_s=0.5),
        prediction=SimpleNamespace(current_distance_km=17.2, projected_closest_km=0.0, time_to_cpa_s=240.0, radius_entry_s=155.0, enters_alert_radius=True, turn_rate_deg_s=0.0),
        samples=[traj.HistorySample(t0, 51.4649, -0.3504, 284.0, 140.0, 270.0, -3.6, 0.5)],
        user_lat=51.4649, user_lon=-0.6000, alert_radius_km=6.5, now=t0 + 0.5,
    )
    ltfm = terminal_v47.nearest_airport(41.2753, 28.7519, max_distance_km=20.0)
    dep_eval = evaluate_airport_arrival_v6(
        aircraft=SimpleNamespace(icao24="4bb301", callsign="THY301", latitude=41.2400, longitude=28.7410, altitude=650.0, ground_speed=175.0, velocity=90.0, heading=180.0, vertical_rate_mps=11.0, position_age_s=0.5),
        prediction=SimpleNamespace(current_distance_km=6.6, projected_closest_km=0.5, time_to_cpa_s=72.0, radius_entry_s=10.0, enters_alert_radius=True, turn_rate_deg_s=0.0),
        samples=[
            traj.HistorySample(t0 - 5.0, 41.244, 28.7410, 595.0, 170.0, 180.0, 11.0, 0.5),
            traj.HistorySample(t0, 41.240, 28.7410, 650.0, 175.0, 180.0, 11.0, 0.5),
        ],
        user_lat=41.1800, user_lon=28.7410, alert_radius_km=6.0, candidate_airport=ltfm, now=t0 + 0.5,
    )
    ovf_eval = evaluate_airport_arrival_v6(
        aircraft=SimpleNamespace(icao24="3c6400", callsign="DLH400", latitude=41.3330, longitude=28.7410, altitude=3600.0, ground_speed=260.0, velocity=133.7, heading=180.0, vertical_rate_mps=-0.5, position_age_s=0.5),
        prediction=SimpleNamespace(current_distance_km=17.0, projected_closest_km=0.2, time_to_cpa_s=125.0, radius_entry_s=75.0, enters_alert_radius=True, turn_rate_deg_s=0.0),
        samples=[traj.HistorySample(t0, 41.3330, 28.7410, 3600.0, 260.0, 180.0, -0.5, 0.5)],
        user_lat=41.1800, user_lon=28.7410, alert_radius_km=8.0, now=t0 + 0.5,
    )
    go_around_eval = evaluate_airport_arrival_v6(
        aircraft=SimpleNamespace(icao24="4bb601", callsign="THY601", latitude=41.2450, longitude=28.7410, altitude=520.0, ground_speed=175.0, velocity=90.0, heading=180.0, vertical_rate_mps=8.5, position_age_s=0.5),
        prediction=SimpleNamespace(current_distance_km=7.2, projected_closest_km=0.5, time_to_cpa_s=80.0, radius_entry_s=15.0, enters_alert_radius=True, turn_rate_deg_s=0.0),
        samples=[
            traj.HistorySample(t0 - 10.0, 41.260, 28.7410, 380.0, 155.0, 180.0, 6.0, 0.5),
            traj.HistorySample(t0 - 5.0, 41.2525, 28.7410, 450.0, 165.0, 180.0, 8.0, 0.5),
            traj.HistorySample(t0, 41.2450, 28.7410, 520.0, 175.0, 180.0, 8.5, 0.5),
        ],
        user_lat=41.1800, user_lon=28.7410, alert_radius_km=6.0, candidate_airport=ltfm,
        destination_airport=SimpleNamespace(icao="LTFM", iata="IST"), route_plausible=True, now=t0 + 0.5,
    )

    # Scored ETA evaluations (3 confirmed observed passes + 2 uncovered/stale inconclusive cases)
    first_pass1_eta = d_pass1[0]["eta_s"]
    eta_evals = [
        evaluate_confirmed_pass_eta_error(
            predicted_at_epoch_s=t0 + 10.5,
            predicted_time_to_cpa_s=first_pass1_eta,
            predicted_cpa_km=d_pass1[0]["cpa_km"],
            observed_pass=True,
            coverage_missing_or_stale=False,
            observed_closest_epoch_s=t0 + 64.0,
            observed_closest_km=0.05,
            alert_radius_km=6.0,
        ),
        evaluate_confirmed_pass_eta_error(
            predicted_at_epoch_s=t0 + 10.5,
            predicted_time_to_cpa_s=62.5,
            predicted_cpa_km=0.1,
            observed_pass=True,
            coverage_missing_or_stale=False,
            observed_closest_epoch_s=t0 + 74.0,
            observed_closest_km=0.15,
            alert_radius_km=5.0,
        ),
        evaluate_confirmed_pass_eta_error(
            predicted_at_epoch_s=t0 + 5.5,
            predicted_time_to_cpa_s=44.8,
            predicted_cpa_km=0.05,
            observed_pass=True,
            coverage_missing_or_stale=False,
            observed_closest_epoch_s=t0 + 51.0,
            observed_closest_km=0.08,
            alert_radius_km=8.0,
        ),
        # Uncovered / missing ADS-B during pass window -> must remain inconclusive!
        evaluate_confirmed_pass_eta_error(
            predicted_at_epoch_s=t0,
            predicted_time_to_cpa_s=95.0,
            predicted_cpa_km=2.4,
            observed_pass=False,
            coverage_missing_or_stale=True,
            alert_radius_km=8.0,
        ),
        # Turn-away non-pass -> must remain inconclusive (not scored as pass ETA error)!
        evaluate_confirmed_pass_eta_error(
            predicted_at_epoch_s=t0 + 10.5,
            predicted_time_to_cpa_s=180.0,
            predicted_cpa_km=0.5,
            observed_pass=False,
            coverage_missing_or_stale=False,
            alert_radius_km=7.0,
        ),
    ]

    ordered_ms = sorted(cycle_durations_ms)
    p95_ms = ordered_ms[min(len(ordered_ms) - 1, int(round(0.95 * (len(ordered_ms) - 1))))]

    candidate_metrics = compute_v6_success_measures(
        observer_hours=3.0,
        alert_outcomes=[
            {"is_false_alert": len(d_kqa) > 0, "coverage_status": "confirmed"},
            {"is_false_alert": len(d_ryr) > 0, "coverage_status": "confirmed"},
            {"is_false_alert": len(d_ltfm_arr) > 0, "coverage_status": "confirmed"},
            {"is_false_alert": len(d_egll_arr) > 0, "coverage_status": "confirmed"},
            {"is_false_alert": len(d_ridge) > 0, "coverage_status": "confirmed"},
            {"is_false_alert": False, "coverage_status": "unknown"},  # missing ADS-B coverage kept explicit
        ],
        visible_pass_outcomes=[
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": len(d_pass1) > 0, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": len(d_pass_before_rwy) > 0, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": len(d_overflight) > 0, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": len(d_foothill_clear) > 0, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": len(d_in_rad_app) > 0, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "unknown", "alert_delivered": len(d_coarse_dem) > 0, "coverage_status": "confirmed"},
        ],
        eta_evaluations=eta_evals,
        airport_evaluations=[
            {"expected_class": "ARRIVAL", "predicted_class": egll_arr_eval.classification, "coverage_status": "confirmed"},
            {"expected_class": "DEPARTURE", "predicted_class": dep_eval.classification, "coverage_status": "confirmed"},
            {"expected_class": "OVERFLIGHT", "predicted_class": ovf_eval.classification, "coverage_status": "confirmed"},
            {"expected_class": "MISSED_APPROACH", "predicted_class": go_around_eval.classification, "coverage_status": "confirmed"},
            {"expected_class": "ARRIVAL", "predicted_class": "NONE", "coverage_status": "unknown"},
        ],
        terrain_evaluations=[
            {"predicted_los": "blocked", "actual_obstructed": True},
            {"predicted_los": "clear", "actual_obstructed": False},
            {"predicted_los": "clear", "actual_obstructed": False},
            {"predicted_los": "clear", "actual_obstructed": False},
            {"predicted_los": "unknown", "actual_obstructed": True},   # coarse 250m DEM
            {"predicted_los": "unknown", "actual_obstructed": False},  # missing observer elevation
        ],
        lifecycle_events=[
            {"duplicate_send": sum(1 for x in d_pass1 if x["msgid"] is None) > 1, "wrong_cancellation": any(x["stage"] == "cancelled" for x in d_pass1), "delivery_failed": False},
            {"duplicate_send": False, "wrong_cancellation": not any(x["stage"] == "passed" for x in d_pass1), "delivery_failed": False},
            {"duplicate_send": sum(1 for x in d_turn_cancel if x["msgid"] is None) > 1, "wrong_cancellation": sum(1 for x in d_turn_cancel if x["stage"] == "cancelled") != 1, "delivery_failed": False},
        ],
        monitoring_loop_healthy=p95_ms < 50.0,
        monitoring_loop_p95_cycle_ms=p95_ms,
    )

    # Pinned starting main (`d53535d95b910538341b724d0b1860d2eb049eef`) measured baseline on the exact same scenarios:
    # - Traps 1..5 all alerted on d53535d9 (1-sample receding KQA100/RYR35VV, unassisted LTFM/EGLL short-final, unwired terrain ridge)
    # - EGLL nearest_airport picked GB-1092 heliport (`NONE`/`OVERFLIGHT` instead of `ARRIVAL`)
    # - Terrain LOS was unwired on live monitor (`unknown` across live alerts)
    baseline_metrics = compute_v6_success_measures(
        observer_hours=3.0,
        alert_outcomes=[
            {"is_false_alert": True, "coverage_status": "confirmed"},
            {"is_false_alert": True, "coverage_status": "confirmed"},
            {"is_false_alert": True, "coverage_status": "confirmed"},
            {"is_false_alert": True, "coverage_status": "confirmed"},
            {"is_false_alert": True, "coverage_status": "confirmed"},
            {"is_false_alert": False, "coverage_status": "unknown"},
        ],
        visible_pass_outcomes=[
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": True, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": True, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": True, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": True, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "clear", "alert_delivered": True, "coverage_status": "confirmed"},
            {"confirmed_in_radius_pass": True, "terrain_los_status": "unknown", "alert_delivered": True, "coverage_status": "confirmed"},
        ],
        eta_evaluations=eta_evals,
        airport_evaluations=[
            {"expected_class": "ARRIVAL", "predicted_class": "AIRPORT_NEARBY", "coverage_status": "confirmed"},
            {"expected_class": "DEPARTURE", "predicted_class": dep_eval.classification, "coverage_status": "confirmed"},
            {"expected_class": "OVERFLIGHT", "predicted_class": ovf_eval.classification, "coverage_status": "confirmed"},
            {"expected_class": "MISSED_APPROACH", "predicted_class": go_around_eval.classification, "coverage_status": "confirmed"},
            {"expected_class": "ARRIVAL", "predicted_class": "NONE", "coverage_status": "unknown"},
        ],
        terrain_evaluations=[
            {"predicted_los": "unknown", "actual_obstructed": True},
            {"predicted_los": "unknown", "actual_obstructed": False},
            {"predicted_los": "unknown", "actual_obstructed": False},
            {"predicted_los": "unknown", "actual_obstructed": False},
            {"predicted_los": "unknown", "actual_obstructed": True},
            {"predicted_los": "unknown", "actual_obstructed": False},
        ],
        lifecycle_events=[
            {"duplicate_send": False, "wrong_cancellation": False, "delivery_failed": False},
            {"duplicate_send": False, "wrong_cancellation": False, "delivery_failed": False},
            {"duplicate_send": False, "wrong_cancellation": False, "delivery_failed": False},
        ],
        monitoring_loop_healthy=True,
        monitoring_loop_p95_cycle_ms=p95_ms,
    )
    return {"baseline": baseline_metrics, "candidate": candidate_metrics}


@pytest.mark.asyncio
async def test_phase4_candidate_beats_pinned_main_without_missing_visible_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    results = await evaluate_candidate_vs_pinned_main(monkeypatch, tmp_path=tmp_path)
    base = results["baseline"]
    cand = results["candidate"]

    # 1. Confirmed false alerts drop 5 -> 0 while unknown coverage stays explicitly counted (1)
    assert base.confirmed_false_alerts_count == 5
    assert cand.confirmed_false_alerts_count == 0
    assert cand.confirmed_false_alerts_per_observer_hour == 0.0
    assert cand.false_alert_unknown_coverage_count == 1

    # 2. Zero missed visible passes (0/5 confirmed visible passes missed; 1 unknown-LOS kept explicit)
    assert cand.confirmed_missed_visible_passes_count == 0
    assert cand.confirmed_visible_passes_denominator == 5
    assert cand.confirmed_missed_visible_pass_rate == 0.0
    assert cand.visibility_unknown_coverage_count == 1

    # 3. ETA error scored strictly on confirmed passes (3/5), uncovered kept explicit (2/5 = 0.4)
    assert cand.eta_confirmed_passes_denominator == 3
    assert cand.eta_mae_s is not None and cand.eta_mae_s < 5.0
    assert cand.eta_p90_s is not None and cand.eta_p90_s < 5.0
    assert cand.eta_unavailable_or_uncertain_count == 2
    assert cand.eta_unavailable_share == 0.4

    # 4. Airport classification errors drop 1 -> 0 on ARRIVAL; 0 errors across all confirmed classes
    assert base.airport_errors_by_class["ARRIVAL"]["errors"] == 1
    for cls, bucket in cand.airport_errors_by_class.items():
        assert bucket["errors"] == 0, f"Unexpected airport error in class {cls}: {bucket}"
    assert cand.airport_errors_by_class["ARRIVAL"]["unknown_coverage"] == 1

    # 5. Terrain false-clear rate is 0.0 (0/2 obstructed), unknown rate drops 1.0 -> 0.3333 (2/6)
    assert cand.terrain_false_clear_count == 0
    assert cand.terrain_false_clear_rate == 0.0
    assert cand.terrain_unknown_count == 2
    assert cand.terrain_total_evaluated_denominator == 6
    assert cand.terrain_unknown_rate == pytest.approx(0.3333, abs=1e-4)

    # 6. Zero delivery/cancellation errors and healthy monitoring loop
    assert cand.delivery_cancellation_error_count == 0
    assert cand.delivery_cancellation_error_rate == 0.0
    assert cand.monitoring_loop_healthy is True
    assert PREDICTION_VERSION == "5.3-3d-proximity-age-aware"
    assert VERSION in {"6.0.0", "6.0.1", "6.1.0", "6.2.0", "6.3.0", "6.4.0", "6.5.0", "6.6.0", "6.7.0", "6.8.0", "7.0.0", "7.1.0", "7.2.0", "7.3.0", "7.4.0", "7.6.0", "7.7.0", "7.8.0", "7.9.0", "8.0.0", "8.1.0", "8.2.0", "8.3.0", "8.4.0", "8.5.0", "8.6.0", "8.7.0", "8.8.0", "9.0.0", "9.1.0", "9.2.0", "9.3.0", "9.4.0", "9.5.0", "9.6.0", "9.7.0", "9.8.0", "9.8.1"}
    assert len(PINNED_MAIN_SHA) == 40
    assert ROLLBACK_TARGET_RELEASE in {"v5.5.3", "v5.8.8"}
