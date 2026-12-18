"""Regression tests for Plane Alerts v7.8.0 Prediction Lab root-cause fixes:
1. AircraftDataProvider.time_until_ready_s() accurately distinguishes brief _min_interval pacing from circuit-open cooldowns.
2. Sentinel Network deprioritizes providers pinned as sticky by live v35 user regions and re-checks can_request_now() before each query.
3. v35 SharedRegionPoller briefly awaits a healthy provider's remaining _min_interval (<= 2.1s) instead of immediately dropping out to stale continuity data across 12 randomized real commercial airports.
"""
from __future__ import annotations

import math
import random
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.aircraft.providers import ADSBFiProvider, ADSBLolProvider
from app.sentinel_network import (
    SentinelRegion,
    _poll_sentinel_region,
    _region_provider_candidates,
)
from app.worker.v35 import SharedPollRegion, SharedRegionPoller


def _sample_real_airports(count: int = 12, seed: int = 78) -> list[dict]:
    db_path = Path(__file__).resolve().parents[1] / "data" / "aviation" / "compiled" / "global_airports.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT a.ident, a.name, a.continent, a.latitude_deg, a.longitude_deg, a.elevation_m
            FROM airports a
            JOIN runways r ON r.airport_ident = a.ident
            WHERE a.airport_type IN ('large_airport', 'medium_airport')
              AND a.scheduled_service = 1
              AND r.closed = 0 AND r.length_m >= 1800
            ORDER BY a.ident
            """
        ).fetchall()
    finally:
        conn.close()
    rng = random.Random(seed)
    return [dict(r) for r in rng.sample(rows, min(count, len(rows)))]


def test_provider_time_until_ready_distinguishes_min_interval_vs_circuit_open():
    p = ADSBFiProvider()
    assert p.time_until_ready_s() == 0.0

    # Inside polite _min_interval (2.0s)
    p._record_request_started()
    wait_s = p.time_until_ready_s()
    assert 0.0 < wait_s <= 2.05

    # Circuit-open must return inf so callers never sleep on a dead provider
    p.record_failure("HTTP 403", auth_rejected=True)
    assert math.isinf(p.time_until_ready_s())


def test_sentinel_deprioritizes_live_v35_sticky_provider():
    p_lol = ADSBLolProvider()
    p_fi = ADSBFiProvider()
    fake_manager = SimpleNamespace(
        _provider_by_name={"adsb.lol": p_lol, "adsb.fi": p_fi}
    )
    cursors: dict[str, int] = {"frankfurt": 1}  # would normally pick adsb.fi first
    with patch("app.sentinel_network._live_sticky_public_providers", return_value={"adsb.fi"}):
        ordered = _region_provider_candidates("frankfurt", fake_manager, region_cursors=cursors)
    assert ordered[0] != "adsb.fi"
    assert "adsb.fi" in ordered


@pytest.mark.asyncio
async def test_sentinel_rechecks_can_request_now_before_querying_each_candidate():
    """If live v35 consumes adsb.fi while sentinel is awaiting adsb.lol, sentinel skips adsb.fi instead of triggering adsb_no_provider_available."""
    p_lol = ADSBLolProvider()
    p_fi = ADSBFiProvider()
    queried: list[str] = []

    async def fake_query_providers(*, latitude, longitude, radius_nm, provider_names):
        name = provider_names[0]
        queried.append(name)
        if name == "adsb.lol":
            # Simulate concurrent live v35 poll consuming adsb.fi right now
            p_fi._record_request_started()
            return [], {"adsb.lol": []}
        return [], {name: []}

    p_air = ADSBFiProvider()
    p_air.record_failure("HTTP 403", auth_rejected=True)
    p_one = ADSBFiProvider()
    p_one.record_failure("HTTP 403", auth_rejected=True)
    fake_manager = SimpleNamespace(
        _provider_by_name={"adsb.lol": p_lol, "adsb.fi": p_fi, "airplanes.live": p_air, "adsb.one": p_one},
        query_providers=fake_query_providers,
    )
    region = SentinelRegion("rome", "Rome", 41.8, 12.2)
    with patch("app.sentinel_network._live_sticky_public_providers", return_value=set()):
        await _poll_sentinel_region(region, fake_manager, region_cursors={"rome": 0})
    assert queried == ["adsb.lol"]
    assert "adsb.fi" not in queried


@pytest.mark.asyncio
async def test_v35_poller_awaits_brief_min_interval_across_12_random_real_airports():
    """Across 12 random real airports, v35 waits briefly for a healthy provider inside _min_interval instead of falling back to continuity."""
    airports = _sample_real_airports(count=12, seed=78)
    assert len(airports) == 12

    for ap in airports:
        poller = SharedRegionPoller()
        p_fi = ADSBFiProvider()
        p_fi._min_interval = 0.05
        p_fi._last_request_mono = time.monotonic()  # inside 50ms _min_interval

        p_lol = ADSBLolProvider()
        p_lol.record_failure("HTTP 429", rate_limited=True, retry_after_s=120.0)
        p_air = ADSBFiProvider()
        p_air.record_failure("HTTP 403", auth_rejected=True)
        p_one = ADSBFiProvider()
        p_one.record_failure("HTTP 403", auth_rejected=True)
        p_os = ADSBFiProvider()
        p_os.record_failure("HTTP 403", auth_rejected=True)

        fake_ac = [SimpleNamespace(icao24="abc123", latitude=ap["latitude_deg"], longitude=ap["longitude_deg"], position_age_s=1.0)]

        async def fake_query_providers(*, latitude, longitude, radius_nm, provider_names):
            return fake_ac, {provider_names[0]: fake_ac}

        fake_mgr = SimpleNamespace(
            _provider_by_name={
                "adsb.lol": p_lol,
                "adsb.fi": p_fi,
                "airplanes.live": p_air,
                "adsb.one": p_one,
            },
            opensky=p_os,
            query_providers=fake_query_providers,
        )
        region = SharedPollRegion(
            key=f"shared-{ap['ident']}",
            users=[{"user_id": 1, "location": {"latitude": float(ap["latitude_deg"]), "longitude": float(ap["longitude_deg"]), "radius_km": 8.0}}],
            latitude=float(ap["latitude_deg"]),
            longitude=float(ap["longitude_deg"]),
            radius_nm=60,
        )
        with patch("app.worker.v35.monitor._provider_manager", fake_mgr):
            res = await poller.poll(region, cycle_number=0, stagger_new_regions=False)

        assert res.fresh is True
        assert res.provider_name == "adsb.fi"
        assert res.provider_queries == 1
        assert len(res.aircraft) == 1
