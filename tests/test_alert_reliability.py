"""Short gaps in the flight data must not make aircraft vanish."""
from __future__ import annotations

import time

import httpx
import pytest

from app.aircraft import api_keys, providers
from app.aircraft.models import NormalizedAircraft
from app.intelligence.trajectory import TrajectoryHistoryStore
from app.worker import monitor
from app.worker.scale_v53 import build_user_spatial_index
from app.worker.sky import KEEP_S, Sky, moved_forward

HOME = {"user_id": 1, "location": {"latitude": 41.0, "longitude": 29.0, "radius_km": 15.0}, "preferences": {}}


def test_short_primary_feed_gap_reuses_recent_aircraft(monkeypatch):
    monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore())
    sky, index, now = Sky(), build_user_spatial_index([HOME]), 1_800_000_000.0
    aircraft = NormalizedAircraft(
        icao24="4bb123", callsign="THY1017", latitude=41.05, longitude=29.02, altitude=3500.0, velocity=205.0, heading=180.0,
        timestamp=now - 1.0, aircraft_type="UNKNOWN", source="adsb.fi",
    )
    assert sky.take([aircraft], now, index)
    sky.take([], now + 10.0, index)  # the next answer does not have it
    sky.prune(now + 10.0)
    recovered = moved_forward(sky.known["4bb123"].aircraft, now + 10.0)
    assert recovered.position_age_s == pytest.approx(11.0)
    assert recovered.latitude < 41.05 - 0.015, "it has flown on in the meantime"

    sky.prune(now + KEEP_S)
    assert "4bb123" not in sky.known, "but not for ever"


@pytest.mark.asyncio
async def test_blank_primary_cycle_uses_opensky_hedge(monkeypatch):
    """A page still gets a picture when every public source is out of order and an OpenSky account is configured."""
    asked = []

    async def answer(request):
        asked.append(request.url.host)
        if request.url.host == "opensky-network.org":
            state = ["4bb123", "THY1017 ", "Turkey", int(time.time()), int(time.time()), 29.02, 41.05, 3500.0, False, 205.0, 180.0, 0.0, None, 3500.0, None, False, 0]
            return httpx.Response(200, json={"time": int(time.time()), "states": [state]})
        return httpx.Response(503)

    keys = api_keys.OpenSkyKeyManager()
    keys._keys = [api_keys.OpenSkyKey("id", "x", "slot", access_token="token", token_expires_at=time.monotonic() + 3000.0)]
    keys._keys[0].last_reset_day = time.gmtime().tm_yday
    monkeypatch.setattr(providers, "opensky_key_manager", keys)
    monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))

    aircraft, by_provider = await providers.ProviderManager().query_providers(41.0, 29.0, 80, None)

    assert [item.icao24 for item in aircraft] == ["4bb123"]
    assert list(by_provider) == ["opensky"]
    assert asked[-1] == "opensky-network.org"
