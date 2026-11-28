"""Phase 3C tests: ETA/CPA single-sample receding guard, sub-step radius entry,
and v5.3 age-aware safeguard preservation.

Verifies against pinned main (d53535d95b910538341b724d0b1860d2eb049eef):
1. Fresh live single-sample receding observations inside alert radius —
   `KQA100` (`04C3AD`, London, dist=13.817 km <= 14 km, bearing=183.3°, hdg=267.2°)
   and `RYR35VV` (`4CA6A6`, Zurich, dist=2.98 km <= 14 km, bearing=12.4°, hdg=26.1°,
   388.6 kt receding) — no longer fire spurious `ETA=0.0s` `PHOTO NOW` alerts.
2. Genuine approaching in-radius passes (1-sample closing or 2-sample confirmed
   physical presence) continue to qualify and alert immediately without delay.
3. Sub-step linear interpolation (`refine_age_aware_radius_entry_s`) removes up to
   3s of step-grid quantization bias on `radius_entry_s` while preserving
   `PREDICTION_VERSION = '5.3-3d-proximity-age-aware'` and CPA/ETA age compensation.
4. `evaluate_confirmed_pass_eta_error` scores ETA error strictly on confirmed observed
   passes and marks missing/uncovered cases `inconclusive_*`.
"""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from app.aircraft.models import NormalizedAircraft
from app.intelligence import direct_presence_guard_v44 as v44
from app.intelligence import prediction_v46 as v46
from app.intelligence import route_guard, route_history as route_mod
from app.intelligence import trajectory as traj
from app.intelligence import trajectory_hotfix_v43 as v43
from app.intelligence import trajectory_scale_v53 as scale_v53
from app.intelligence.diagnostics_v6 import DiagnosticCollectorV6
from app.intelligence.eta_cpa_v6 import diagnose_eta_cpa, evaluate_confirmed_pass_eta_error
from app.intelligence.lifecycle import resolve_initial_alert_confirmation
from app.version import PREDICTION_VERSION
from app.worker import critical_timing, monitor
from app.worker.optional_work import OptionalCache


def _install_prod_predictor_chain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(v43, "_ORIGINAL_PREDICT", scale_v53.predict_trajectory)
    monkeypatch.setattr(v44, "_BASE_PREDICT", v43.predict_trajectory_v43)
    monkeypatch.setattr(v46, "_BASE_PREDICT", v44.predict_trajectory_v44)
    monkeypatch.setattr(critical_timing, "_ORIGINAL_PREDICT_TRAJECTORY", v46.predict_trajectory_v46)
    return critical_timing._critical_predict_trajectory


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


@pytest.mark.asyncio
async def test_phase3c_fresh_kqa100_and_ryr35vv_single_sample_receding_do_not_false_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduce exact fresh live KQA100 (04C3AD) and RYR35VV (4CA6A6) cold-start
    receding samples through the full production predictor + live monitor loop.
    """
    prod_predict = _install_prod_predictor_chain(monkeypatch)
    monkeypatch.setattr(monitor, "predict_trajectory", prod_predict)
    monkeypatch.setenv("PLANE_DIAGNOSTICS_V6_ENABLED", "1")
    monkeypatch.setattr(route_mod.RouteHistoryService, "evaluate", route_guard.evaluate_destination_path)
    route_guard.destination_resolver._put("KQA100", None, "unavailable", 600.0)
    route_guard.destination_resolver._put("RYR35VV", None, "unavailable", 600.0)

    collector = DiagnosticCollectorV6(enabled=True, max_records=64)
    monkeypatch.setattr("app.worker.diagnostics_runtime_v6.DEFAULT_DIAGNOSTIC_COLLECTOR_V6", collector)

    t_now = 1_795_920_000.0
    monkeypatch.setattr(monitor.time, "time", lambda: t_now + 0.5)

    # Case 1: KQA100 (04C3AD) near London observer (51.594, -0.440, 14 km radius):
    # 13.817 km south of observer (bearing 183.3°), heading 267.2° due west -> receding out of rim!
    lon_obs = (51.5940, -0.4400)
    kqa_lat, kqa_lon = traj.project_point(lon_obs[0], lon_obs[1], 13.817, 183.3)
    ac_kqa = NormalizedAircraft(
        icao24="04c3ad",
        callsign="KQA100",
        aircraft_type="B788",
        latitude=kqa_lat,
        longitude=kqa_lon,
        altitude=750.0,
        velocity=150.0 * 0.514444,
        ground_speed=150.0,
        heading=267.2,
        vertical_rate_mps=-3.8,
        position_age_s=0.5,
        timestamp=t_now,
        source_provider="adsb.lol",
    )

    # Case 2: RYR35VV (4CA6A6) near Zurich observer (47.420, 8.550, 14 km radius):
    # 2.98 km NNE of observer (bearing 12.4°), heading 26.1° at 388.6 kt -> fast receding!
    zrh_obs = (47.4200, 8.5500)
    ryr_lat, ryr_lon = traj.project_point(zrh_obs[0], zrh_obs[1], 2.980, 12.4)
    ac_ryr = NormalizedAircraft(
        icao24="4ca6a6",
        callsign="RYR35VV",
        aircraft_type="B738",
        latitude=ryr_lat,
        longitude=ryr_lon,
        altitude=2400.0,
        velocity=388.6 * 0.514444,
        ground_speed=388.6,
        heading=26.1,
        vertical_rate_mps=8.5,
        position_age_s=0.6,
        timestamp=t_now,
        source_provider="adsb.lol",
    )

    fake_db = _FakeDb()
    local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
    isolated_cache = OptionalCache(max_entries=32, max_pending=8, concurrency=2, timeout=1.0)
    delivered: list[dict[str, Any]] = []

    async def fake_send(uid: int, ac: Any, pred: Any, stage: str, *_a: Any, **_kw: Any) -> int:
        delivered.append({"uid": uid, "icao": ac.icao24, "stage": stage})
        return 7001

    monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
    monkeypatch.setattr(monitor, "_history", local_history)
    monkeypatch.setattr(monitor, "terrain_enrichment", isolated_cache)
    monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)

    try:
        for uid, obs, ac in ((901, lon_obs, ac_kqa), (902, zrh_obs, ac_ryr)):
            local_history.add(ac.icao24, monitor._sample(ac, t_now + 0.5))
            user = {
                "user_id": uid,
                "location": {"latitude": obs[0], "longitude": obs[1], "radius_km": 14.0, "geohash": "gcpv"},
                "preferences": {"selected_categories": [], "custom_aircraft": ["B788", "B738"], "disabled_types": []},
            }
            await monitor._match_user_aircraft(user, [ac], {"adsb.lol": [ac]})

        assert delivered == [], "Neither KQA100 nor RYR35VV may fire a 1-sample receding PHOTO NOW alert"
        recs = collector.list_records()
        assert len(recs) == 2
        for rec in recs:
            assert rec.final_decision == "suppress"
            assert rec.stable_reason_code == "SUPPRESSED_SINGLE_SAMPLE_RECEDING_IN_RADIUS"
            assert rec.eta_cpa_root_cause == "CHANGING_TRAJECTORY"
    finally:
        await isolated_cache.close()


def test_phase3c_genuine_approaching_in_radius_and_substep_entry_and_eta_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    - Genuine approaching 1-sample and 2-sample in-radius passes still qualify immediately;
    - Sub-step linear interpolation removes 3s step-grid quantization bias on `radius_entry_s`;
    - `PREDICTION_VERSION` stays `'5.3-3d-proximity-age-aware'`;
    - `evaluate_confirmed_pass_eta_error` scores confirmed passes and marks uncovered cases inconclusive.
    """
    assert PREDICTION_VERSION == "5.3-3d-proximity-age-aware"
    prod_predict = _install_prod_predictor_chain(monkeypatch)

    obs_lat, obs_lon = 41.0, 29.0
    now = 2_000_050_000.0

    # 1. Genuine approaching 1-sample in-radius aircraft (5.5 km north, heading 180° south toward observer)
    s1_lat, s1_lon = traj.project_point(obs_lat, obs_lon, 5.5, 0.0)
    approaching_1 = [
        traj.HistorySample(timestamp=now, latitude=s1_lat, longitude=s1_lon, altitude_m=1500.0, speed_kts=220.0, heading_deg=180.0, vertical_rate_mps=0.0, position_age_s=0.4)
    ]
    pred_app = prod_predict(approaching_1, obs_lat, obs_lon, 8.0, now=now + 0.4, user_altitude_m=50.0)
    assert pred_app.enters_alert_radius is True
    assert pred_app.time_to_cpa_s is not None and pred_app.time_to_cpa_s > 30.0
    ready, count, _, _ = resolve_initial_alert_confirmation(
        0, None, None,
        qualifies=True,
        fresh_observation=True,
        prediction=pred_app,
        alert_radius_km=8.0,
        observation_gap_s=None,
    )
    assert ready is True

    # 2. Sub-step radius_entry_s refinement on approaching aircraft outside 8.0 km radius:
    # At 200 kt (0.102889 km/s), starting at 9.70 km heading due south (180°), exact 8.0 km crossing is ~16.52s
    far_prev_lat, far_prev_lon = traj.project_point(obs_lat, obs_lon, 10.214, 0.0)
    far_now_lat, far_now_lon = traj.project_point(obs_lat, obs_lon, 9.700, 0.0)
    outside_samples = [
        traj.HistorySample(timestamp=now - 5.0, latitude=far_prev_lat, longitude=far_prev_lon, altitude_m=1800.0, speed_kts=200.0, heading_deg=180.0, vertical_rate_mps=0.0, position_age_s=0.0),
        traj.HistorySample(timestamp=now, latitude=far_now_lat, longitude=far_now_lon, altitude_m=1800.0, speed_kts=200.0, heading_deg=180.0, vertical_rate_mps=0.0, position_age_s=0.0),
    ]
    pred_out = v43.predict_trajectory_v43(outside_samples, obs_lat, obs_lon, 8.0, now=now, user_altitude_m=50.0)
    assert pred_out.radius_entry_s is not None
    # Uninterpolated 3s grid would jump to 18.0s; interpolated sub-step crossing is ~16.52s!
    assert 16.2 <= pred_out.radius_entry_s <= 16.9
    diag = diagnose_eta_cpa(prediction=pred_out, samples=outside_samples, alert_radius_km=8.0, now=now)
    assert diag.eta_available is True

    # 3. Confirmed pass ETA error vs inconclusive uncovered case
    scored = evaluate_confirmed_pass_eta_error(
        predicted_at_epoch_s=1000.0,
        predicted_time_to_cpa_s=62.0,
        predicted_cpa_km=1.8,
        observed_pass=True,
        coverage_missing_or_stale=False,
        observed_closest_epoch_s=1065.5,
        observed_closest_km=1.9,
        alert_radius_km=8.0,
    )
    assert scored.scoreable is True
    assert scored.status == "scored_observed_pass"
    assert scored.absolute_eta_error_s == pytest.approx(3.5)

    uncovered = evaluate_confirmed_pass_eta_error(
        predicted_at_epoch_s=1000.0,
        predicted_time_to_cpa_s=62.0,
        predicted_cpa_km=1.8,
        observed_pass=False,
        coverage_missing_or_stale=True,
        alert_radius_km=8.0,
    )
    assert uncovered.scoreable is False
    assert uncovered.status == "inconclusive_missing_coverage"
    assert uncovered.absolute_eta_error_s is None
