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


@pytest.mark.asyncio
async def test_apple_webpush_omits_topic_and_400_never_deactivates_subscription(tmp_path: Path):
    """Apple APNs rejects len%4==1 Topic with BadWebPushTopic; omit Topic on Apple and never deactivate on HTTP 400."""
    import os
    import httpx
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from app.v7.channels.base import FlightAlertPayload
    from app.v7.channels.webpush import VapidKeyManager, WebPushChannel, b64url_encode
    from app.v7.security import SecretVault

    db = V7Database(tmp_path / "v7_apple_push.db")
    db.initialize()
    vault = SecretVault(db)
    vapid = VapidKeyManager(db, vault)

    # Generate valid browser-side P-256 subscription keypair & auth secret
    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub_bytes = ua_priv.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    p256dh = b64url_encode(ua_pub_bytes)
    auth = b64url_encode(os.urandom(16))

    now = utc_now_iso()
    uid = "u_apple_push"
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO users (
                id, email, username, display_name, password_hash, role,
                is_verified, is_suspended, timezone, created_at, updated_at
            ) VALUES (?, 'ios@example.com', 'iosspotter', 'iOS Spotter', 'hash', 'user', 1, 0, 'Europe/Istanbul', ?, ?)
            """,
            (uid, now, now),
        )
        conn.execute(
            """
            INSERT INTO push_subscriptions (
                id, user_id, device_label, platform, browser, endpoint, p256dh, auth,
                is_active, fail_count, last_error, created_at, updated_at
            ) VALUES ('sub_ios', ?, 'iPhone · Safari', 'ios_pwa', 'Safari',
                      'https://web.push.apple.com/QGJVjRfojtUxRpS6lR-test-endpoint', ?, ?, 1, 0, '', ?, ?)
            """,
            (uid, p256dh, auth, now, now),
        )
        conn.execute(
            """
            INSERT INTO push_subscriptions (
                id, user_id, device_label, platform, browser, endpoint, p256dh, auth,
                is_active, fail_count, last_error, created_at, updated_at
            ) VALUES ('sub_fcm', ?, 'Android · Chrome', 'android', 'Chrome',
                      'https://fcm.googleapis.com/fcm/send/test-endpoint', ?, ?, 1, 0, '', ?, ?)
            """,
            (uid, p256dh, auth, now, now),
        )

    captured_headers: list[dict[str, str]] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        return httpx.Response(201, text="")

    channel = WebPushChannel(db=db, vapid=vapid, transport=httpx.MockTransport(_ok_handler))
    sub_ios = db.fetch_one("SELECT * FROM push_subscriptions WHERE id = 'sub_ios'")
    sub_fcm = db.fetch_one("SELECT * FROM push_subscriptions WHERE id = 'sub_fcm'")
    assert sub_ios is not None and sub_fcm is not None

    # Both len 17 (17%4==1) and len 21 (21%4==1) tags used to trigger Apple BadWebPushTopic!
    for bad_len_tag in ("plane-pass-4BB27A", "pa-summary-2026-12-16"):
        out_ios = await channel.send_to_subscription(
            sub_ios, FlightAlertPayload(title="Test", body="Body", tag=bad_len_tag)
        )
        assert out_ios["status"] == "sent"
        assert "topic" not in {k.lower() for k in captured_headers[-1].keys()}

        out_fcm = await channel.send_to_subscription(
            sub_fcm, FlightAlertPayload(title="Test", body="Body", tag=bad_len_tag)
        )
        assert out_fcm["status"] == "sent"
        fcm_topic = captured_headers[-1].get("topic") or captured_headers[-1].get("Topic") or ""
        assert fcm_topic and len(fcm_topic) % 4 != 1

    # Repeated HTTP 400 responses must NEVER deactivate a user's valid subscription
    channel.set_transport(httpx.MockTransport(lambda _req: httpx.Response(400, text='{"reason":"BadRequest"}')))
    for _ in range(7):
        out_400 = await channel.send_to_subscription(
            sub_ios, FlightAlertPayload(title="Test", body="Body", tag="plane-pass-4BB27A")
        )
        assert out_400["status"] == "failed"
    row_after_400 = db.fetch_one("SELECT is_active, fail_count FROM push_subscriptions WHERE id = 'sub_ios'")
    assert row_after_400 is not None
    assert int(row_after_400["is_active"]) == 1
    assert int(row_after_400["fail_count"]) == 0

    # HTTP 410 Gone MUST still deactivate immediately
    channel.set_transport(httpx.MockTransport(lambda _req: httpx.Response(410, text="Gone")))
    out_410 = await channel.send_to_subscription(
        sub_ios, FlightAlertPayload(title="Test", body="Body", tag="plane-pass-4BB27A")
    )
    assert out_410["status"] == "expired"
    row_after_410 = db.fetch_one("SELECT is_active FROM push_subscriptions WHERE id = 'sub_ios'")
    assert row_after_410 is not None and int(row_after_410["is_active"]) == 0


@pytest.mark.asyncio
async def test_live_v7_webpush_fires_strictly_once_per_aircraft_pass_with_short_ttl(tmp_path: Path):
    """Telegram 5s live-countdown edits (message_id!=None) and passed/cancelled stages must NEVER spam Web Push."""
    from app.v7 import live_bridge

    v7_test_db = V7Database(tmp_path / "v7_once_per_pass.db")
    v7_test_db.initialize()
    uid = _seed_v7_user_with_profile(v7_test_db, categories=["All Aircraft"], disabled=[])
    live_bridge._dispatched_push_keys.clear()
    live_bridge._dispatched_icao_cooldown.clear()
    live_bridge._recorded_pass_keys.clear()
    load_active_v7_monitor_users(db=v7_test_db)
    synth_uid = v7_synthetic_user_id(uid)

    ac = NormalizedAircraft(
        icao24="4baa0d", callsign="THY5DT", aircraft_type="A320",
        latitude=41.05, longitude=28.95, altitude=2400.0, ground_speed=260.0, heading=180.0,
    )
    pred = SimpleNamespace(projected_closest_km=2.4, time_to_cpa_s=95.0, state="Approaching", confidence="High")

    # Exercise the REAL NotificationDispatcher return shape (total_delivered + ok), NOT a mocked dict!
    from app.v7.channels.base import ChannelResult
    from app.v7.channels.dispatcher import NotificationDispatcher

    sent_payloads = []

    class _FakePushChannel:
        name = "webpush"

        async def send_to_user(self, _uid: str, payload, *, target_subscription_id=None):
            sent_payloads.append(payload)
            return ChannelResult(channel="webpush", attempted=1, delivered=1)

    real_dispatcher = NotificationDispatcher(channels=[_FakePushChannel()])

    with patch("app.v7.live_bridge.notification_dispatcher", real_dispatcher):
        # 1. Initial alert -> MUST fire exactly 1 crisp push with short TTL=60, high urgency, renotify=False
        msg_id = await live_bridge.dispatch_v7_approach_notification(
            synth_uid, ac, pred, "camera_ready", "nid-thy5dt", None, db=v7_test_db
        )
        assert msg_id is not None
        assert len(sent_payloads) == 1
        assert sent_payloads[0].ttl_seconds == 60
        assert sent_payloads[0].urgency == "high"
        assert sent_payloads[0].renotify is False

        # 2. Next 10 live countdown edits (message_id != None) across camera_ready/photo_now/passed -> ZERO extra pushes!
        for stage in ("camera_ready", "camera_ready", "photo_now", "photo_now", "passed", "cancelled"):
            ret = await live_bridge.dispatch_v7_approach_notification(
                synth_uid, ac, pred, stage, "nid-thy5dt", msg_id, db=v7_test_db
            )
            assert ret == msg_id
        assert len(sent_payloads) == 1

        # 3. Even if a fresh notification_id arrives for the same aircraft within cooldown -> ZERO duplicate push!
        ret2 = await live_bridge.dispatch_v7_approach_notification(
            synth_uid, ac, pred, "photo_now", "nid-thy5dt-2", None, db=v7_test_db
        )
        assert ret2 is not None
        assert len(sent_payloads) == 1

    # 4. Verify compiled sw.js defaults renotify to false (not hardcoded true)
    sw_text = (Path(__file__).resolve().parents[1] / "app" / "v7" / "static_dist" / "sw.js").read_text(encoding="utf-8")
    assert "renotify: payload.renotify === true" in sw_text
    assert "renotify: true," not in sw_text
