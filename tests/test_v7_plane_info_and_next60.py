"""Regression tests for Plane Alerts v7.7.0 Push Deep-Links, Next60 API & Plane Info Drawer API."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.bot.flight_links import adsb_fi_url, adsb_lol_url, flightradar24_url
from app.v7.db import V7Database, utc_now_iso
from app.v7.live_bridge import (
    _dispatched_icao_cooldown,
    _dispatched_push_keys,
    _recorded_pass_keys,
    dispatch_v7_approach_notification,
    load_active_v7_monitor_users,
    v7_synthetic_user_id,
)


def test_external_flight_tracker_links():
    assert flightradar24_url(callsign="THY354", icao24="4bb0e6") == "https://www.flightradar24.com/THY354"
    assert flightradar24_url(registration="TC-JRA", icao24="4bb0e6") == "https://www.flightradar24.com/data/aircraft/TC-JRA"
    assert adsb_fi_url(callsign="THY354", icao24="4bb0e6") == "https://globe.adsb.fi/?icao=4bb0e6"
    assert adsb_lol_url(callsign="THY354", icao24="4bb0e6") == "https://globe.adsb.lol/?icao=4bb0e6"
    assert adsb_lol_url(callsign="THY354") == "https://globe.adsb.lol/?find_callsign=THY354"


@pytest.mark.asyncio
async def test_push_notification_contains_plane_info_deep_link(tmp_path: Path):
    """Web Push alerts must carry a deep-link URL to /app?plane=1&pass_id=...&icao=...&callsign=..."""
    db = V7Database(tmp_path / "v7_deeplink.db")
    db.initialize()
    now = utc_now_iso()
    uid = "u_deeplink_001"
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO users (
                id, email, username, display_name, password_hash, role,
                is_verified, is_suspended, timezone, created_at, updated_at
            ) VALUES (?, 'spotter@example.com', 'spotter77', 'Spotter 77', 'hash', 'owner', 1, 0, 'UTC', ?, ?)
            """,
            (uid, now, now),
        )
        conn.execute(
            """
            INSERT INTO push_subscriptions (
                id, user_id, device_label, platform, browser, endpoint, p256dh, auth,
                is_active, fail_count, last_error, created_at, updated_at
            ) VALUES ('sub1', ?, 'iPhone', 'ios_pwa', 'Safari', 'https://push.example/sub1', 'p256', 'auth', 1, 0, '', ?, ?)
            """,
            (uid, now, now),
        )
        conn.execute(
            """
            INSERT INTO user_profiles (
                id, user_id, name, is_active, latitude, longitude, radius_km,
                filter_json, rules_json, notifications_enabled, created_at, updated_at
            ) VALUES ('prof1', ?, 'Home', 1, 41.05, 28.95, 15.0, '{"selected_categories":["All Aircraft"]}', '{}', 1, ?, ?)
            """,
            (uid, now, now),
        )

    _recorded_pass_keys.clear()
    _dispatched_push_keys.clear()
    _dispatched_icao_cooldown.clear()
    load_active_v7_monitor_users(db=db)
    synth_uid = v7_synthetic_user_id(uid)

    aircraft = SimpleNamespace(
        icao24="4bb0e6",
        callsign="THY354",
        aircraft_type="A359",
        registration="TC-LGA",
        operator="Turkish Airlines",
        altitude=3048.0,
        ground_speed=320.0,
    )
    pred = SimpleNamespace(
        projected_closest_km=2.4,
        time_to_cpa_s=95.0,
        state="Approaching",
        confidence="High",
    )

    captured_payloads = []

    async def fake_dispatch(user_id, payload):
        captured_payloads.append((user_id, payload))
        return {"ok": True, "total_delivered": 1}

    with patch("app.v7.live_bridge.notification_dispatcher.dispatch_to_user", side_effect=fake_dispatch):
        msg_id = await dispatch_v7_approach_notification(
            synth_uid,
            aircraft,
            pred,
            "prepare",
            "nid-deeplink-1",
            None,
            db=db,
        )

    assert msg_id is not None
    assert len(captured_payloads) == 1
    _, payload = captured_payloads[0]
    assert payload.url.startswith("/app?")
    assert "plane=1" in payload.url
    assert "icao=4BB0E6" in payload.url
    assert "callsign=THY354" in payload.url
    assert "pass_id=" in payload.url
    assert payload.extra["fr24_url"] == "https://www.flightradar24.com/THY354"
    assert payload.extra["adsb_fi_url"] == "https://globe.adsb.fi/?icao=4bb0e6"
    assert payload.extra["adsb_lol_url"] == "https://globe.adsb.lol/?icao=4bb0e6"

    wp_json = payload.to_webpush_json()
    assert wp_json["url"] == payload.url
    assert wp_json["data"]["url"] == payload.url
    assert wp_json["data"]["pass_id"]


def test_v7_next60_and_plane_info_endpoints(tmp_path: Path):
    """Verify /api/v7/me/next60, /api/v7/me/plane-info, and /api/v7/me/passes links."""
    import app.v7.auth_routes as auth_routes
    import app.v7.db as v7_db_mod
    import app.v7.user_routes as user_routes

    orig_path = v7_db_mod.v7_db.path
    v7_db_mod.v7_db.reconfigure(tmp_path / "v7_next60_planeinfo.db")
    v7_db_mod.v7_db.initialize()
    try:
        app = FastAPI()
        app.include_router(auth_routes.router, prefix="/api/v7")
        app.include_router(user_routes.router, prefix="/api/v7")
        client = TestClient(app)

        boot = client.post(
            "/api/v7/auth/bootstrap-owner",
            json={
                "email": "owner77@example.com",
                "username": "owner77",
                "password": "StrongPassword123!",
                "timezone": "Europe/Istanbul",
            },
        )
        assert boot.status_code == 201
        csrf = boot.json()["csrf_token"]

        # Create active spotting profile
        prof = client.post(
            "/api/v7/me/profiles",
            headers={"X-CSRF-Token": csrf},
            json={
                "name": "Istanbul Rooftop",
                "latitude": 41.05,
                "longitude": 28.95,
                "radius_km": 15.0,
                "filter": {"selected_categories": ["All Aircraft"], "disabled_types": ["C172"]},
            },
        )
        assert prof.status_code == 201

        # Record a spotted pass
        rec = client.post(
            "/api/v7/me/passes",
            headers={"X-CSRF-Token": csrf},
            json={
                "icao_hex": "4BB0E6",
                "callsign": "THY354",
                "registration": "TC-LGA",
                "aircraft_type": "A359",
                "operator": "Turkish Airlines",
                "category": "Large Airliners",
                "cpa_km": 2.3,
                "min_alt_ft": 10500,
                "max_elevation_deg": 54.2,
            },
        )
        assert rec.status_code == 201
        pass_id = rec.json()["pass"]["id"]

        # /me/passes must include external tracker links
        passes_res = client.get("/api/v7/me/passes")
        assert passes_res.status_code == 200
        pass_item = passes_res.json()["items"][0]
        assert pass_item["links"]["flightradar24"] == "https://www.flightradar24.com/THY354"
        assert pass_item["links"]["adsb_fi"] == "https://globe.adsb.fi/?icao=4bb0e6"
        assert pass_item["links"]["adsb_lol"] == "https://globe.adsb.lol/?icao=4bb0e6"

        # /me/plane-info by pass_id returns full telemetry & links
        info_res = client.get(f"/api/v7/me/plane-info?pass_id={pass_id}")
        assert info_res.status_code == 200
        plane = info_res.json()["plane"]
        assert info_res.json()["found_in_db"] is True
        assert plane["callsign"] == "THY354"
        assert plane["icao_hex"] == "4BB0E6"
        assert plane["registration"] == "TC-LGA"
        assert plane["aircraft_type"] == "A359"
        assert plane["operator"] == "Turkish Airlines"
        assert plane["cpa_km"] == pytest.approx(2.3)
        assert plane["min_alt_ft"] == 10500
        assert plane["user_sighting_count"] == 1
        assert plane["links"]["flightradar24"] == "https://www.flightradar24.com/THY354"
        assert plane["links"]["adsb_fi"] == "https://globe.adsb.fi/?icao=4bb0e6"
        assert plane["links"]["adsb_lol"] == "https://globe.adsb.lol/?icao=4bb0e6"

        # A day later the same flight is another aircraft, and the same aircraft is another flight.
        v7_db_mod.v7_db.execute("UPDATE spotted_passes SET spotted_at_utc = ? WHERE id = ?", ("2026-01-01T10:00:00+00:00", pass_id))
        flight = client.get("/api/v7/me/plane-info?callsign=THY354").json()["plane"]
        assert flight["icao_hex"] == "" and flight["registration"] == ""
        assert "4bb0e6" not in flight["links"]["adsb_fi"] and "THY354" in flight["links"]["adsb_fi"]
        aircraft = client.get("/api/v7/me/plane-info?icao_hex=4BB0E6&callsign=THY9XY").json()["plane"]
        assert aircraft["callsign"] == "THY9XY" and aircraft["registration"] == "TC-LGA"
        assert aircraft["links"]["flightradar24"].endswith("/THY9XY") and aircraft["links"]["adsb_fi"].endswith("icao=4bb0e6")
        assert client.get(f"/api/v7/me/plane-info?pass_id={pass_id}").json()["plane"]["icao_hex"] == "4BB0E6"

        # /me/plane-info requires at least one identifier
        bad_info = client.get("/api/v7/me/plane-info")
        assert bad_info.status_code == 400

        # /me/next60 merges live + engine docs, respects disabled_types, and returns links
        now = datetime.now(timezone.utc)
        mock_engine_docs = [
            {
                "callsign": "DLH400",
                "aircraft_icao24": "3c6444",
                "aircraft_type": "B748",
                "predicted_cpa_at": now + timedelta(minutes=12),
                "predicted_closest_km": 3.4,
                "confidence": "High",
                "stage": "inbound",
                "source": "route_oracle",
                "source_detail": "Inbound regional corridor",
            },
            {
                "callsign": "N172SP",
                "aircraft_icao24": "a11223",
                "aircraft_type": "C172",  # disabled in profile filter
                "predicted_cpa_at": now + timedelta(minutes=22),
                "predicted_closest_km": 5.0,
                "confidence": "Medium",
                "stage": "inbound",
                "source": "arrival",
                "source_detail": "Filtered out",
            },
        ]
        with (
            patch(
                "app.intelligence.next60_engine_v61.build_next60_engine_docs_for_location",
                AsyncMock(return_value=mock_engine_docs),
            ),
            patch("app.bot.next60._live_docs", AsyncMock(return_value=[])),
        ):
            n60_res = client.get("/api/v7/me/next60")
        assert n60_res.status_code == 200
        n60 = n60_res.json()
        assert n60["profile"]["name"] == "Istanbul Rooftop"
        assert n60["count"] == 1
        row = n60["rows"][0]
        assert row["callsign"] == "DLH400"
        assert row["aircraft_type"] == "B748"
        assert row["bucket"] == "0–15"
        assert row["links"]["flightradar24"] == "https://www.flightradar24.com/DLH400"
        assert row["links"]["adsb_fi"] == "https://globe.adsb.fi/?icao=3c6444"
        assert row["links"]["adsb_lol"] == "https://globe.adsb.lol/?icao=3c6444"
    finally:
        v7_db_mod.v7_db.reconfigure(orig_path)
