"""Regression tests for Plane Alerts v7.8.0 Prediction Lab root-cause fixes:
1. AircraftDataProvider.time_until_ready_s() accurately distinguishes brief _min_interval pacing from circuit-open cooldowns.
2. The Prediction Lab regions never take a turn that the alerts want, and use the alerts' picture where it covers them.
3. The alert loop waits for its turn at a healthy source instead of falling back to old data, across 12 randomized real commercial airports.
"""
from __future__ import annotations

import asyncio
import math
import random
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.aircraft import providers
from app.aircraft.providers import ALERTS, LAB, ADSBFiProvider, ADSBLolProvider, ProviderManager
from app.intelligence.trajectory import TrajectoryHistoryStore
from app.sentinel_network import SentinelRegion, _poll_sentinel_region
from app.worker import lookout as lookout_module
from app.worker import monitor
from app.worker.lookout import Lookout
from app.worker.sky import Sky
from tests.virtual_time import run_virtually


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


def _source(answers):
    async def answer(request: httpx.Request) -> httpx.Response:
        answers.append(str(request.url))
        parts = str(request.url).split("/")
        row = {"hex": "abc123", "flight": "THY1", "lat": float(parts[parts.index("lat") + 1]), "lon": float(parts[parts.index("lon") + 1]), "seen_pos": 1.0, "gs": 300, "track": 90, "alt_baro": 9000, "t": "A321"}
        return httpx.Response(200, json={"now": time.time(), "ac": [row]})

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


def test_prediction_lab_only_gets_turns_the_alerts_do_not_want():
    """While alerts want every turn at adsb.fi, a Prediction Lab region stands in line in vain and gives up."""

    async def scenario():
        source, turns = ADSBFiProvider(), []

        async def alerts():
            while True:
                assert await source.take_turn(ALERTS, 10.0)
                turns.append("alerts")

        busy = asyncio.create_task(alerts())
        await asyncio.sleep(3.0)
        got_one = await source.take_turn(LAB, 5.0)
        busy.cancel()
        await asyncio.sleep(2.0)
        return got_one, len(turns), await source.take_turn(LAB, 5.0)

    got_one, alerts, later = run_virtually(scenario())
    assert not got_one and alerts >= 7
    assert later, "with nobody else in line the turn is free"


def test_prediction_lab_leaves_the_daily_allowance_of_adsb_lol_alone():
    source = ADSBLolProvider()
    assert source.can_request_now(ALERTS) and not source.can_request_now(LAB)
    source.allowance.left = source.allowance.size
    assert source.can_request_now(LAB), "a full store means that nobody else needed it"


@pytest.mark.asyncio
async def test_prediction_lab_uses_the_picture_the_alerts_already_have():
    async def forbidden(**_kwargs):
        raise AssertionError("asked again for a region that is already known")

    plane = SimpleNamespace(icao24="abc123")
    manager = SimpleNamespace(shared_picture=lambda *_a, **_k: [plane], query_providers=forbidden)
    aircraft, provider, _ = await _poll_sentinel_region(SentinelRegion("rome", "Rome", 41.8, 12.2), manager, region_cursors={"rome": 0})
    assert aircraft == [plane] and provider == "shared"


def test_alert_loop_waits_for_its_turn_across_12_random_real_airports(monkeypatch):
    """Across 12 random real airports, a source that is healthy but was asked a moment ago is waited for."""
    airports = _sample_real_airports(count=12, seed=78)
    assert len(airports) == 12

    async def look_at(ap):
        asked = []
        manager = ProviderManager()
        monkeypatch.setattr(providers, "_http_client", _source(asked))
        monkeypatch.setattr(monitor, "_provider_manager", manager)
        monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore())
        monkeypatch.setattr(lookout_module, "remember_passes", lambda *_a: asyncio.sleep(0))
        manager.adsb_fi._last_request_mono = time.monotonic()  # inside the pause between two requests
        manager.adsb_lol.record_failure("HTTP 429", rate_limited=True, retry_after_s=120.0)
        lookout = Lookout(Sky())
        place = {"latitude": float(ap["latitude_deg"]), "longitude": float(ap["longitude_deg"]), "radius_km": 8.0}
        lookout.watch([{"user_id": 1, "location": place, "preferences": {}}])
        lookout.ensure_running()
        await asyncio.sleep(2.0)
        known = list(lookout.sky.known.values())
        await lookout.close()
        assert len(asked) == 1 and "adsb.fi" in asked[0]
        assert [entry.source for entry in known] == ["adsb.fi"], ap["ident"]

    for ap in airports:
        run_virtually(look_at(ap))
