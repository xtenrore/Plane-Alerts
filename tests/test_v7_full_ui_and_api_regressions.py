"""Regression tests for Plane Alerts v7.2.0 full playtest & live pipeline fixes."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.aircraft.filtering import compile_filter
from app.aircraft.models import NormalizedAircraft
from app.local_database_v55 import SQLiteDatabase
from app.storage_runtime_v48 import StorageRuntimeV48
from app.v7.db import V7Database, utc_now_iso
from app.v7.live_bridge import load_active_v7_monitor_users, v7_synthetic_user_id


@pytest.mark.asyncio
async def test_sqlite_collection_count_documents_supports_limit(tmp_path: Path):
    """v43-profile-migration calls count_documents(..., limit=1); SQLiteCollection must accept limit."""
    db = SQLiteDatabase(tmp_path / "legacy.db")
    col = db["alert_profiles"]
    await col.insert_one({"user_id": 42, "name": "Home"})
    await col.insert_one({"user_id": 42, "name": "Airport"})
    await col.insert_one({"user_id": 42, "name": "Work"})

    assert await col.count_documents({"user_id": 42}) == 3
    assert await col.count_documents({"user_id": 42}, limit=1) == 1
    assert await col.count_documents({"user_id": 42}, limit=2) == 2
    assert await col.count_documents({"user_id": 999}, limit=1) == 0


def _seed_v7_user_with_profile(db: V7Database, *, categories: list[str], disabled: list[str]) -> str:
    now = utc_now_iso()
    uid = "u_v72_live_001"
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO users (
                id, email, username, display_name, password_hash, role,
                is_verified, is_suspended, timezone, created_at, updated_at
            ) VALUES (?, 'pilot@example.com', 'pilot72', 'Pilot 72', 'hash', 'owner', 1, 0, 'Europe/Istanbul', ?, ?)
            """,
            (uid, now, now),
        )
        conn.execute(
            """
            INSERT INTO push_subscriptions (
                id, user_id, device_label, platform, browser, endpoint, p256dh, auth,
                is_active, fail_count, last_error, created_at, updated_at
            ) VALUES ('sub1', ?, 'iPhone PWA', 'ios_pwa', 'Safari', 'https://push.example/sub1', 'p256', 'auth', 1, 0, '', ?, ?)
            """,
            (uid, now, now),
        )
        conn.execute(
            """
            INSERT INTO user_profiles (
                id, user_id, name, is_active, latitude, longitude, radius_km,
                filter_json, rules_json, notifications_enabled, created_at, updated_at
            ) VALUES ('prof1', ?, 'Istanbul Base', 1, 41.05, 28.95, 15.0, ?, '{}', 1, ?, ?)
            """,
            (
                uid,
                json.dumps(
                    {
                        "selected_categories": categories,
                        "custom_aircraft": [],
                        "disabled_types": disabled,
                    }
                ),
                now,
                now,
            ),
        )
    return uid


@pytest.mark.asyncio
async def test_storage_runtime_v48_and_cadence_guard_include_v7_users_without_telegram(tmp_path: Path):
    """v7 Web Push users must be polled even when zero legacy Telegram users exist."""
    legacy_db = SQLiteDatabase(tmp_path / "legacy_empty.db")
    v7_test_db = V7Database(tmp_path / "v7_only.db")
    v7_test_db.initialize()
    uid = _seed_v7_user_with_profile(v7_test_db, categories=["All Aircraft"], disabled=["B738"])
    synth_uid = v7_synthetic_user_id(uid)

    v7_users = load_active_v7_monitor_users(db=v7_test_db)
    assert len(v7_users) == 1
    assert v7_users[0]["user_id"] == synth_uid

    # Verify v4.3 compile_filter respects disabled_types even under All Aircraft!
    compiled = compile_filter(v7_users[0]["preferences"])
    b738 = NormalizedAircraft(
        icao24="4bb001", callsign="THY123", aircraft_type="B738",
        latitude=41.05, longitude=28.95, altitude=3000.0, ground_speed=250.0, heading=90.0,
    )
    a388 = NormalizedAircraft(
        icao24="896111", callsign="UAE001", aircraft_type="A388",
        latitude=41.05, longitude=28.95, altitude=9000.0, ground_speed=450.0, heading=90.0,
    )
    assert compiled.evaluate(b738, 15.0).matched is False
    assert compiled.evaluate(a388, 15.0).matched is True

    # Also verify specific v7 category selection ("Military" + custom "A388", excluding "C17")
    v7_cat_db = V7Database(tmp_path / "v7_cat.db")
    v7_cat_db.initialize()
    _seed_v7_user_with_profile(v7_cat_db, categories=["Military"], disabled=["C17"])
    cat_users = load_active_v7_monitor_users(db=v7_cat_db)
    cat_compiled = compile_filter(cat_users[0]["preferences"])
    f35 = NormalizedAircraft(
        icao24="ae0001", callsign="VIPER1", aircraft_type="F35",
        latitude=41.05, longitude=28.95, altitude=4000.0, ground_speed=400.0, heading=90.0,
    )
    c17 = NormalizedAircraft(
        icao24="ae0002", callsign="RCH01", aircraft_type="C17",
        latitude=41.05, longitude=28.95, altitude=6000.0, ground_speed=380.0, heading=90.0,
    )
    assert cat_compiled.evaluate(f35, 15.0).matched is True
    assert cat_compiled.evaluate(c17, 15.0).matched is False
    assert cat_compiled.evaluate(b738, 15.0).matched is False

    # Verify StorageRuntimeV48._load_active_users AND storage_guard_v48._load_active_users_coherent
    # both merge v7 users even when legacy users collection is empty!
    runtime = StorageRuntimeV48()
    with patch("app.v7.live_bridge.load_active_v7_monitor_users", return_value=v7_users):
        loaded = await runtime._load_active_users(legacy_db)
    assert synth_uid in loaded
    assert loaded[synth_uid]["v7_user_id"] == uid
    assert loaded[synth_uid]["admin_control"] == {}

    from app.worker import storage_guard_v48

    with patch("app.v7.live_bridge.load_active_v7_monitor_users", return_value=v7_users):
        coherent_loaded = await storage_guard_v48._load_active_users_coherent(legacy_db)
    assert synth_uid in coherent_loaded
    assert coherent_loaded[synth_uid]["v7_user_id"] == uid
    assert coherent_loaded[synth_uid]["admin_control"] == {}

    # Verify cadence_guard_v423._get_active_users_batched also merges v7 users when legacy users is empty
    from app.worker import cadence_guard_v423

    with (
        patch("app.worker.cadence_guard_v423.monitor.users_col", return_value=legacy_db["users"]),
        patch("app.worker.cadence_guard_v423.monitor.locations_col", return_value=legacy_db["locations"]),
        patch("app.worker.cadence_guard_v423.monitor.preferences_col", return_value=legacy_db["preferences"]),
        patch("app.v7.live_bridge.load_active_v7_monitor_users", return_value=v7_users),
    ):
        batched = await cadence_guard_v423._get_active_users_batched()
    assert any(u["user_id"] == synth_uid for u in batched)


@pytest.mark.asyncio
async def test_basic_notification_routes_negative_v7_user_without_telegram(tmp_path: Path):
    """send_aircraft_notification must route v7 synthetic users to Web Push, never Telegram."""
    v7_test_db = V7Database(tmp_path / "v7_notif.db")
    v7_test_db.initialize()
    uid = _seed_v7_user_with_profile(v7_test_db, categories=["All Aircraft"], disabled=[])
    load_active_v7_monitor_users(db=v7_test_db)
    synth_uid = v7_synthetic_user_id(uid)

    ac = NormalizedAircraft(
        icao24="abc123", callsign="A124TST", aircraft_type="A124",
        latitude=41.05, longitude=28.95, altitude=5000.0, ground_speed=380.0, heading=180.0,
    )
    from app.worker import notifications

    mock_dispatch = AsyncMock(return_value=True)
    mock_send_tg = AsyncMock(return_value=True)
    with (
        patch("app.v7.live_bridge.dispatch_v7_basic_notification", mock_dispatch),
        patch("app.worker.notifications._send_message", mock_send_tg),
    ):
        ok = await notifications.send_aircraft_notification(synth_uid, ac, 4.2, "nid-1", 60.0)
    assert ok is True
    mock_dispatch.assert_awaited_once()
    mock_send_tg.assert_not_awaited()


def test_daily_summary_accepts_hhmmss_and_normalizes_to_hhmm(tmp_path: Path):
    """Browsers emitting HH:MM:SS for <input type='time'> must save cleanly as HH:MM."""
    import app.v7.auth_routes as auth_routes
    import app.v7.db as v7_db_mod
    import app.v7.user_routes as user_routes
    from fastapi import FastAPI

    orig_path = v7_db_mod.v7_db.path
    v7_db_mod.v7_db.reconfigure(tmp_path / "v7_hhmmss.db")
    v7_db_mod.v7_db.initialize()
    try:
        app = FastAPI()
        app.include_router(auth_routes.router, prefix="/api/v7")
        app.include_router(user_routes.router, prefix="/api/v7")
        client = TestClient(app)

        boot = client.post(
            "/api/v7/auth/bootstrap-owner",
            json={
                "email": "owner72@example.com",
                "username": "owner72",
                "password": "StrongPassword123!",
                "timezone": "Europe/Istanbul",
            },
        )
        assert boot.status_code == 201
        csrf = boot.json()["csrf_token"]

        # Send HH:MM:SS as some browsers emit
        res = client.patch(
            "/api/v7/me/daily-summary",
            headers={"X-CSRF-Token": csrf},
            json={"enabled": True, "send_local_time": "08:30:00", "timezone": "Europe/Istanbul"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["settings"]["send_local_time"] == "08:30"
        assert res.json()["settings"]["enabled"] is True

        # Invalid time must still fail 400
        bad = client.patch(
            "/api/v7/me/daily-summary",
            headers={"X-CSRF-Token": csrf},
            json={"send_local_time": "25:99"},
        )
        assert bad.status_code == 400
    finally:
        v7_db_mod.v7_db.reconfigure(orig_path)


def test_compiled_v72_frontend_contains_fixed_toast_and_inline_save_markers():
    """Verify built frontend assets include viewport-fixed toast and inline saved feedback."""
    assets_dir = Path(__file__).resolve().parents[1] / "app" / "v7" / "static_dist" / "assets"
    js_files = sorted(assets_dir.glob("*.js"))
    assert js_files, "Expected compiled JS bundle in app/v7/static_dist/assets/"
    bundle = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in js_files)
    assert "data-pa-toast" in bundle
    assert "data-pa-inline-saved" in bundle
    assert "Use Browser TZ" in bundle
    assert "/summaries" in bundle
