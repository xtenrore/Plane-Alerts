"""Regression tests for the December 2026 backend audit."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PASSWORD = "SpotterPassword123!"


@pytest.fixture
def v7(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.v7.db import v7_db
    from app.v7.public_api_v1 import public_rate_limiter, router as public_router
    from app.v7.router import router
    from app.v7.security import auth_rate_limiter, secret_vault

    path = tmp_path / "v7.db"
    monkeypatch.setenv("V7_SQLITE_PATH", str(path))
    monkeypatch.delenv("V7_MASTER_KEY", raising=False)
    v7_db.reconfigure(path)
    secret_vault.reset_cache()
    auth_rate_limiter.clear()
    public_rate_limiter.reset()
    v7_db.initialize()
    app = FastAPI()
    app.include_router(router)
    if not any(getattr(r, "path", "") == "/api/v1/health" for r in app.routes):
        app.include_router(public_router)
    with TestClient(app) as client:
        reply = client.post("/api/v7/auth/bootstrap-owner", json={
            "email": "owner@example.com", "username": "owner", "password": PASSWORD, "display_name": "Owner", "timezone": "UTC",
        })
        assert reply.status_code in (200, 201), reply.text
        client.headers["X-CSRF-Token"] = client.cookies.get("pa_v7_csrf")
        uid = v7_db.fetch_scalar("SELECT id FROM users WHERE username = 'owner'", (), "")
        yield SimpleNamespace(client=client, db=v7_db, uid=uid)


def _profile(v7, name: str = "Home", **extra) -> dict:
    reply = v7.client.post("/api/v7/me/profiles", json={"name": name, "latitude": 41.0, "longitude": 29.0, **extra})
    assert reply.status_code == 201, reply.text
    return reply.json()["profile"]


# ── One bad profile must not silence everyone ───────────────────────────────


@pytest.mark.parametrize("rules", [
    {"custom_predicates": 5},
    {"custom_predicates": [7]},
    {"custom_predicates": [{"label": "matches everything"}]},
    {"custom_predicates": [{"aircraft_types": "A388"}]},
    {"poor_cloud_threshold_pct": "lots"},
    {"excluded_airlines": 3},
    {"excluded_airlines_by_type": ["THY"]},
    {"excluded_airlines_by_type": {"A320": 1}},
])
def test_malformed_rules_are_refused_and_harmless(v7, rules) -> None:
    from app.aircraft.filtering import normalized_rule_config
    from app.v7.live_bridge import load_active_v7_monitor_users

    good = _profile(v7)
    assert v7.client.patch(f"/api/v7/me/profiles/{good['id']}", json={"rules": rules}).status_code == 422
    assert v7.client.post("/api/v7/me/profiles", json={"name": "x", "rules": rules}).status_code == 422
    # Already stored by an older release: the worker still loads the user.
    v7.db.execute("UPDATE user_profiles SET rules_json = ? WHERE id = ?", (json.dumps(rules), good["id"]))
    v7.db.execute("INSERT OR REPLACE INTO daily_summary_settings (user_id, enabled, updated_at) VALUES (?, 1, '')", (v7.uid,))
    users = load_active_v7_monitor_users(v7.db)
    assert len(users) == 1
    normalized_rule_config(users[0]["preferences"])


def test_unreadable_row_skips_only_that_user(v7, monkeypatch) -> None:
    from app.v7 import live_bridge

    _profile(v7)
    row = {"profile_id": "p", "user_id": "u", "summary_enabled": 1, "profile_name": "n", "latitude": 1.0, "longitude": 2.0}
    rows = [{**row, "user_id": "bad", "latitude": "north"}, row]
    monkeypatch.setattr(v7.db, "fetch_all", lambda *a, **k: rows)
    assert [u["v7_user_id"] for u in live_bridge.load_active_v7_monitor_users(v7.db)] == ["u"]


def test_valid_rules_survive(v7) -> None:
    rules = {
        "excluded_airlines": ["THY"], "excluded_airlines_by_type": {"A320": ["RYR"]},
        "custom_predicates": [{"action": "require", "aircraft_types": ["A388"], "max_altitude_ft": 10000}],
        "poor_conditions_mode": "suppress", "poor_cloud_threshold_pct": 0,
    }
    stored = _profile(v7, rules=rules)["rules"]
    assert stored["custom_predicates"][0]["max_altitude_ft"] == 10000
    assert stored["poor_cloud_threshold_pct"] == 0
    assert stored["excluded_airlines_by_type"] == {"A320": ["RYR"]}


def test_nothing_selected_means_nothing(v7) -> None:
    from app.v7.live_bridge import load_active_v7_monitor_users

    p = _profile(v7)
    v7.db.execute("INSERT OR REPLACE INTO daily_summary_settings (user_id, enabled, updated_at) VALUES (?, 1, '')", (v7.uid,))
    assert len(load_active_v7_monitor_users(v7.db)) == 1
    v7.client.patch(f"/api/v7/me/profiles/{p['id']}", json={"filter": {"selected_categories": [], "custom_aircraft": []}})
    assert load_active_v7_monitor_users(v7.db) == []


def test_deleting_the_active_profile_activates_another(v7) -> None:
    first, second = _profile(v7, "First"), _profile(v7, "Second")
    reply = v7.client.delete(f"/api/v7/me/profiles/{second['id']}").json()
    assert reply["active_profile_id"] == first["id"]
    assert v7.client.delete(f"/api/v7/me/profiles/{first['id']}").json()["active_profile_id"] is None


# ── Privacy and accounts ────────────────────────────────────────────────────


@pytest.fixture
def mail_works(monkeypatch):
    from app.v7 import verification_dispatcher

    async def sender(_message):
        return {"ok": True, "provider_type": "test"}

    monkeypatch.setattr(verification_dispatcher, "_active_sender", sender)
    monkeypatch.setattr(verification_dispatcher, "_outlook", None)


def test_forgot_password_does_not_reveal_accounts(v7, monkeypatch, mail_works) -> None:
    from app.v7 import auth_routes

    sent: list[str] = []

    async def issue(**kwargs):
        sent.append(kwargs["email"])
        return "123456", {"status": "failed"}

    monkeypatch.setattr(auth_routes, "_dev_return_codes_enabled", lambda: False)
    monkeypatch.setattr(auth_routes, "_issue_verification_code", issue)
    known = v7.client.post("/api/v7/auth/forgot-password", json={"email": "owner@example.com"})
    unknown = v7.client.post("/api/v7/auth/forgot-password", json={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()
    assert sent == ["owner@example.com"]


def test_reset_codes_have_a_cooldown(v7, monkeypatch, mail_works) -> None:
    from app.v7 import auth_routes

    monkeypatch.setattr(auth_routes, "_dev_return_codes_enabled", lambda: True)
    body = {"email": "owner@example.com"}
    assert "dev_reset_code" in v7.client.post("/api/v7/auth/forgot-password", json=body).json()
    assert "dev_reset_code" not in v7.client.post("/api/v7/auth/forgot-password", json=body).json()


@pytest.mark.parametrize(("peer", "headers", "expected"), [
    ("127.0.0.1", {"cf-connecting-ip": "203.0.113.9"}, "203.0.113.9"),
    ("203.0.113.50", {"cf-connecting-ip": "198.51.100.1"}, "203.0.113.50"),
    ("203.0.113.50", {"x-forwarded-for": "198.51.100.1"}, "203.0.113.50"),
    ("10.0.0.2", {"x-forwarded-for": "1.1.1.1, 8.8.4.4"}, "8.8.4.4"),
    ("127.0.0.1", {"x-forwarded-for": "192.168.1.20"}, "192.168.1.20"),
    ("127.0.0.1", {"cf-connecting-ip": "junk"}, "127.0.0.1"),
    ("127.0.0.1", {}, "127.0.0.1"),
])
def test_only_a_proxy_can_name_the_client(peer, headers, expected) -> None:
    from starlette.requests import Request
    from app.v7.security import client_ip

    scope = {"type": "http", "client": (peer, 1), "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
    assert client_ip(Request(scope)) == expected


def test_limiter_keeps_active_quotas_when_it_grows() -> None:
    from app.v7.public_api_v1 import PublicIPRateLimiter

    limiter = PublicIPRateLimiter(per_minute=5, per_day=5)
    for _ in range(5):
        limiter.check_and_consume("busy", now=100_000.0)
    for i in range(20_005):
        limiter.check_and_consume(f"idle-{i}", now=100_001.0)
    assert not limiter.check_and_consume("busy", now=100_002.0)["allowed"]


def test_pairing_codes_cannot_be_guessed_quickly(v7) -> None:
    tries = [v7.client.post("/api/v7/nodes/pair", json={"pairing_code": f"{n:06d}"}).status_code for n in range(12)]
    assert tries[:10] == [404] * 10 and tries[10:] == [429, 429]


# ── Passes, rarity and summaries ────────────────────────────────────────────


def test_a_pass_is_stored_once(v7) -> None:
    from app.v7.rarity import record_spotted_pass

    base = {"user_id": v7.uid, "aircraft_type": "A388", "db": v7.db, "same_pass_window_s": 600.0}
    one = record_spotted_pass(icao_hex="4baa01", callsign="THY1", notification_id="n1", **base)
    assert record_spotted_pass(icao_hex="4baa01", callsign="THY1", notification_id="n1", **base)["id"] == one["id"]
    assert record_spotted_pass(icao_hex="4baa01", callsign="THY2", notification_id="n2", **base)["id"] == one["id"]
    assert record_spotted_pass(icao_hex="4baa02", callsign="THY3", notification_id="n3", **base)["id"] != one["id"]
    assert v7.db.fetch_scalar("SELECT COUNT(*) FROM spotted_passes", (), 0) == 2


def test_rarity_zero_is_kept(v7) -> None:
    from app.v7.rarity import get_user_rarity_config

    assert v7.client.patch("/api/v7/me/rarity", json={"min_rarity_score": 0}).status_code == 200
    assert get_user_rarity_config(v7.uid, db=v7.db)["min_rarity_score"] == 0


@pytest.mark.parametrize(("code", "label"), [
    ("A320", "Commercial"), ("B738", "Commercial"), ("A332", "Commercial"), ("BCS3", "Commercial"),
    ("C56X", "Commercial"), ("A388", "Large Airliners"), ("MD11", "Cargo"), ("C17", "Military"),
])
def test_ordinary_airliners_are_not_special(code, label) -> None:
    from app.v7.live_bridge import _infer_category
    from app.v7.rarity import infer_category

    assert infer_category(code) == label
    assert _infer_category(code) == ("" if label == "Commercial" else label)


def test_failed_summary_is_retried_then_closed(v7, monkeypatch) -> None:
    from app.v7 import daily_summary

    monkeypatch.setattr(daily_summary, "_failed_attempts", {})
    v7.db.execute(
        "INSERT OR REPLACE INTO daily_summary_settings (user_id, enabled, send_local_time, timezone, deliver_push, deliver_email, updated_at)"
        " VALUES (?, 1, '08:00', 'UTC', 0, 1, '')", (v7.uid,))

    class Mailer:
        ok, calls = False, 0

        async def send_email(self, *args, **kwargs):
            Mailer.calls += 1
            return SimpleNamespace(ok=Mailer.ok, provider_type="test")

    start = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)

    def run(minutes: int) -> None:
        asyncio.run(daily_summary.run_due_daily_summaries(now_utc=start + timedelta(minutes=minutes), db=v7.db, mailer=Mailer()))

    sent = lambda: v7.db.fetch_scalar("SELECT last_sent_local_date FROM daily_summary_settings", (), None)
    run(0)
    assert Mailer.calls == 1 and sent() != "2026-12-23"
    run(5)
    assert Mailer.calls == 1  # waiting
    run(16)
    assert Mailer.calls == 2
    Mailer.ok = True
    run(80)
    assert Mailer.calls == 3 and sent() == "2026-12-23"
    Mailer.ok = False
    for minutes in (1440, 1440 + 16, 1440 + 80, 1440 + 200):
        run(minutes)
    assert Mailer.calls == 6 and sent() == "2026-12-24"  # three tries, then the day is closed


# ── Data freshness and speed ────────────────────────────────────────────────


def _aircraft(icao: str, callsign: str = "THY1"):
    return SimpleNamespace(icao24=icao, callsign=callsign, latitude=41.0, longitude=29.0, altitude=3000.0,
                           aircraft_type="A388", ground_speed=300.0, heading=90.0, registration="", operator="")


def test_old_positions_are_not_overhead_now(v7, monkeypatch) -> None:
    """A picture that cannot be renewed is shown for two minutes at most. After that the answer is "not now"."""
    from app.aircraft.models import NormalizedAircraft
    from app.intelligence import next60_public_sky as sky

    plane = NormalizedAircraft(icao24="aaaaaa", callsign="THY1", latitude=41.0, longitude=29.0, altitude=3000.0, aircraft_type="A388")

    async def nobody(_tile):
        raise sky.NotNow("The flight data source does not answer.", 15.0)

    async def scenario(age_s: float):
        import httpx

        sky._pictures.clear()
        sky._pictures._loop = asyncio.get_running_loop()
        sky._pictures._slots = asyncio.Semaphore(1)
        sky._pictures._known[sky.tile_of(41.0, 29.0)] = (time.monotonic() - age_s, (time.time() - age_s, [plane]))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=v7.client.app), base_url="http://testserver") as client:
            return await client.get("/api/v1/overhead?lat=41&lon=29&radius_km=20")

    monkeypatch.setattr(sky, "_ask", nobody)
    recent, old = asyncio.run(scenario(40.0)), asyncio.run(scenario(130.0))
    sky._pictures.clear()
    assert [a["icao_hex"] for a in recent.json()["aircraft"]] == ["AAAAAA"]
    assert old.status_code == 503 and int(old.headers["Retry-After"]) >= 1


def test_public_forecast_is_shared(v7, monkeypatch) -> None:
    from app.intelligence import next60_engine_v61 as engine
    from app.v7 import public_api_v1

    calls = []

    async def build(**kwargs):
        calls.append(kwargs)
        return [{"callsign": "THY1", "predicted_cpa_at": datetime.now(timezone.utc) + timedelta(minutes=5), "predicted_closest_km": 2.0}]

    public_api_v1._forecasts.clear()
    monkeypatch.setattr(engine, "build_next60_engine_docs_for_location", build)
    replies = [v7.client.get("/api/v1/next60?lat=41&lon=29&radius_km=20").json() for _ in range(3)]
    assert [r["count"] for r in replies] == [1, 1, 1] and len(calls) == 1


def test_route_lookup_asks_the_public_register(v7, monkeypatch) -> None:
    """Not only for flights near a place that somebody watches: that would show where the users are."""
    from app.v7 import public_api_v1

    airport = {"iata_code": "JFK", "icao_code": "KJFK", "name": "JFK", "latitude": 40.64, "longitude": -73.78}
    asked = []

    async def register(url, _allowance):
        asked.append(url)
        if not url.endswith("/THY1"):
            return {}
        return {"response": {"flightroute": {"callsign": "THY1", "origin": {**airport, "iata_code": "IST", "icao_code": "LTFM"}, "destination": airport}}}

    monkeypatch.setattr(public_api_v1, "_ask_register", register)
    body = v7.client.get("/api/v1/routes/thy1").json()
    assert body["found"] and body["route"]["destination"]["iata"] == "JFK"
    assert v7.client.get("/api/v1/routes/NOPE9").json()["found"] is False
    assert len(asked) == 2


def test_route_index_follows_the_database(tmp_path: Path) -> None:
    from app.intelligence.route_point_index import RoutePointIndex

    path = tmp_path / "route history.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE route_days (callsign TEXT, utc_date TEXT, updated_at REAL, expires_at REAL, aircraft_type TEXT, points_json TEXT, PRIMARY KEY (callsign, utc_date))")

    def put(callsign: str, updated: float, lat: float) -> None:
        points = json.dumps([{"t": 1.0, "lat": lat + 5, "lon": 29.0}, {"t": 2.0, "lat": lat, "lon": 29.0}, "junk"])
        conn.execute("INSERT OR REPLACE INTO route_days VALUES (?, '2026-12-23', ?, 0, 'A388', ?)", (callsign, updated, points))
        conn.commit()

    index = RoutePointIndex()

    def near() -> dict[str, float]:
        index._refreshed = index._reconciled = float("-inf")
        return {h.callsign: h.observed_at for h in index.nearest(path, 41.0, 29.0, 20.0, "2026-12-01")}

    put("THY1", 1.0, 41.0)
    put("THY2", 2.0, 50.0)
    assert near() == {"THY1": 2.0}
    put("THY2", 3.0, 41.05)
    assert set(near()) == {"THY1", "THY2"}
    conn.execute("DELETE FROM route_days WHERE callsign = 'THY1'")
    conn.commit()
    assert set(near()) == {"THY2"}


def test_document_lookup_by_id_does_not_scan(tmp_path: Path, monkeypatch) -> None:
    from app import local_database_v55 as store

    async def scenario() -> None:
        database = store.SQLiteDatabase(tmp_path / "docs.sqlite3")
        items = database["items"]
        await items.create_index([("_id", 1)], unique=True, name="id_unique")
        await items.create_index("expires_at", expireAfterSeconds=0)
        for i in range(50):
            await items.insert_one({"_id": f"k{i}", "n": i})
        decoded = []
        real = store._loads
        monkeypatch.setattr(store, "_loads", lambda payload: decoded.append(1) or real(payload))
        await items.update_one({"_id": "k7"}, {"$set": {"n": 70}})
        assert (await items.find_one({"_id": "k7"}))["n"] == 70
        assert await items.find_one({"_id": "k7", "n": 7}) is None
        assert len(decoded) <= 4
        assert await items.count_documents({"_id": {"$in": ["k1", "k2", "gone"]}}) == 2
        past = datetime.now(timezone.utc) - timedelta(seconds=5)
        await items.update_one({"_id": "k8"}, {"$set": {"expires_at": past}})
        assert await items.find_one({"_id": "k8"}) is None
        with pytest.raises(ValueError):
            await items.insert_one({"_id": "k9"})
        assert await items.count_documents({}) == 49
        await database.close()

    asyncio.run(scenario())


def test_a_big_database_on_a_big_disk_is_not_low_storage() -> None:
    from app.storage_protocol_v61 import MAX_ROUTE_DB_BYTES, classify_storage_tier

    big = MAX_ROUTE_DB_BYTES * 2
    assert classify_storage_tier(500 * 1024**3, route_db_bytes=big) == "healthy"
    assert classify_storage_tier(200 * 1024**2, route_db_bytes=big) == "low_storage"
    assert classify_storage_tier(None, route_db_bytes=big) == "low_storage"


def test_notification_retention_reads_the_real_table(tmp_path: Path) -> None:
    from app.local_database_v55 import SQLiteDatabase
    from app.storage_protocol_v61 import _load_protected_plane_keys, _prune_notification_db

    path = tmp_path / "n.sqlite3"

    async def seed() -> None:
        database = SQLiteDatabase(path)
        old = datetime.now(timezone.utc) - timedelta(days=60)
        for key, extra in {"old": {}, "kept": {"feedback": "good"}, "new": {"last_event_at": datetime.now(timezone.utc)}}.items():
            await database["notification_history"].insert_one({"_id": key, "callsign": "THY1", "last_event_at": old, **extra})
        await database.close()

    asyncio.run(seed())
    callsigns, feedback = _load_protected_plane_keys(path)
    assert callsigns == {"THY1"} and feedback == {"kept"}
    assert _prune_notification_db(path, tier="healthy", now_ts=time.time(), feedback_notif_ids=feedback) == 1
    left = {r[0] for r in sqlite3.connect(path).execute("SELECT doc_key FROM plane_documents")}
    assert left == {"kept", "new"}


def test_registration_and_operator_are_read() -> None:
    from app.aircraft.providers import parse_local_receiver_response

    ac = parse_local_receiver_response({"now": time.time(), "aircraft": [
        {"hex": "4baa01", "flight": "THY1", "lat": 41.0, "lon": 29.0, "seen_pos": 0.5, "t": "A388", "r": "tc-abc", "ownOp": "Turkish Airlines"},
    ]})[0]
    assert (ac.registration, ac.operator) == ("TC-ABC", "Turkish Airlines")


def test_worker_records_passes_for_the_pattern_engine(tmp_path: Path, monkeypatch) -> None:
    from app.intelligence import next60_engine_v61 as engine
    from app.worker import passes

    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    region = SimpleNamespace(key="area-1", latitude=41.0, longitude=29.0, users=[{"location": {"latitude": 41.0, "longitude": 29.0}}])

    async def scenario() -> None:
        now = time.time()
        for seconds in (0, 60):  # overhead, and a minute later on its way out
            planes = [_aircraft("aaaaaa"), _aircraft("bbbbbb", "")]
            for plane in planes:
                plane.longitude += seconds * 0.0018
            passes.record_passes(region, planes, now + seconds)
            await passes._writer

    asyncio.run(scenario())
    rows = sqlite3.connect(engine.pass_db_path()).execute("SELECT callsign, altitude_m, km FROM place_passes").fetchall()
    assert rows == [("THY1", 3000.0, 0.0)]


def test_cached_clouds_are_readable(monkeypatch) -> None:
    from app.intelligence import weather_visibility_v61 as weather
    from app.intelligence.solar_conditions import cached_cloud_cover_pct

    monkeypatch.setitem(weather._CELL_CACHE, (41.0, 29.0), (time.monotonic() + 60, SimpleNamespace(cloud_cover_total_pct=73.0)))
    assert cached_cloud_cover_pct(41.04, 29.04) == 73.0
    monkeypatch.setitem(weather._CELL_CACHE, (41.0, 29.0), (time.monotonic() - 1, SimpleNamespace(cloud_cover_total_pct=73.0)))
    assert cached_cloud_cover_pct(41.04, 29.04) is None


def test_root_admin_can_run_the_storage_protocol(monkeypatch) -> None:
    from app.admin import v36_routes

    async def actor(request):
        return {"root": True, "kind": "root", "user_id": None}

    async def audit(*args, **kwargs):
        return None

    monkeypatch.setattr(v36_routes, "get_admin_actor", actor)
    monkeypatch.setattr(v36_routes, "_audit", audit)
    monkeypatch.setattr("app.storage_protocol_v61.enforce_storage_protocol", lambda: {"tier": "healthy", "evicted_plane_rows": 0})
    assert asyncio.run(v36_routes.admin_storage_protocol_run_v61(SimpleNamespace()))["ok"] is True


def test_airport_replay_scenario_runs() -> None:
    from app.private_ai_ops_v63.replay_simulator import ReplayScenario, _evaluate_single_scenario

    result = _evaluate_single_scenario(ReplayScenario(
        scenario_kind="airport_arrival", expected_notify=True, initial_distance_km=12.0, altitude_agl_m=700.0, ground_speed_kts=150.0,
    ))
    assert result["detail"].startswith("class=")
