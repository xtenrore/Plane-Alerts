"""Comprehensive tests for v7.9 core fixes, visibility/age/predicate engines, AI builder, Smart 15km & Public API."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.aircraft.airframe_age import resolve_aircraft_age_years, upsert_airframe_metadata
from app.aircraft.filtering import clear_filter_cache, compile_filter
from app.bot.next60 import _live_state_doc, render_next60, render_next60_native
from app.intelligence.solar_conditions import evaluate_spotting_conditions, solar_elevation_deg
from app.intelligence.terrain_visibility_v6 import evaluate_cached_terrain_los
from app.v7.ai_profile_builder import build_ai_profile_draft
from app.v7.db import V7Database, utc_now_iso
from app.v7.live_bridge import (
    _dispatched_icao_cooldown,
    _dispatched_push_keys,
    _recorded_pass_keys,
    _synthetic_to_v7,
    dispatch_v7_approach_notification,
    load_active_v7_monitor_users,
)
from app.v7.public_api_v1 import PublicIPRateLimiter, public_rate_limiter, router as public_v1_router
from app.v7.smart_location import evaluate_smart_15km_circle_threats


def test_terrain_visibility_no_name_error_on_cache_read():
    """Regression: terrain_visibility_v6.py:832 previously threw NameError: name 'time' is not defined."""
    fake_cache = SimpleNamespace(entries={("51.501", "-0.125", "41.050", "29.020"): (0.0, None)})
    res = evaluate_cached_terrain_los(
        observer_lat=41.9028,
        observer_lon=12.4964,
        observer_elevation_m=40.0,
        aircraft_lat=41.05,
        aircraft_lon=29.02,
        aircraft_altitude_m=3000.0,
        cache=fake_cache,
        trigger_fetch=False,
    )
    assert res.status == "unknown"


def test_next60_drops_passed_and_zero_eta_aircraft():
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
    past_doc = {
        "callsign": "THY101",
        "aircraft_icao24": "4ba901",
        "aircraft_type": "B738",
        "predicted_cpa_at": now - timedelta(seconds=15),
        "predicted_closest_km": 2.1,
        "confidence": "High",
        "source": "live",
        "stage": "prepare",
    }
    passed_stage_doc = {
        "callsign": "THY102",
        "aircraft_icao24": "4ba902",
        "aircraft_type": "A321",
        "predicted_cpa_at": now + timedelta(minutes=3),
        "predicted_closest_km": 1.8,
        "confidence": "High",
        "source": "live",
        "stage": "passed",
    }
    future_doc = {
        "callsign": "THY103",
        "aircraft_icao24": "4ba903",
        "aircraft_type": "A359",
        "predicted_cpa_at": now + timedelta(minutes=8),
        "predicted_closest_km": 3.4,
        "confidence": "High",
        "source": "live",
        "stage": "prepare",
    }

    text_native, _ = render_next60_native(now, [past_doc, passed_stage_doc, future_doc])
    assert "THY103" in text_native
    assert "THY101" not in text_native
    assert "THY102" not in text_native

    text_plain = render_next60(now, [past_doc, passed_stage_doc, future_doc])
    assert "THY103" in text_plain
    assert "THY101" not in text_plain
    assert "THY102" not in text_plain

    assert _live_state_doc(
        {
            "aircraft_icao24": "4ba902",
            "route_callsign": "THY102",
            "time_to_cpa_s": 120,
            "prediction_at": now - timedelta(seconds=10),
            "stage": "passed",
            "candidate_state": "Approaching",
        },
        now,
    ) is None


def test_airline_per_aircraft_exclusions_and_airframe_age_predicate(tmp_path: Path):
    clear_filter_cache()
    db = V7Database(tmp_path / "v7.db")
    db.initialize()
    now_year = datetime.now(timezone.utc).year

    # Seed a 2-year-old B38M and a 12-year-old B738
    upsert_airframe_metadata("4BA001", aircraft_type="B38M", built_year=now_year - 2, db=db)
    upsert_airframe_metadata("4BA002", aircraft_type="B738", built_year=now_year - 12, db=db)

    young_b38m = SimpleNamespace(icao24="4ba001", callsign="DLH401", aircraft_type="B38M", altitude=5000.0, ground_speed=320.0)
    old_b738_dlh = SimpleNamespace(icao24="4ba002", callsign="DLH402", aircraft_type="B738", altitude=5000.0, ground_speed=320.0)
    thy_b738 = SimpleNamespace(icao24="4ba003", callsign="THY403", aircraft_type="B738", altitude=5000.0, ground_speed=320.0, built_year=now_year - 12)
    thy_a359 = SimpleNamespace(icao24="4ba004", callsign="THY404", aircraft_type="A359", altitude=8000.0, ground_speed=450.0, built_year=now_year - 1)

    assert resolve_aircraft_age_years(young_b38m, db=db) is not None
    assert resolve_aircraft_age_years(young_b38m, db=db) < 5.0

    # Inject direct age_years for compiler unit verification without touching global v7_db singleton
    young_b38m.age_years = 2.0
    old_b738_dlh.age_years = 12.0

    flt = compile_filter(
        {
            "aircraft_filter": {"mode": "all", "selected_categories": [], "selected_types": [], "excluded_types": []},
            "filter_rules": {
                "excluded_airlines_by_type": {"B737": ["THY"]},
                "custom_predicates": [
                    {
                        "action": "exclude",
                        "aircraft_types": ["B737"],
                        "max_age_years": 5.0,
                        "label": "Exclude B737s younger than 5y",
                    }
                ],
            },
        }
    )

    # THY B738 excluded by airline-on-plane rule
    d_thy_738 = flt.evaluate(thy_b738, 15.0)
    assert not d_thy_738.matched
    assert d_thy_738.reason == "excluded_airline_for_type"

    # THY A359 still allowed (not a B737)
    d_thy_359 = flt.evaluate(thy_a359, 15.0)
    assert d_thy_359.matched

    # DLH 2-year-old B38M excluded by custom age predicate
    d_young = flt.evaluate(young_b38m, 15.0)
    assert not d_young.matched
    assert d_young.reason == "custom_predicate_exclude"

    # DLH 12-year-old B738 allowed!
    d_old = flt.evaluate(old_b738_dlh, 15.0)
    assert d_old.matched


def test_solar_elevation_and_poor_visibility_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Rome noon vs midnight on June 21
    noon = datetime(2026, 6, 21, 10, 0, 0, tzinfo=timezone.utc)
    midnight = datetime(2026, 6, 21, 22, 30, 0, tzinfo=timezone.utc)
    assert solar_elevation_deg(41.9028, 12.4964, noon) > 55.0
    assert solar_elevation_deg(41.9028, 12.4964, midnight) < -15.0

    clear_day = evaluate_spotting_conditions(41.9028, 12.4964, noon, cloud_cover_pct=20.0)
    assert not clear_day.conditions_poor

    cloudy_day = evaluate_spotting_conditions(41.9028, 12.4964, noon, cloud_cover_pct=95.0)
    assert cloudy_day.conditions_poor and cloudy_day.is_cloudy

    dark_night = evaluate_spotting_conditions(41.9028, 12.4964, midnight, cloud_cover_pct=5.0)
    assert dark_night.conditions_poor and dark_night.is_dark

    # Verify live_bridge suppress vs alert_with_warning
    db = V7Database(tmp_path / "v7_cond.db")
    db.initialize()
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) VALUES (?, ?, ?, ?, 'user', 1, ?, ?)",
            ("u1", "u1@example.com", "spotter1", "hash", now, now),
        )
        conn.execute(
            "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            ("s1", "u1", "https://push.example/1", "p", "a", now, now),
        )
        conn.execute(
            """
            INSERT INTO user_profiles (
                id, user_id, name, is_active, latitude, longitude, radius_km,
                filter_json, rules_json, notifications_enabled, created_at, updated_at
            ) VALUES (?, ?, 'Home', 1, 41.9028, 12.4964, 15.0, '{"selected_categories":["All Aircraft"]}', '{"poor_conditions_mode":"suppress"}', 1, ?, ?)
            """,
            ("p1", "u1", now, now),
        )

    _synthetic_to_v7.clear()
    _recorded_pass_keys.clear()
    _dispatched_push_keys.clear()
    _dispatched_icao_cooldown.clear()

    users = load_active_v7_monitor_users(db=db)
    assert len(users) == 1
    synth_uid = users[0]["user_id"]

    sent_payloads: list[object] = []

    async def fake_dispatch(uid, payload):
        sent_payloads.append(payload)
        return {"ok": True, "total_delivered": 1}

    monkeypatch.setattr("app.v7.live_bridge.notification_dispatcher.dispatch_to_user", fake_dispatch)
    monkeypatch.setattr("app.v7.live_bridge.cached_cloud_cover_pct", lambda lat, lon: 96.0)

    ac = SimpleNamespace(icao24="4ba888", callsign="THY888", aircraft_type="A359", altitude=4000.0, ground_speed=320.0, registration="TC-LGA", operator="THY")
    pred = SimpleNamespace(projected_closest_km=2.0, time_to_cpa_s=90.0, state="Approaching", confidence="High")

    # Under suppress mode + 96% clouds -> suppressed!
    msg_id = asyncio.run(dispatch_v7_approach_notification(synth_uid, ac, pred, "prepare", "n1", db=db))
    assert msg_id is None
    assert len(sent_payloads) == 0

    # Switch to alert_with_warning -> delivered with poor-condition warning!
    _synthetic_to_v7[synth_uid]["poor_conditions_mode"] = "alert_with_warning"
    msg_id2 = asyncio.run(dispatch_v7_approach_notification(synth_uid, ac, pred, "prepare", "n2", db=db))
    assert msg_id2 is not None
    assert len(sent_payloads) == 1
    assert "Poor conditions" in sent_payloads[0].body


def test_ai_profile_builder_clarification_custom_rules_and_refusal():
    # 1. Missing profile name -> asks follow-up question
    res1 = asyncio.run(
        build_ai_profile_draft(
            "Don't alert me of B737s if they're younger than 5y",
            use_remote_ai=False,
        )
    )
    assert res1["status"] == "needs_clarification"
    assert "name" in res1["missing_fields"]
    assert res1["draft"]["is_custom_profile"] is True
    assert res1["draft"]["rules"]["custom_predicates"][0]["max_age_years"] == 5.0
    assert "B737" in res1["draft"]["rules"]["custom_predicates"][0]["aircraft_types"]

    # 2. Providing name completes profile
    res2 = asyncio.run(
        build_ai_profile_draft(
            "Don't alert me of B737s if they're younger than 5y",
            profile_name="Classic Jets",
            use_remote_ai=False,
        )
    )
    assert res2["status"] == "ready"
    assert res2["draft"]["name"] == "Classic Jets"

    # 3. Impossible request -> honest refusal
    res3 = asyncio.run(
        build_ai_profile_draft(
            "Only alert me when a celebrity passenger is on board with cheap ticket prices",
            profile_name="Celebs",
            use_remote_ai=False,
        )
    )
    assert res3["status"] == "unsupported"
    assert "I can't do that" in res3["message"]


def test_smart_15km_circle_corridor_intersection():
    anchor_lat, anchor_lon = 41.0000, 29.0000
    prefs = {
        "aircraft_filter": {
            "mode": "selected",
            "selected_categories": ["Large Airliners"],
            "selected_types": ["A359"],
            "excluded_types": [],
        },
        "filter_rules": {},
    }

    # 1. Matching A359 40 km south flying due North (heading 0) at 450 kt -> intersects r=15km circle!
    inbound_a359 = SimpleNamespace(
        icao24="4ba111",
        callsign="THY1",
        aircraft_type="A359",
        latitude=40.6400,
        longitude=29.0000,
        heading=0.0,
        ground_speed=450.0,
        altitude=10000.0,
    )
    # 2. Non-matching B738 directly overhead -> ignored because not in user's profile!
    non_matching_b738 = SimpleNamespace(
        icao24="4ba222",
        callsign="PGT2",
        aircraft_type="B738",
        latitude=41.0000,
        longitude=29.0000,
        heading=90.0,
        ground_speed=300.0,
        altitude=5000.0,
    )
    # 3. Matching A359 40 km south flying due South (away) -> does NOT intersect!
    outbound_a359 = SimpleNamespace(
        icao24="4ba333",
        callsign="THY3",
        aircraft_type="A359",
        latitude=40.6400,
        longitude=29.0000,
        heading=180.0,
        ground_speed=450.0,
        altitude=10000.0,
    )

    res_none = evaluate_smart_15km_circle_threats(
        anchor_lat=anchor_lat,
        anchor_lon=anchor_lon,
        profile_radius_km=10.0,
        preferences=prefs,
        aircraft_list=[non_matching_b738, outbound_a359],
    )
    assert res_none["should_pull_gps"] is False
    assert res_none["circle_radius_km"] == 15.0

    res_hit = evaluate_smart_15km_circle_threats(
        anchor_lat=anchor_lat,
        anchor_lon=anchor_lon,
        profile_radius_km=10.0,
        preferences=prefs,
        aircraft_list=[non_matching_b738, outbound_a359, inbound_a359],
    )
    assert res_hit["should_pull_gps"] is True
    assert res_hit["threat_count"] == 1
    assert res_hit["matching_threats"][0]["callsign"] == "THY1"


def test_public_api_v1_generous_rate_limits_and_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = V7Database(tmp_path / "v7_pub.db")
    db.initialize()
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) VALUES (?, ?, ?, ?, 'user', 1, ?, ?)",
            ("u1", "pub@example.com", "pubspotter", "hash", now, now),
        )
        conn.execute(
            """
            INSERT INTO spotted_passes (
                id, user_id, icao_hex, callsign, aircraft_type, category, rarity_score, spotted_at_utc
            ) VALUES ('pass1', 'u1', '4BA999', 'THY999', 'A388', 'Large Airliners', 88, ?)
            """,
            (now,),
        )
    monkeypatch.setattr("app.v7.node_routes.v7_db", db)

    test_limiter = PublicIPRateLimiter(per_minute=3, per_day=10)
    monkeypatch.setattr("app.v7.public_api_v1.public_rate_limiter", test_limiter)

    app = FastAPI()
    app.include_router(public_v1_router)
    client = TestClient(app, client=("127.0.0.1", 50000))  # the tunnel daemon is the peer

    r1 = client.get("/api/v1/health", headers={"CF-Connecting-IP": "203.0.113.10"})
    assert r1.status_code == 200
    assert r1.headers["X-RateLimit-Limit-Minute"] == "3"
    assert r1.headers["X-RateLimit-Remaining-Minute"] == "2"

    r2 = client.get("/api/v1/stats", headers={"CF-Connecting-IP": "203.0.113.10"})
    assert r2.status_code == 200
    assert r2.json()["summary"]["total_rare_passes"] >= 1

    r3 = client.get("/api/v1/visibility?lat=41.9028&lon=12.4964", headers={"CF-Connecting-IP": "203.0.113.10"})
    assert r3.status_code == 200
    assert "solar_elevation_deg" in r3.json()

    # 4th call within same minute hits 429 with Retry-After
    r4 = client.get("/api/v1/health", headers={"CF-Connecting-IP": "203.0.113.10"})
    assert r4.status_code == 429
    assert "Retry-After" in r4.headers

    # Different IP is unaffected. What is known about an aircraft comes from the public register, not from a user's pass.
    async def register(url, _allowance):
        return {"ICAOTypeCode": "A388", "Registration": "TC-XYZ"} if url.endswith("/4ba999") else {}

    monkeypatch.setattr("app.v7.public_api_v1._ask_register", register)
    r_other = client.get("/api/v1/aircraft/4BA999", headers={"CF-Connecting-IP": "203.0.113.11"})
    assert r_other.status_code == 200
    assert r_other.json()["aircraft_type"] == "A388"
    assert "THY999" not in r_other.text

    public_rate_limiter.reset()
