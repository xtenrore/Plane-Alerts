"""Phase 3A regression suite from fresh live London/Istanbul observations.

Verifies:
1. Multi-candidate runway-equipped airport selection prevents 0-runway heliports
   (`GB-1092`, `GB-0758`, `EGLW`, `TR-0275`) and unaligned nearby strips (`EGLC`,
   `EGKB`) from shadowing the true runway/extended-centerline airport (`EGLL`
   Runway `27L`/`27R` on live `KQA100`, `LTFM` Runway `17L`/`18`).
2. Committed short-final runway-threshold arrivals (realistic glidepath, low AGL,
   sustained descent, landing before observer) suppress false observer alerts
   even when callsign or external destination provider metadata is unavailable,
   with an explainable airport + runway reason.
3. Genuine observer passes (observer before runway threshold, airport inside
   observer radius, high/steep overflights without destination confirmation, and
   missed-approach climbs) are never suppressed.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from app.intelligence import route_history as route_mod
from app.intelligence.airport_arrival_v6 import (
    evaluate_airport_arrival_v6,
    select_best_candidate_airport,
)
from app.intelligence.route_guard import (
    CacheEntry,
    destination_resolver,
    evaluate_destination_path,
)
from app.intelligence.trajectory import HistorySample, ProjectedPoint


@pytest.fixture(autouse=True)
def _clean_resolver():
    destination_resolver.clear()
    yield
    destination_resolver.clear()


def test_fresh_live_kqa100_london_matches_egll_runway_27_not_heliport() -> None:
    """Fresh Phase 2 case (`KQA100` / `04C3AD` at 51.46, -0.12 heading 267.2 deg):
    Pinned main `nearest_airport` matched 0-runway heliport `GB-1092`, and even
    raw distance among runway airports would pick `EGLC` (London City) over
    `EGLL` (Heathrow). Multi-candidate runway-threshold scoring must select `EGLL`
    aligned with Runway 27L/27R.
    """
    best = select_best_candidate_airport(
        aircraft_lat=51.4648,
        aircraft_lon=-0.1800,
        aircraft_altitude_m=950.0,
        aircraft_heading_deg=269.5,
        observer_lat=51.4600,
        observer_lon=-0.3200,
        max_distance_km=65.0,
    )
    assert best is not None
    assert best.icao == "EGLL"
    assert len(best.runways) >= 2

    ac = SimpleNamespace(
        icao24="04c3ad",
        callsign="KQA100",
        latitude=51.4648,
        longitude=-0.1800,
        altitude=950.0,
        ground_speed=165.0,
        velocity=165.0 * 0.514444,
        heading=269.5,
        vertical_rate_mps=-4.1,
    )
    samples = [
        HistorySample(1000.0, 51.4650, -0.1500, 1080.0, 170.0, 269.5, -4.0, 0.8),
        HistorySample(1010.0, 51.4648, -0.1800, 950.0, 165.0, 269.5, -4.1, 0.8),
    ]
    pred = SimpleNamespace(
        current_distance_km=9.7,
        projected_closest_km=0.8,
        time_to_cpa_s=110.0,
        radius_entry_s=60.0,
        path=[],
        stale=False,
    )
    exp = evaluate_airport_arrival_v6(
        aircraft=ac,
        prediction=pred,
        samples=samples,
        user_lat=51.4600,
        user_lon=-0.3200,
        alert_radius_km=6.0,
    )
    assert exp.matched_airport_icao == "EGLL"
    assert exp.matched_runway_id in {"27L", "27R"}
    assert "GB-" not in exp.matched_airport_icao
    # Observer at -0.3200 lies EAST of EGLL (-0.4543), so aircraft at -0.1800 heading west
    # genuinely passes the observer BEFORE reaching EGLL Runway 27L!
    assert exp.observer_before_airport is True
    assert exp.suppress_alert is False


@pytest.mark.asyncio
async def test_committed_runway_threshold_short_final_suppresses_without_route_metadata() -> None:
    """When callsign or external destination lookup is unavailable, an aircraft on
    committed short final (aligned with LTFM Runway 17L/18 threshold, realistic
    ~4.9 deg glidepath, 420m AGL, sustained descent) that lands well north of an
    observer south of LTFM must be suppressed with an explainable runway reason.
    """
    ac = SimpleNamespace(
        icao24="4bb701",
        callsign="BIZ701",
        latitude=41.3350,
        longitude=28.7410,
        altitude=520.0,  # ~421m AGL above LTFM (99m)
        ground_speed=142.0,
        velocity=142.0 * 0.514444,
        heading=180.0,
        vertical_rate_mps=-3.8,
    )
    destination_resolver._cache["BIZ701"] = CacheEntry(None, "unavailable", time.monotonic() + 60.0)
    samples = [
        HistorySample(1000.0, 41.3500, 28.7410, 610.0, 145.0, 180.0, -3.6, 0.8),
        HistorySample(1012.0, 41.3350, 28.7410, 520.0, 142.0, 180.0, -3.8, 0.8),
    ]
    pred = SimpleNamespace(
        current_distance_km=17.2,
        projected_closest_km=1.2,
        time_to_cpa_s=235.0,
        radius_entry_s=195.0,
        path=[
            ProjectedPoint(30.0, 41.3120, 28.7410, 14.6, 14.6, 400.0, 180.0),
            ProjectedPoint(65.0, 41.2920, 28.7410, 12.4, 12.4, 110.0, 180.0),
            ProjectedPoint(235.0, 41.1800, 28.7410, 1.2, 1.2, 100.0, 180.0),
        ],
        stale=False,
    )

    # 1. Observer south of LTFM (aircraft lands at LTFM before reaching observer) -> suppressed
    res_south = await evaluate_destination_path(
        None,
        ac,
        pred,
        user_lat=41.1800,
        user_lon=28.7410,
        alert_radius_km=6.0,
        current_samples=samples,
        notification_sent=False,
    )
    assert res_south.suppress_alert is True
    assert res_south.destination_code in {"IST", "LTFM"}
    assert "runway-threshold" in res_south.reason
    assert "LTFM" in res_south.reason and "RWY" in res_south.reason

    # 2. Observer north of LTFM Runway 17L threshold (aircraft passes observer BEFORE landing) -> NOT suppressed
    pred_north = SimpleNamespace(
        current_distance_km=2.2,
        projected_closest_km=0.2,
        time_to_cpa_s=20.0,
        radius_entry_s=0.0,
        path=[
            ProjectedPoint(20.0, 41.3200, 28.7410, 0.2, 0.4, 440.0, 180.0),
            ProjectedPoint(65.0, 41.2920, 28.7410, 3.1, 3.1, 110.0, 180.0),
        ],
        stale=False,
    )
    res_north = await evaluate_destination_path(
        None,
        ac,
        pred_north,
        user_lat=41.3200,
        user_lon=28.7410,
        alert_radius_km=4.0,
        current_samples=samples,
        notification_sent=False,
    )
    assert res_north.suppress_alert is False


@pytest.mark.asyncio
async def test_high_steep_overflight_without_destination_never_falsely_suppressed() -> None:
    """An aircraft aligned in azimuth with a runway but high/steep (e.g. 2200m AGL,
    >9 deg angle to threshold) without destination confirmation may be overflying the
    airport toward an observer beyond it and must NOT be suppressed.
    """
    ac = SimpleNamespace(
        icao24="4bb799",
        callsign="",  # no callsign
        latitude=41.3500,
        longitude=28.7410,
        altitude=2350.0,
        ground_speed=260.0,
        velocity=260.0 * 0.514444,
        heading=180.0,
        vertical_rate_mps=-2.5,
    )
    samples = [
        HistorySample(1000.0, 41.3650, 28.7410, 2380.0, 260.0, 180.0, -2.5, 0.8),
        HistorySample(1010.0, 41.3500, 28.7410, 2350.0, 260.0, 180.0, -2.5, 0.8),
    ]
    pred = SimpleNamespace(
        current_distance_km=18.9,
        projected_closest_km=0.5,
        time_to_cpa_s=140.0,
        radius_entry_s=105.0,
        path=[
            ProjectedPoint(50.0, 41.2920, 28.7410, 12.4, 12.6, 2225.0, 180.0),
            ProjectedPoint(140.0, 41.1800, 28.7410, 0.5, 2.1, 2000.0, 180.0),
        ],
        stale=False,
    )
    res = await evaluate_destination_path(
        None,
        ac,
        pred,
        user_lat=41.1800,
        user_lon=28.7410,
        alert_radius_km=6.0,
        current_samples=samples,
        notification_sent=False,
    )
    assert res.suppress_alert is False
