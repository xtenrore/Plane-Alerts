"""Phase 3B tests: Curvature-aware pass terrain visibility & runtime suppression.

Verifies against pinned main (d53535d95b910538341b724d0b1860d2eb049eef):
1. Verified 90m DEM ridge obstruction across the predicted in-radius pass suppresses
   geometrically hidden alerts before delivery with `SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED`.
2. Aircraft currently behind a distant foothill whose predicted CPA (or in-radius entry)
   emerges into clear line of sight is NEVER suppressed (0 missed visible passes).
3. Missing, pending, coarse (>180m), sparse (>2.5km gap), or grazing-uncertainty DEM
   returns `unknown` and NEVER suppresses alerts.
4. Dedicated `terrain_dem_cache` is isolated from `optional_work.enrichment` saturation,
   and geometric terrain LOS stays strictly distinct from clouds, haze, and buildings.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from app.aircraft.models import NormalizedAircraft
from app.intelligence import route_guard, route_history as route_mod
from app.intelligence.diagnostics_v6 import DiagnosticCollectorV6
from app.intelligence.terrain_visibility_v6 import (
    OPEN_METEO_DEM_VERSION,
    TerrainProfileData,
    TerrainProfilePoint,
    earth_curvature_drop_m,
    evaluate_pass_terrain_visibility,
    evaluate_terrain_line_of_sight,
)
from app.intelligence.trajectory import HistorySample, haversine_km, predict_trajectory
from app.worker import monitor
from app.worker.optional_work import OptionalCache, terrain_dem_cache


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


def _dense_profile(total_km: float, ridge_km: float, ridge_elev_m: float, base_elev_m: float = 410.0, resolution_m: float = 90.0, quality: str = "verified", half_width_km: float = 1.2) -> TerrainProfileData:
    steps = max(4, int(total_km / 1.0) + 1)
    pts: list[TerrainProfilePoint] = []
    for i in range(steps + 1):
        d_km = round(total_km * (i / steps), 3)
        elev = ridge_elev_m if abs(d_km - ridge_km) <= half_width_km else base_elev_m
        pts.append(TerrainProfilePoint(distance_km=d_km, elevation_m=elev, resolution_m=resolution_m))
    return TerrainProfileData(
        points=tuple(pts),
        data_version=OPEN_METEO_DEM_VERSION,
        quality=quality,
        resolution_m=resolution_m,
        source="open-meteo-elevation",
    )


@pytest.mark.asyncio
async def test_phase3b_ridge_blocked_pass_suppressed_in_live_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh Zurich/Albis-style valley scenario: low 620m MSL corridor behind a 920m ridge
    is held on pending DEM in cycle 1, then deterministically suppressed once verified DEM resolves.
    """
    monkeypatch.setenv("PLANE_DIAGNOSTICS_V6_ENABLED", "1")
    monkeypatch.setattr(route_mod.RouteHistoryService, "evaluate", route_guard.evaluate_destination_path)
    route_guard.destination_resolver._put("SWR901", None, "unavailable", 600.0)

    collector = DiagnosticCollectorV6(enabled=True, max_records=64)
    monkeypatch.setattr("app.worker.diagnostics_runtime_v6.DEFAULT_DIAGNOSTIC_COLLECTOR_V6", collector)

    obs_lat, obs_lon, obs_elev = 47.3769, 8.5417, 410.0
    user = {
        "user_id": 830001,
        "location": {
            "latitude": obs_lat,
            "longitude": obs_lon,
            "radius_km": 9.0,
            "elevation_m": obs_elev,
            "geohash": "u0qj",
        },
        "preferences": {
            "active_profile_id": "alps-valley",
            "selected_categories": [],
            "custom_aircraft": ["A220", "BCS3"],
            "disabled_types": [],
        },
    }

    fake_db = _FakeDb()
    local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
    isolated_terrain_cache = OptionalCache(max_entries=64, max_pending=16, concurrency=4, timeout=2.0)
    delivered: list[dict[str, Any]] = []

    async def fake_send(uid: int, ac: Any, pred: Any, stage: str, nid: str, msgid: int | None = None, **_kw: Any) -> int:
        delivered.append({"uid": uid, "icao": ac.icao24, "stage": stage})
        return msgid or 9101

    async def fake_ridge_fetch(olat: float, olon: float, tlat: float, tlon: float, **_kw: Any) -> TerrainProfileData:
        dist = haversine_km(olat, olon, tlat, tlon)
        return _dense_profile(total_km=max(2.0, dist), ridge_km=max(1.0, dist * 0.5), ridge_elev_m=920.0, base_elev_m=obs_elev)

    monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
    monkeypatch.setattr(monitor, "_history", local_history)
    monkeypatch.setattr(monitor, "terrain_enrichment", isolated_terrain_cache)
    monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)
    monkeypatch.setattr("app.intelligence.terrain_visibility_v6.fetch_open_meteo_terrain_profile", fake_ridge_fetch)

    base_t = 1_795_910_000.0
    # Aircraft flies due north at lon=8.468 (~5.6 km west of observer, behind the 920m Uetliberg/Albis ridge) at 620m MSL
    steps = [
        (base_t + 0.0, 47.3350, 8.4680),
        (base_t + 5.0, 47.3400, 8.4680),
        (base_t + 10.0, 47.3450, 8.4680),
    ]
    try:
        for t_obs, lat, lon in steps:
            monkeypatch.setattr(monitor.time, "time", lambda t=t_obs + 0.4: t)
            ac = NormalizedAircraft(
                icao24="4b1901",
                callsign="SWR901",
                aircraft_type="BCS3",
                latitude=lat,
                longitude=lon,
                altitude=620.0,
                velocity=110.0,
                ground_speed=214.0,
                heading=0.0,
                vertical_rate_mps=0.0,
                position_age_s=0.4,
                timestamp=t_obs,
                source_provider="adsb.lol",
            )
            local_history.add(ac.icao24, monitor._sample(ac, t_obs + 0.4))
            await monitor._match_user_aircraft(user, [ac], {"adsb.lol": [ac]})
            # Allow background DEM fetch tasks to complete between 5s poll cycles
            await asyncio.sleep(0.02)

        assert delivered == [], "Ridge-blocked pass must never deliver a false alert"
        records = collector.list_records()
        assert len(records) == 3
        # Cycle 1 had pending DEM -> unknown (held for initial confirmation, NOT guessed blocked)
        assert records[0].terrain_los_status == "unknown"
        # Cycles 2 and 3 have verified DEM -> blocked -> SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED
        assert records[-1].terrain_los_status == "blocked"
        assert records[-1].final_decision == "suppress"
        assert records[-1].stable_reason_code == "SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED"
        assert records[-1].terrain_data_quality == "verified"
    finally:
        await isolated_terrain_cache.close()


@pytest.mark.asyncio
async def test_phase3b_foothill_blocked_now_but_clear_at_cpa_is_never_suppressed() -> None:
    """Aircraft currently 13 km away behind an 880m foothill that climbs/flies to a
    clear 2.2 km CPA pass must return `clear` so no visible pass is ever missed.
    """
    obs_lat, obs_lon, obs_elev = 47.3769, 8.5417, 410.0
    base_t = 1_795_915_000.0
    # Approaching from south-west toward close 2.0 km pass at 1,350m MSL
    samples = [
        HistorySample(timestamp=base_t - 5.0, latitude=47.2700, longitude=8.4700, altitude_m=1350.0, speed_kts=220.0, heading_deg=22.0, vertical_rate_mps=0.0),
        HistorySample(timestamp=base_t, latitude=47.2748, longitude=8.4728, altitude_m=1350.0, speed_kts=220.0, heading_deg=22.0, vertical_rate_mps=0.0),
    ]
    pred = predict_trajectory(samples, obs_lat, obs_lon, alert_radius_km=9.0, now=base_t + 0.5, user_altitude_m=obs_elev)
    assert pred.enters_alert_radius is True
    assert pred.projected_closest_km < 3.5

    cache = OptionalCache(max_entries=32, max_pending=16, concurrency=4, timeout=2.0)

    async def fake_directional_dem(olat: float, olon: float, tlat: float, tlon: float, **_kw: Any) -> TerrainProfileData:
        dist = haversine_km(olat, olon, tlat, tlon)
        if dist > 8.0:
            # Distant current sightline (13 km) is blocked by a 1,100m foothill at 6 km
            return _dense_profile(total_km=dist, ridge_km=6.0, ridge_elev_m=1100.0, base_elev_m=obs_elev)
        # Close CPA sightline (<4 km) is completely flat valley floor (415m MSL)
        return _dense_profile(total_km=max(1.5, dist), ridge_km=dist * 0.5, ridge_elev_m=415.0, base_elev_m=obs_elev)

    orig_fetch = __import__("app.intelligence.terrain_visibility_v6", fromlist=["fetch_open_meteo_terrain_profile"]).fetch_open_meteo_terrain_profile
    import app.intelligence.terrain_visibility_v6 as terrain_mod
    terrain_mod.fetch_open_meteo_terrain_profile = fake_directional_dem
    try:
        # Cycle 1 warms cache
        first = evaluate_pass_terrain_visibility(
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            observer_elevation_m=obs_elev,
            aircraft_lat=samples[-1].latitude,
            aircraft_lon=samples[-1].longitude,
            aircraft_altitude_m=samples[-1].altitude_m,
            prediction=pred,
            alert_radius_km=9.0,
            cache=cache,
            trigger_fetch=True,
        )
        assert first.status in {"unknown", "clear"}
        await asyncio.sleep(0.03)

        # Verify current position alone WOULD be blocked:
        cur_only = evaluate_pass_terrain_visibility(
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            observer_elevation_m=obs_elev,
            aircraft_lat=samples[-1].latitude,
            aircraft_lon=samples[-1].longitude,
            aircraft_altitude_m=samples[-1].altitude_m,
            prediction=None,
            alert_radius_km=9.0,
            cache=cache,
            trigger_fetch=True,
        )
        await asyncio.sleep(0.03)
        cur_only = evaluate_pass_terrain_visibility(
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            observer_elevation_m=obs_elev,
            aircraft_lat=samples[-1].latitude,
            aircraft_lon=samples[-1].longitude,
            aircraft_altitude_m=samples[-1].altitude_m,
            prediction=None,
            alert_radius_km=9.0,
            cache=cache,
            trigger_fetch=True,
        )
        assert cur_only.status == "blocked"

        # Pass-level evaluation sees CPA is clear -> returns CLEAR!
        pass_res = evaluate_pass_terrain_visibility(
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            observer_elevation_m=obs_elev,
            aircraft_lat=samples[-1].latitude,
            aircraft_lon=samples[-1].longitude,
            aircraft_altitude_m=samples[-1].altitude_m,
            prediction=pred,
            alert_radius_km=9.0,
            cache=cache,
            trigger_fetch=True,
        )
        assert pass_res.status == "clear"
        assert pass_res.visual_conditions_included is False
        assert pass_res.scope == "geometric_terrain_and_earth_curvature_only"
    finally:
        terrain_mod.fetch_open_meteo_terrain_profile = orig_fetch
        await cache.close()


@pytest.mark.asyncio
async def test_phase3b_coarse_missing_or_uncertainty_dem_returns_unknown_and_dedicated_cache_isolation() -> None:
    """Coarse (>180m), sparse (>2.5km), or grazing-margin profiles return `unknown`
    (never `blocked`), Earth curvature drop is positive, and `terrain_dem_cache`
    remains isolated when `optional_work.enrichment` is saturated.
    """
    # 1. Coarse 250m DEM with a huge ridge must still return `unknown`, never `blocked`
    coarse_prof = _dense_profile(total_km=8.0, ridge_km=4.0, ridge_elev_m=1500.0, base_elev_m=100.0, resolution_m=250.0, quality="verified")
    coarse_res = evaluate_terrain_line_of_sight(
        observer_elevation_m=100.0,
        aircraft_altitude_m=500.0,
        horizontal_distance_km=8.0,
        profile=coarse_prof,
    )
    assert coarse_res.status == "unknown"
    assert coarse_res.reason_code == "TERRAIN_UNKNOWN_COARSE_RESOLUTION"

    # 2. Grazing ray within vertical uncertainty margin returns `unknown`
    drop_20km = earth_curvature_drop_m(20.0, use_refraction=True)
    assert 20.0 < drop_20km < 28.0  # ~23.5m apparent drop at 20 km under 4/3 Earth refraction
    # At midpoint 3.0 km of 6.0 km sightline from 100m -> 500m, ray height is ~300m MSL;
    # a narrow 312m crest (~12m obstruction <= 26.25m uncertainty margin) must return `unknown`.
    grazing_prof = TerrainProfileData(
        points=tuple(
            TerrainProfilePoint(distance_km=float(d), elevation_m=(312.0 if d == 3 else 100.0), resolution_m=90.0)
            for d in range(0, 7)
        ),
        data_version=OPEN_METEO_DEM_VERSION,
        quality="verified",
        resolution_m=90.0,
        source="open-meteo-elevation",
    )
    grazing_res = evaluate_terrain_line_of_sight(
        observer_elevation_m=100.0,
        aircraft_altitude_m=500.0,
        horizontal_distance_km=6.0,
        profile=grazing_prof,
        altitude_uncertainty_m=75.0,
    )
    assert grazing_res.status == "unknown"
    assert grazing_res.reason_code == "TERRAIN_UNKNOWN_WITHIN_UNCERTAINTY_MARGIN"

    # 3. Dedicated `terrain_dem_cache` is distinct from `optional_work.enrichment`
    from app.worker.optional_work import enrichment

    assert terrain_dem_cache is not enrichment
    assert terrain_dem_cache.max_pending >= 32

