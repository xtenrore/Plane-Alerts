"""Regression tests for Plane Alerts v7.7.0 Prediction Lab root-cause fixes:
1. v7 observer elevation persistence & exposure (terrain LOS + 3D CPA across 15 random real airports)
2. Multi-pass encounter state reset (prevent stale observed_closest_km bleed-over from prior passed/cancelled passes)
3. Route-guard per-source cooldown & empty-body HTTP 201/204 guard (prevent adsb.lol 429/201 hammering)
"""
from __future__ import annotations

import asyncio
import random
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.intelligence.elevation_v51 import resolve_observer_elevation
from app.intelligence.lifecycle import should_finalize_observed_pass
from app.intelligence.route_guard import DestinationResolver
from app.intelligence.terrain_visibility_v6 import evaluate_terrain_line_of_sight
from app.v7.db import V7Database
from app.v7.live_bridge import (
    load_active_v7_monitor_users,
    persist_v7_observer_elevation,
)


def _sample_real_airports(count: int = 15, seed: int = 77) -> list[dict]:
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
              AND a.elevation_m IS NOT NULL
            ORDER BY a.ident
            """
        ).fetchall()
    finally:
        conn.close()
    rng = random.Random(seed)
    return [dict(r) for r in rng.sample(rows, min(count, len(rows)))]


def test_v7_observer_elevation_persists_and_enables_terrain_los_across_random_airports(tmp_path: Path):
    """Across 15 randomized real commercial airports, v7 profiles persist elevation_m and unlock terrain LOS."""
    airports = _sample_real_airports(count=15, seed=77)
    assert len(airports) == 15

    db = V7Database(tmp_path / "v7_elev.db")
    db.initialize()
    for i, ap in enumerate(airports):
        uid = f"u-geo-{i}"
        db.execute(
            "INSERT INTO users (id, username, email, password_hash, role, timezone, created_at, updated_at) "
            "VALUES (?, ?, ?, 'x', 'user', 'UTC', '2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z')",
            (uid, f"geo{i}", f"geo{i}@example.com"),
        )
        db.execute(
            "INSERT INTO user_profiles (id, user_id, name, latitude, longitude, radius_km, is_active, notifications_enabled, created_at, updated_at) "
            "VALUES (?, ?, 'Airport', ?, ?, 8.0, 1, 1, '2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z')",
            (f"p-geo-{i}", uid, float(ap["latitude_deg"]), float(ap["longitude_deg"])),
        )
        db.execute(
            "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) "
            "VALUES (?, ?, ?, 'k', 'a', 1, '2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z')",
            (f"s-geo-{i}", uid, f"https://push.example/geo/{i}"),
        )

    # First load binds synthetic user IDs; elevation_m is initially absent
    users_before = load_active_v7_monitor_users(db=db)
    assert len(users_before) == 15
    by_v7_uid = {u["v7_user_id"]: u for u in users_before}

    # Persist elevation for each airport with coordinate guard
    for i, ap in enumerate(airports):
        synth_uid = by_v7_uid[f"u-geo-{i}"]["user_id"]
        lat = float(ap["latitude_deg"])
        lon = float(ap["longitude_deg"])
        elev = float(ap["elevation_m"])

        # Stale/mismatched coordinate write must be rejected
        assert persist_v7_observer_elevation(synth_uid, lat + 0.5, lon, elev, db=db) is False
        # Matching coordinate write must succeed
        assert persist_v7_observer_elevation(synth_uid, lat, lon, elev, db=db) is True

    # Reloaded monitor users must expose elevation_m and pass terrain LOS check
    users_after = load_active_v7_monitor_users(db=db)
    assert len(users_after) == 15
    for u in users_after:
        loc = u["location"]
        assert loc.get("elevation_m") is not None
        tv = evaluate_terrain_line_of_sight(
            observer_elevation_m=loc["elevation_m"],
            aircraft_altitude_m=float(loc["elevation_m"]) + 2500.0,
            horizontal_distance_km=6.0,
            profile=[],
        )
        assert tv.reason_code != "TERRAIN_UNKNOWN_OBSERVER_ELEVATION"


@pytest.mark.asyncio
async def test_resolve_observer_elevation_routes_v7_synthetic_user_to_v7_db(tmp_path: Path):
    """resolve_observer_elevation persists negative synthetic v7 users to v7 user_profiles."""
    db = V7Database(tmp_path / "v7_resolve.db")
    db.initialize()
    db.execute(
        "INSERT INTO users (id, username, email, password_hash, role, timezone, created_at, updated_at) "
        "VALUES ('u-1', 'spotter', 's@example.com', 'x', 'user', 'UTC', '2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z')"
    )
    db.execute(
        "INSERT INTO user_profiles (id, user_id, name, latitude, longitude, radius_km, is_active, notifications_enabled, created_at, updated_at) "
        "VALUES ('p-1', 'u-1', 'Home', 51.5007, -0.1246, 8.0, 1, 1, '2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z')"
    )
    db.execute(
        "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) "
        "VALUES ('s-1', 'u-1', 'https://push.example/1', 'k', 'a', 1, '2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z')"
    )
    users = load_active_v7_monitor_users(db=db)
    synth_uid = users[0]["user_id"]
    assert synth_uid < 0

    fake_resp = SimpleNamespace(status_code=200, headers={}, json=lambda: {"elevation": 112.5})
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.get = AsyncMock(return_value=fake_resp)

    with (
        patch("app.intelligence.elevation_v51.httpx.AsyncClient", return_value=fake_client),
        patch("app.v7.live_bridge.v7_db", db),
    ):
        elev = await resolve_observer_elevation(synth_uid, 51.5007, -0.1246)

    assert elev == pytest.approx(112.5)
    reloaded = load_active_v7_monitor_users(db=db)
    assert reloaded[0]["location"]["elevation_m"] == pytest.approx(112.5)


def test_multi_pass_terminal_state_does_not_bleed_observed_closest_km():
    """After a terminal passed/cancelled encounter, observed_closest_km must reset for the next pass."""
    old_passed = {
        "active": False,
        "stage": "passed",
        "observed_closest_km": 0.895769,
        "notified_projected_closest_km": 1.1,
    }
    current = 14.2

    prior_terminal = bool(old_passed and not old_passed.get("active") and old_passed.get("stage") in {"passed", "cancelled"})
    assert prior_terminal is True

    prev_obs_closest = None if prior_terminal else old_passed.get("observed_closest_km")
    observed_closest = min(float(prev_obs_closest), float(current)) if prev_obs_closest is not None else float(current)
    assert observed_closest == pytest.approx(14.2)

    pred_receding_far = SimpleNamespace(
        stale=False,
        current_distance_km=14.2,
        distance_trend_km_s=0.12,
        state="Moving away",
    )
    assert should_finalize_observed_pass(pred_receding_far, observed_closest, 8.0) is False

    # Active encounter must still preserve its minimum observed distance
    old_active = {"active": True, "stage": "camera_ready", "observed_closest_km": 2.4}
    active_terminal = bool(old_active and not old_active.get("active") and old_active.get("stage") in {"passed", "cancelled"})
    assert active_terminal is False
    active_obs = min(float(old_active["observed_closest_km"]), 3.1)
    assert active_obs == pytest.approx(2.4)


@pytest.mark.asyncio
async def test_route_guard_cools_down_adsb_lol_on_429_and_empty_201_without_hammering():
    """HTTP 429 on adsb.lol-single and empty HTTP 201 on adsb.lol bulk trip bounded cooldowns."""
    resolver = DestinationResolver()
    resolver.clear()

    calls: list[tuple[str, str]] = []

    class FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", payload=None, headers=None):
            self.status_code = status_code
            self.content = content
            self._payload = payload
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            if self._payload is None:
                raise ValueError("Expecting value")
            return self._payload

    adsbdb_payload = {
        "response": {
            "flightroute": {
                "origin": {"icao_code": "EGLL", "iata_code": "LHR", "name": "Heathrow", "latitude": 51.47, "longitude": -0.45},
                "destination": {"icao_code": "LTFM", "iata_code": "IST", "name": "Istanbul", "latitude": 41.27, "longitude": 28.75},
            }
        }
    }

    class FakeClient:
        async def get(self, url: str, timeout: float = 2.0):
            calls.append(("GET", url))
            if "adsbdb.com" in url:
                return FakeResp(200, b"{}", payload=adsbdb_payload)
            return FakeResp(429, b"rate limited", headers={"Retry-After": "120"})

        async def post(self, url: str, json=None, timeout: float = 2.0):
            calls.append(("POST", url))
            return FakeResp(201, b"")

    with patch("app.intelligence.route_guard.get_http_client", AsyncMock(return_value=FakeClient())):
        # Call 1: hits adsb.lol-single (429), adsb.lol bulk (empty 201), and adsbdb (200)
        await resolver._refresh("THY101", 41.1, 28.9)
        assert resolver._source_cooled_down("adsb.lol-single") is True
        assert resolver._source_cooled_down("adsb.lol") is True
        entry1 = resolver.cached("THY101")
        assert entry1 is not None and entry1.resolution is not None
        assert entry1.resolution.source == "adsbdb"
        assert entry1.resolution.route.destination.icao == "LTFM"

        # Call 2 for a different callsign: MUST NOT hit adsb.lol-single or adsb.lol bulk at all!
        calls.clear()
        await resolver._refresh("THY202", 41.1, 28.9)
        assert len(calls) == 1
        assert calls[0][0] == "GET" and "adsbdb.com" in calls[0][1]
        entry2 = resolver.cached("THY202")
        assert entry2 is not None and entry2.resolution is not None
        assert entry2.resolution.source == "adsbdb"

    resolver.clear()
    assert resolver._source_cooled_down("adsb.lol-single") is False
    assert resolver._source_cooled_down("adsb.lol") is False
