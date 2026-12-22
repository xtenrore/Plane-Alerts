"""Regression tests for Plane Alerts v8.3.0 Prediction Lab triage fixes.

Covers:
1. Synthetic v7 users with no active delivery channel or poor-conditions suppression
   do NOT emit false ``ALERT_TELEGRAM_DELIVERY_FAILED`` diagnostics and do NOT retry
   the push dispatcher every monitor cycle.
2. Real Web Push / Telegram transport failures (total_failed > 0) still classify as
   ``delivery_failure``.
3. ``notification_telemetry._run_item`` decouples core SQLite persistence timeout from
   auxiliary photo-snapshot work so slow snapshots never fail core telemetry writes.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from app.v7 import live_bridge
from app.v7.db import V7Database
from app.worker import monitor, notification_telemetry, notifications


def _seed_v7_user(tmp_path, user_id: str, *, poor_mode: str = "alert_with_warning"):
    db = V7Database(tmp_path / f"{user_id}.db")
    db.initialize()
    now = datetime.now(timezone.utc).isoformat()
    with db.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) VALUES (?, ?, ?, 'hash', 'user', 1, ?, ?)",
            (user_id, f"{user_id}@example.com", user_id, now, now),
        )
        conn.execute(
            "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) VALUES (?, ?, ?, 'p', 'a', 1, ?, ?)",
            (f"sub-{user_id}", user_id, f"https://push.example/{user_id}", now, now),
        )
        conn.execute(
            """
            INSERT INTO user_profiles (
                id, user_id, name, is_active, latitude, longitude, radius_km,
                filter_json, rules_json, notifications_enabled, created_at, updated_at
            ) VALUES (?, ?, 'Home', 1, 41.0082, 28.9784, 15.0, '{"selected_categories":["All Aircraft"]}', ?, 1, ?, ?)
            """,
            (
                f"prof-{user_id}",
                user_id,
                f'{{"poor_conditions_mode":"{poor_mode}"}}',
                now,
                now,
            ),
        )
    live_bridge._synthetic_to_v7.clear()
    live_bridge._recorded_pass_keys.clear()
    live_bridge._dispatched_push_keys.clear()
    live_bridge._dispatched_icao_cooldown.clear()
    live_bridge._suppressed_push_keys.clear()
    notifications.set_last_delivery_suppressed_reason(None)
    users = live_bridge.load_active_v7_monitor_users(db=db)
    assert len(users) == 1
    return db, users[0]["user_id"]


async def test_v7_no_active_channel_suppresses_without_fake_delivery_failure(tmp_path, monkeypatch):
    db, synth_uid = _seed_v7_user(tmp_path, "u_no_channel")
    calls = 0

    async def fake_dispatch(uid, payload):
        nonlocal calls
        calls += 1
        return {
            "ok": False,
            "user_id": uid,
            "total_delivered": 0,
            "total_failed": 0,
            "total_expired": 0,
            "channels": {},
        }

    monkeypatch.setattr(live_bridge.notification_dispatcher, "dispatch_to_user", fake_dispatch)
    monkeypatch.setattr(live_bridge, "cached_cloud_cover_pct", lambda lat, lon: 10.0)
    ac = SimpleNamespace(icao24="4ba111", callsign="THY111", aircraft_type="A321", altitude=3000.0, ground_speed=280.0)
    pred = SimpleNamespace(projected_closest_km=2.0, time_to_cpa_s=90.0, state="Approaching", confidence="High")

    res1 = await live_bridge.dispatch_v7_approach_notification(synth_uid, ac, pred, "prepare", "n-nc-1", db=db)
    assert res1 is None
    assert calls == 1
    assert monitor._classify_missing_delivery("ALERT_TELEGRAM_DELIVERY_FAILED") == (
        "suppress",
        "SUPPRESSED_NO_DELIVERY_CHANNEL",
    )

    # Second cycle 5s later must short-circuit via suppression cache (never return fake msgid, never re-dispatch)
    notifications.set_last_delivery_suppressed_reason(None)
    res2 = await live_bridge.dispatch_v7_approach_notification(synth_uid, ac, pred, "prepare", "n-nc-1", db=db)
    assert res2 is None
    assert calls == 1
    assert monitor._classify_missing_delivery("ALERT_TELEGRAM_DELIVERY_FAILED") == (
        "suppress",
        "SUPPRESSED_NO_DELIVERY_CHANNEL",
    )


async def test_v7_real_transport_failure_still_reports_delivery_failure(tmp_path, monkeypatch):
    db, synth_uid = _seed_v7_user(tmp_path, "u_real_fail")

    async def fake_dispatch(uid, payload):
        return {
            "ok": False,
            "user_id": uid,
            "total_delivered": 0,
            "total_failed": 2,
            "total_expired": 0,
            "channels": {},
        }

    monkeypatch.setattr(live_bridge.notification_dispatcher, "dispatch_to_user", fake_dispatch)
    monkeypatch.setattr(live_bridge, "cached_cloud_cover_pct", lambda lat, lon: 10.0)
    ac = SimpleNamespace(icao24="4ba222", callsign="THY222", aircraft_type="B738", altitude=3200.0, ground_speed=300.0)
    pred = SimpleNamespace(projected_closest_km=1.5, time_to_cpa_s=80.0, state="Approaching", confidence="High")

    res = await live_bridge.dispatch_v7_approach_notification(synth_uid, ac, pred, "prepare", "n-rf-1", db=db)
    assert res is None
    assert monitor._classify_missing_delivery("ALERT_TELEGRAM_DELIVERY_FAILED") == (
        "delivery_failure",
        "ALERT_TELEGRAM_DELIVERY_FAILED",
    )


async def test_v7_poor_conditions_suppress_classified_as_suppress(tmp_path, monkeypatch):
    db, synth_uid = _seed_v7_user(tmp_path, "u_poor_cond", poor_mode="suppress")
    monkeypatch.setattr(live_bridge, "cached_cloud_cover_pct", lambda lat, lon: 98.0)
    ac = SimpleNamespace(icao24="4ba333", callsign="THY333", aircraft_type="A359", altitude=4000.0, ground_speed=320.0)
    pred = SimpleNamespace(projected_closest_km=2.0, time_to_cpa_s=90.0, state="Approaching", confidence="High")

    res = await live_bridge.dispatch_v7_approach_notification(synth_uid, ac, pred, "prepare", "n-pc-1", db=db)
    assert res is None
    assert monitor._classify_missing_delivery("ALERT_TELEGRAM_DELIVERY_FAILED") == (
        "suppress",
        "SUPPRESSED_POOR_CONDITIONS",
    )


def test_notification_telemetry_auxiliary_timeout_does_not_fail_persist(monkeypatch):
    persisted = []

    async def fake_persist(payload):
        persisted.append(payload)

    async def slow_aux():
        await asyncio.sleep(0.5)

    monkeypatch.setattr(notification_telemetry, "_persist_event", fake_persist)
    monkeypatch.setattr(notification_telemetry, "_WORK_TIMEOUT_S", 1.0)
    monkeypatch.setattr(notification_telemetry, "_AUX_TIMEOUT_S", 0.05)

    # Must complete without raising TimeoutError even though auxiliary times out.
    asyncio.run(notification_telemetry._run_item({"notification_id": "n1"}, slow_aux))
    assert len(persisted) == 1
