"""Failing proofs for Next 60, the route archive and the public API. Each test asserts the correct behaviour."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import random
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.aircraft.models import NormalizedAircraft
from app.bot import next60 as bot_next60
from app.intelligence import next60_desk
from app.intelligence import next60_engine_v61 as engine
from app.intelligence import route_oracle_client_v68 as archive
from app.intelligence.next60_passes import Pass, PassRecorder, save_passes, spot_key
from app.intelligence.route_history import AirportInfo, FlightRouteInfo
from app.intelligence.route_oracle_fallback_v68 import LocalRegionalRouteFallback
from app.intelligence.trajectory import HistorySample, haversine_km
from app.route_oracle.geo_math import bearing_deg, destination_point
from app.route_oracle.index_store import RouteIndexStore
from app.route_oracle.ingestor import StreamingArchiveIngestor
from app.route_oracle.models import FlightLeg, Next60CorridorCadence, RouteOracleQuery, TracePoint
from app.route_oracle.oracle_engine import RouteOracleEngine
from app.v7 import auth_routes, live_bridge, public_api_v1, user_routes
from app.v7.db import utc_now_iso, v7_db
from app.v7.security import auth_rate_limiter

ALL = {"selected_categories": ["All Aircraft"], "custom_aircraft": [], "disabled_types": []}
HOME = (51.5007, -0.1246)


# ── helpers ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def lab(tmp_path, monkeypatch):
    """An empty pass store, empty caches and no live traffic for every test."""
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path / "lab"))
    for memory in (engine._adsb_cache, engine._members, engine._places, engine._ways_on, public_api_v1._forecasts, auth_rate_limiter):
        memory.clear()
    public_api_v1.public_rate_limiter.reset()
    yield tmp_path / "lab"
    for memory in (engine._adsb_cache, engine._members, engine._places, public_api_v1._forecasts):
        memory.clear()
    public_api_v1.public_rate_limiter.reset()


@pytest.fixture
def sky(monkeypatch):
    """The live aircraft that the flight-data source reports to Next 60."""
    aircraft: list = []

    async def _regional(*_a, **_k):
        return list(aircraft)

    monkeypatch.setattr(engine, "_regional_live_aircraft", _regional)
    return aircraft


@pytest.fixture
def site(tmp_path):
    """The web routes of this area with one signed-in user."""
    original = v7_db.path
    v7_db.reconfigure(tmp_path / "v7.db")
    v7_db.initialize()
    app = FastAPI()
    app.include_router(auth_routes.router, prefix="/api/v7")
    app.include_router(user_routes.router, prefix="/api/v7")
    app.include_router(public_api_v1.router)
    try:
        with TestClient(app) as client:
            boot = client.post(
                "/api/v7/auth/bootstrap-owner",
                json={"email": "spotter@example.com", "username": "spotter", "password": "StrongPassword123!", "timezone": "UTC"},
            )
            assert boot.status_code == 201, boot.text
            client.headers["X-CSRF-Token"] = boot.json()["csrf_token"]
            yield client
    finally:
        v7_db.reconfigure(original)


def _place(client: TestClient, latitude: float = HOME[0], longitude: float = HOME[1], **filters) -> dict:
    created = client.post(
        "/api/v7/me/profiles",
        json={"name": "Home", "latitude": latitude, "longitude": longitude, "radius_km": 15.0, "filter": {**ALL, **filters}},
    )
    assert created.status_code == 201, created.text
    return created.json()["profile"]


def _plane(icao: str, callsign: str, **over) -> SimpleNamespace:
    base = dict(
        has_position=True, icao24=icao, callsign=callsign, aircraft_type="A320", latitude=HOME[0], longitude=HOME[1],
        altitude=3000.0, ground_speed=250.0, velocity=128.0, heading=0.0, vertical_rate_mps=0.0, position_age_s=0.0,
        registration="", operator="", display_type="A320", source="adsb.fi",
    )
    return SimpleNamespace(**{**base, **over})


def _passes(callsign: str, moments, place=HOME, *, kind: str = "A320", km: float = 1.0, bearing: float = 0.0, **more) -> None:
    """Store earlier passes of one flight ``km`` away from a place, as the alert loop does."""
    lat, lon = destination_point(*place, bearing, km)
    save_passes((spot_key(*place), Pass(callsign, at.timestamp(), km, lat, lon, aircraft_type=kind, **more)) for at in moments)


def _archive_client(handler, tmp_path, **fallback) -> archive.RouteOracleClient:
    return archive.RouteOracleClient(
        base_url="https://archive.test",
        fallback=LocalRegionalRouteFallback(root_dir=tmp_path / "archive", **fallback),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def _longest_hold(work) -> float:
    """Longest stretch of processor time the event loop spent without letting anything else run."""
    longest, done = 0.0, False

    async def beat() -> None:
        nonlocal longest
        last = time.thread_time()
        while not done:
            await asyncio.sleep(0.002)
            now = time.thread_time()
            longest, last = max(longest, now - last), now

    task = asyncio.create_task(beat())
    await asyncio.sleep(0.01)
    try:
        await work
    finally:
        done = True
        await task
    return longest


# ── the list on the website ──────────────────────────────────────────────────


def test_next60_1_a_plane_stays_listed_until_it_has_passed(site, monkeypatch):
    """The alert goes out minutes before the plane arrives and stores a "spotted" row at that moment."""
    _place(site)
    now = datetime.now(timezone.utc)
    state = {
        "aircraft_icao24": "4bb0e6", "route_callsign": "THY354", "aircraft_type": "A359", "active": True, "stage": "prepare",
        "time_to_cpa_s": 240.0, "prediction_at": now, "projected_closest_km": 2.4, "confidence": "High",
    }

    async def _live(_user, at):
        return [bot_next60._live_state_doc(state, at)]

    monkeypatch.setattr(bot_next60, "_live_docs", _live)
    monkeypatch.setattr(engine, "build_next60_engine_docs_for_location", AsyncMock(return_value=[]))
    listed = lambda: [row["callsign"] for row in site.get("/api/v7/me/next60").json()["rows"]]  # noqa: E731
    assert listed() == ["THY354"]

    user = v7_db.fetch_one("SELECT id FROM users")["id"]
    with v7_db.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) "
            "VALUES ('phone', ?, 'https://push.example/1', 'p', 'a', 1, ?, ?)",
            (user, utc_now_iso(), utc_now_iso()),
        )
    for store in (live_bridge._recorded_pass_keys, live_bridge._dispatched_push_keys, live_bridge._dispatched_icao_cooldown):
        store.clear()
    monkeypatch.setattr(live_bridge.notification_dispatcher, "dispatch_to_user", AsyncMock(return_value={"total_delivered": 1}))
    live_bridge.load_active_v7_monitor_users(db=v7_db)
    asyncio.run(live_bridge.dispatch_v7_approach_notification(
        live_bridge.v7_synthetic_user_id(user), _plane("4bb0e6", "THY354", aircraft_type="A359"),
        SimpleNamespace(projected_closest_km=2.4, time_to_cpa_s=240.0, state="Approaching", confidence="High"),
        "prepare", "alert-1", None, db=v7_db,
    ))
    assert listed() == ["THY354"], "the plane is still four minutes away, but the page no longer lists it"


async def _signed_in(place=HOME, **filters) -> SimpleNamespace:
    """A user with a place, for calling a route without the web server around it."""
    now = utc_now_iso()
    with v7_db.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) "
            "VALUES ('u1', 'a@example.com', 'a', 'hash', 'user', 1, ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO user_profiles (id, user_id, name, is_active, latitude, longitude, radius_km, filter_json, rules_json, "
            "notifications_enabled, created_at, updated_at) VALUES ('p1', 'u1', 'Home', 1, ?, ?, 15.0, "
            "'{\"selected_categories\":[\"All Aircraft\"]}', '{}', 1, ?, ?)", (*place, now, now),
        )
    return SimpleNamespace(user_id="u1", user={})


@pytest.fixture
def database(tmp_path):
    original = v7_db.path
    v7_db.reconfigure(tmp_path / "v7.db")
    v7_db.initialize()
    yield v7_db
    v7_db.reconfigure(original)


async def test_next60_4_account_forecasts_are_shared_or_limited(database, monkeypatch):
    """The public address computes one forecast per place and two at a time. The page every user keeps open does neither."""
    user = await _signed_in()
    running = most = started = 0

    async def _forecast(**_k):
        nonlocal running, most, started
        running, started = running + 1, started + 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        return []

    monkeypatch.setattr(engine, "build_next60_engine_docs_for_location", _forecast)
    monkeypatch.setattr(bot_next60, "_live_docs", AsyncMock(return_value=[]))
    await asyncio.gather(*(user_routes.get_my_next60(profile_id="", ctx=user) for _ in range(20)))
    assert most <= 4, f"{most} identical forecasts ran side by side ({started} computed for 20 requests)"


async def test_next60_5_the_list_does_not_search_all_aircraft_again_for_every_row(database, monkeypatch):
    """Thirty watched areas hold about 12,000 aircraft. Every row of one answer walks through all of them."""
    user = await _signed_in()
    until = time.monotonic() + 45.0
    for area in range(30):
        engine._adsb_cache[(float(area), 0.0)] = (until, [_plane(f"{area:02x}{n:04x}", f"T{area}X{n}") for n in range(400)])
    now = datetime.now(timezone.utc)
    rows = [
        {"callsign": f"UAL{n}", "aircraft_icao24": "", "aircraft_type": "B738", "predicted_cpa_at": now + timedelta(minutes=5 + n),
         "predicted_closest_km": 3.0, "source": "seasonal_pattern"}
        for n in range(24)
    ]
    monkeypatch.setattr(engine, "build_next60_engine_docs_for_location", AsyncMock(return_value=rows))
    monkeypatch.setattr(bot_next60, "_live_docs", AsyncMock(return_value=[]))
    used = time.thread_time()
    answer = await user_routes.get_my_next60(profile_id="", ctx=user)
    used = time.thread_time() - used
    assert answer["count"] == 24
    assert used < 0.06, f"one answer held the event loop for {used * 1000:.0f} ms"


def test_next60_13_an_old_sighting_is_not_mixed_with_todays_aircraft_of_the_same_number(site):
    """A daily flight has the same number every day but rarely the same aircraft."""
    _place(site)
    seen = site.post("/api/v7/me/passes", json={
        "icao_hex": "4BB0E6", "callsign": "THY354", "registration": "TC-LGA", "aircraft_type": "A359", "cpa_km": 2.3, "min_alt_ft": 10500,
    }).json()["pass"]
    other = _plane("4ba9f1", "THY354", aircraft_type="B38M", registration="TC-LCA", altitude=11000.0, ground_speed=455.0)
    engine._adsb_cache[(51.5, 0.0)] = (time.monotonic() + 45.0, [other])  # it flies where the user lives
    plane = site.get("/api/v7/me/plane-info", params={"pass_id": seen["id"]}).json()["plane"]
    told = {k: plane[k] for k in ("icao_hex", "aircraft_type", "registration", "is_live", "altitude_ft", "ground_speed_kt")}
    assert told == {
        "icao_hex": "4BB0E6", "aircraft_type": "A359", "registration": "TC-LGA", "is_live": False, "altitude_ft": 10500, "ground_speed_kt": None,
    }


def test_next60_14_a_failed_forecast_is_not_shown_as_a_quiet_sky(site, monkeypatch, caplog):
    _place(site)
    monkeypatch.setattr(engine, "build_next60_engine_docs_for_location", AsyncMock(side_effect=RuntimeError("pass store is damaged")))
    monkeypatch.setattr(bot_next60, "_live_docs", AsyncMock(return_value=[]))
    with caplog.at_level(logging.DEBUG):
        answer = site.get("/api/v7/me/next60")
    told_user = answer.status_code >= 500 or any(k in answer.json() for k in ("error", "failed", "degraded", "incomplete", "unavailable"))
    told_owner = any(r.levelno >= logging.WARNING and not r.name.startswith("httpx") for r in caplog.records)
    assert told_user or told_owner, "the page says nothing is coming, and the log has no trace of the failure"


def test_next60_15_a_place_with_only_own_types_lists_only_those(site, sky, monkeypatch):
    """"Always include these types" with no group chosen is a valid choice, and alerts follow it."""
    _place(site, selected_categories=[], custom_aircraft=["A388"])
    monkeypatch.setattr(bot_next60, "_live_docs", AsyncMock(return_value=[]))
    for n, (callsign, kind) in enumerate((("UAE1", "A388"), ("BAW2", "A320"), ("RYR3", "B738"))):
        lat, lon = destination_point(*HOME, 90.0 * n, 60.0)
        sky.append(_plane(f"40000{n}", callsign, aircraft_type=kind, latitude=lat, longitude=lon, heading=bearing_deg(lat, lon, *HOME)))
    listed = {row["callsign"] for row in site.get("/api/v7/me/next60").json()["rows"]}
    assert listed == {"UAE1"}


# ── the forecast itself ──────────────────────────────────────────────────────


async def test_next60_3_a_forecast_at_a_busy_place_does_not_freeze_the_server(sky):
    """700 flights a day within 15 km is about half of what a large airport handles."""
    now = datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc)
    rng, rows = random.Random(1), []
    for flight in range(700):
        usual = rng.uniform(5 * 3600, 23 * 3600)
        for day in range(0, 29):
            at = now.replace(hour=0) - timedelta(days=day) + timedelta(seconds=usual + rng.gauss(0, 400))
            if at < now and rng.random() < 0.75:
                rows.append((spot_key(*HOME), Pass(f"BAW{flight}", at.timestamp(), 3.0, HOME[0] + 0.02, HOME[1], 90.0, 900.0, "A320")))
    save_passes(rows)
    docs: list = []

    async def _forecast() -> None:
        docs.extend(await engine.build_next60_engine_docs_for_location(ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs=ALL, now=now))

    hold = await _longest_hold(_forecast())
    assert docs
    assert hold < 0.25, f"one forecast held the event loop for {hold:.2f} s without a break"


async def test_next60_6_neighbours_do_not_overwrite_each_others_passes(sky):
    """Two users 11 km apart. One flight passes both of them every day, less than 2 km from each."""
    south, north = (41.00, 29.00), (41.10, 29.00)
    now = datetime(2026, 6, 17, 13, 30, tzinfo=timezone.utc)
    recorder = PassRecorder()
    for day in range(10, 0, -1):
        for step in range(-16, 60):  # flying north at 250 m/s, one picture every 5 s
            lat, lon = destination_point(41.00, 29.005, 0.0, 1.25 * step)
            at = (now + timedelta(minutes=30, seconds=5 * step) - timedelta(days=day)).timestamp()
            plane = _plane("4bb001", "THY7AB", aircraft_type="A321", latitude=lat, longitude=lon, heading=0.0, ground_speed=486.0, timestamp=at)
            recorder.observe([(*south, 10.0), (*north, 10.0)], [plane], at)
    listed = {}
    for name, home in (("south", south), ("north", north)):
        docs = await engine.build_next60_engine_docs_for_location(ulat=home[0], ulon=home[1], radius=10.0, prefs=ALL, now=now)
        listed[name] = [d["callsign"] for d in docs]
    assert listed == {"south": ["THY7AB"], "north": ["THY7AB"]}


async def test_next60_7_archive_flights_follow_the_users_choice_of_aircraft(sky, monkeypatch):
    """Somebody who only wants military aircraft is told about every airliner the archive knows."""
    usual = Next60CorridorCadence("BAW117", "EGLL", "KJFK", 2.0, 1500.0, 3.0, 9, "30d", "Historical corridor cadence")
    monkeypatch.setattr(engine.route_oracle_client, "project_next60", AsyncMock(return_value=([], [usual])))
    docs = await engine.build_next60_engine_docs_for_location(
        ulat=HOME[0], ulon=HOME[1], radius=15.0, now=datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc),
        prefs={"selected_categories": ["Military"], "custom_aircraft": [], "disabled_types": []},
    )
    assert [d["callsign"] for d in docs] == []


async def test_next60_12_usual_times_follow_the_clock_change(sky):
    """London, two days after the clocks went back. The flight passes at 10:00 local time, before and after."""
    now = datetime(2026, 10, 27, 9, 30, tzinfo=timezone.utc)
    change = datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc)
    days = [now.replace(hour=10, minute=0) - timedelta(days=d) for d in range(1, 28)]
    _passes("BAW10K", [at if at > change else at - timedelta(hours=1) for at in days])
    docs = await engine.build_next60_engine_docs_for_location(ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs=ALL, now=now)
    expected = {d["callsign"]: round((d["predicted_cpa_at"] - now).total_seconds() / 60) for d in docs}
    assert expected.get("BAW10K") is not None, "due in 30 minutes, but not listed"
    assert 20 <= expected["BAW10K"] <= 40


def test_next60_18_muted_types_do_not_push_wanted_planes_off_the_list(site, monkeypatch):
    """Muting common jets is what a busy place needs. The forecast keeps its first 24 rows before the mute is applied."""
    _place(site, disabled_types=["B738"])
    now = datetime.now(timezone.utc)
    for n in range(24):
        _passes(f"RYR{n}", [now + timedelta(minutes=8 + n) - timedelta(days=d) for d in range(1, 9)], kind="B738")
    _passes("UAE1", [now + timedelta(minutes=45) - timedelta(days=d) for d in range(1, 9)], kind="A388")
    monkeypatch.setattr(engine, "_regional_live_aircraft", AsyncMock(return_value=[]))
    monkeypatch.setattr(bot_next60, "_live_docs", AsyncMock(return_value=[]))
    listed = [row["callsign"] for row in site.get("/api/v7/me/next60").json()["rows"]]
    assert listed == ["UAE1"], "the A380 in 45 minutes is missing"


# ── the route archive ────────────────────────────────────────────────────────


async def test_next60_2_one_failed_archive_request_does_not_leave_a_download_running(tmp_path, monkeypatch):
    """The stand-in archive streams whole days of world traffic. One lost request starts it, and nothing stops it."""
    monkeypatch.setattr(StreamingArchiveIngestor, "_run_loop", lambda self: self._stop_event.wait())
    answers = iter([503, 200, 200, 200])
    client = _archive_client(lambda _r: httpx.Response(next(answers), json={"projections": [], "cadences": []}), tmp_path)
    ask = lambda: client.project_next60(  # noqa: E731
        user_lat=HOME[0], user_lon=HOME[1], alert_radius_km=15.0, now_utc=time.time(), aircraft_list=[]
    )
    try:
        for _ in range(4):
            await ask()
        assert client.circuit_state == "CLOSED"
        assert client._fallback.status().get("ingestor", {}).get("running") in (None, False), (
            "the archive has answered three times since, but the download still runs"
        )
    finally:
        client._fallback.pause()


def _leg(callsign: str, start: datetime) -> FlightLeg:
    """A flight that passes 1 km north of HOME on its way east."""
    points = []
    for k in range(13):
        lat, lon = destination_point(HOME[0] + 0.009, HOME[1], 90.0, 5.0 * (k - 6))
        points.append(TracePoint(start.timestamp() + 40.0 * k, lat, lon, 5000.0, 243.0, 90.0, 0.0))
    lats, lons = [p.latitude for p in points], [p.longitude for p in points]
    return FlightLeg(
        leg_id=f"{callsign}-{start:%Y%m%d}", utc_date=f"{start:%Y-%m-%d}", callsign=callsign, origin_icao="EGLL", dest_icao="EHAM",
        start_ts=points[0].timestamp, end_ts=points[-1].timestamp, min_lat=min(lats), max_lat=max(lats), min_lon=min(lons),
        max_lon=max(lons), iata_season="summer", dominant_heading_sector="E", wind_regime="CALM", points=points,
    )


def test_next60_8_the_archive_knows_the_morning_flights_of_a_busy_place(tmp_path, flights=250):
    """Only the last 180 flights of each UTC day are read, so the rest of the day looks empty."""
    now = datetime(2026, 6, 17, 5, 0, tzinfo=timezone.utc)
    store = RouteIndexStore(tmp_path / "index")
    for day in range(1, 5):
        date = now.replace(hour=0) - timedelta(days=day)
        legs = [_leg("EXS30", date + timedelta(hours=5, minutes=30))]
        legs += [_leg(f"BAW{n}", date + timedelta(hours=6, seconds=250 * n)) for n in range(flights - 1)]
        store.write_day_partition(f"{date:%Y-%m-%d}", legs, reference_utc=now)
    _, usual = RouteOracleEngine(store).project_next60_batch(
        user_lat=HOME[0], user_lon=HOME[1], alert_radius_km=15.0, now_utc=now.timestamp(), aircraft_list=[], include_corridor_cadence=True,
    )
    assert "EXS30" in {c.callsign for c in usual}, "it has passed at 05:30 on every recorded day"


async def test_next60_9_a_short_archive_outage_is_not_remembered_for_an_hour(tmp_path):
    answers = iter([503, 200])
    row = {"at": time.time() - 86400.0, "km": 1.2}
    client = _archive_client(lambda _r: httpx.Response(next(answers), json={"passes": {"THY354": [row]}}), tmp_path, auto_start_ingestor=False)
    ask = lambda: client.passes_near(["THY354"], user_lat=HOME[0], user_lon=HOME[1], radius_km=15.0, now_utc=time.time())  # noqa: E731
    await ask()
    assert (await ask()).get("THY354") == [row], "the archive is back, but its answer is not asked for again"


def _question(icao: str, distance_km: float = 40.0) -> RouteOracleQuery:
    lat, lon = destination_point(*HOME, 0.0, distance_km)
    return RouteOracleQuery(
        callsign=f"T{icao.upper()}", icao24=icao, now_utc=time.time(), latitude=lat, longitude=lon, altitude_ft=9000.0, ground_speed_kt=250.0,
        track_deg=180.0, vertical_rate_fpm=0.0, user_lat=HOME[0], user_lon=HOME[1], alert_radius_km=15.0, live_eta_to_cpa_s=300.0,
        live_eta_to_radius_s=200.0, live_projected_cpa_km=1.0, live_current_distance_km=distance_km,
    )


async def test_next60_10_aircraft_that_vanish_do_not_use_up_the_searches(tmp_path):
    """A search leaves the list only when the same aircraft is asked about again."""

    async def _slow(_request):
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"action": "ALLOW", "callsign": "X"})

    client = _archive_client(_slow, tmp_path)
    for n in range(64):
        first = await client.poll_or_start_evaluation(user_id=1, query=_question(f"40{n:04x}"), inline_wait_s=0.0)
        assert first.status == "PENDING"
    await asyncio.sleep(0.5)  # all are answered, but the aircraft have left coverage and nobody asks again
    fresh = await client.poll_or_start_evaluation(user_id=1, query=_question("4ca001"), inline_wait_s=1.0)
    assert fresh.status == "READY", f"no search is running, but a new one is refused ({fresh.status})"


@pytest.fixture
def alert_round(monkeypatch):
    """The real per-user step of the alert loop. Storage, prediction and the checks around the archive are replaced."""
    from app.intelligence.route_history import RouteGateResult
    from app.worker import monitor

    class _States:
        async def find_one(self, *_a, **_k):
            return None

        async def update_one(self, *_a, **_k):
            return None

    async def _nothing(*_a, **_k):
        return None

    async def _gate(ac, *_a, **_k):
        return RouteGateResult(False, ac.callsign, "clear")

    prediction = SimpleNamespace(
        stale=False, already_passed=False, state="Approaching", current_distance_km=40.0, projected_closest_km=1.0,
        time_to_cpa_s=300.0, confidence="High", confidence_score=0.9, enters_alert_radius=True, turn_rate_deg_s=0.0,
        distance_trend_km_s=-0.1, path=[],
    )
    sample = HistorySample(
        timestamp=time.time(), latitude=HOME[0] + 0.36, longitude=HOME[1], altitude_m=3000.0, speed_kts=250.0, heading_deg=180.0,
        vertical_rate_mps=0.0, position_age_s=0.0,
    )
    monkeypatch.setattr(monitor, "get_db", lambda: {"approach_states": _States()})
    monkeypatch.setattr(monitor, "_history", SimpleNamespace(get=lambda _icao: [sample]))
    monkeypatch.setattr(monitor, "predict_trajectory", lambda *_a, **_k: prediction)
    monkeypatch.setattr(monitor, "live_flow", SimpleNamespace(refine=lambda pred, *_a, **_k: pred))
    monkeypatch.setattr(monitor.route_history_service, "evaluate", _gate)
    monkeypatch.setattr(
        monitor, "evaluate_pass_terrain_visibility", lambda **_k: SimpleNamespace(status="clear", reason_code="TERRAIN_CLEAR")
    )
    monkeypatch.setattr(monitor, "prepare_phase1_evaluation_context", lambda **_k: None)
    monkeypatch.setattr(monitor, "finalize_phase1_decision", lambda *_a, **_k: None)
    for name in ("_camera", "_environment", "send_or_update_approach"):
        monkeypatch.setattr(monitor, name, _nothing)
    return monitor


async def test_next60_17_a_slow_archive_does_not_hold_up_the_alert_round(tmp_path, monkeypatch, alert_round):
    """The round has 5 s for everybody. Each user and aircraft waits a quarter of a second, one after the other."""
    asked = []

    async def _slow(request):
        asked.append(request)
        await asyncio.sleep(2.0)
        return httpx.Response(200, json={"action": "ALLOW", "callsign": "X"})

    monkeypatch.setattr(alert_round, "route_oracle_client", _archive_client(_slow, tmp_path))
    aircraft = [_plane(f"40000{n}", f"BAW{n}", latitude=HOME[0] + 0.36, heading=180.0) for n in range(3)]
    started = time.monotonic()
    for user in (1, 2):
        await alert_round._match_user_aircraft(
            {"user_id": user, "location": {"latitude": HOME[0] + 0.01 * user, "longitude": HOME[1], "radius_km": 15.0}, "preferences": ALL,
             "admin_control": {}},
            aircraft, {},
        )
    spent = time.monotonic() - started
    await asyncio.sleep(0.05)
    assert len(asked) == 6
    assert spent < 0.75, f"2 users with 3 approaching aircraft waited {spent:.1f} s for the archive"


async def test_next60_19_archive_requests_share_one_connection(tmp_path, monkeypatch):
    """A new client loads the certificate list (10 ms on the event loop) and shakes hands with the server again."""
    made = 0

    class _Client(httpx.AsyncClient):
        def __init__(self, **options):
            nonlocal made
            made += 1
            answer = httpx.Response(200, json={"projections": [], "cadences": []})
            super().__init__(transport=httpx.MockTransport(lambda _r: answer), **options)

    monkeypatch.setattr(archive.httpx, "AsyncClient", _Client)
    client = archive.RouteOracleClient(
        base_url="https://archive.test", fallback=LocalRegionalRouteFallback(root_dir=tmp_path / "archive", auto_start_ingestor=False)
    )
    for _ in range(5):
        await client.project_next60(user_lat=HOME[0], user_lon=HOME[1], alert_radius_km=15.0, now_utc=time.time(), aircraft_list=[])
    assert made <= 1, f"{made} clients were built for 5 requests"


# ── the public address ───────────────────────────────────────────────────────


async def test_next60_11_a_public_forecast_that_waits_is_not_started_again(monkeypatch):
    """A few forecasts run at a time. One that waited longer than 30 s for its turn was queued again by the next caller."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(next60_desk, "time", SimpleNamespace(monotonic=lambda: clock.now))
    free, computed = asyncio.Event(), []

    async def _forecast(*, ulat, **_k):
        computed.append(ulat)
        await free.wait()
        return []

    monkeypatch.setattr(engine, "build_next60_engine_docs_for_location", _forecast)
    ask = lambda lat: asyncio.create_task(public_api_v1._shared_forecast(lat, 0.0, 20.0))  # noqa: E731
    callers = [ask(1.0), ask(2.0), ask(3.0)]
    await asyncio.sleep(0.01)
    for _ in range(3):
        clock.now += 31.0
        callers.append(ask(3.0))
        await asyncio.sleep(0.01)
    free.set()
    await asyncio.gather(*callers)
    assert computed.count(3.0) == 1, f"the same place was computed {computed.count(3.0)} times"


def test_next60_20_public_answers_do_not_give_away_where_a_user_lives(monkeypatch):
    """Next 60 asks for a circle around the exact place, and /overhead shows anybody which aircraft came back."""
    home = (51.4321, -0.3217)
    rng = random.Random(7)
    traffic = {
        f"{n:06x}": NormalizedAircraft(
            icao24=f"{n:06x}", callsign=f"T{n}", latitude=home[0] + rng.uniform(-4, 4), longitude=home[1] + rng.uniform(-6, 6),
            altitude=3000.0, velocity=128.0, heading=0.0, timestamp=time.time(), source="adsb.fi",
        )
        for n in range(1500)
    }

    class _Source:
        async def take_turn(self, *_a):
            return True

        async def get_aircraft_in_area(self, latitude, longitude, radius_nm):
            return [a for a in traffic.values() if haversine_km(latitude, longitude, a.latitude, a.longitude) <= radius_nm * 1.852]

    class _Manager:
        adsb_fi, shared_picture = _Source(), None

        async def answer(self, _source, question):
            return await question

        async def query_providers(self, *, latitude, longitude, radius_nm, priority):
            near = await self.adsb_fi.get_aircraft_in_area(latitude, longitude, radius_nm)
            return near, {"adsb.fi": near}

    manager = _Manager()
    monkeypatch.setattr("app.worker.monitor.get_provider_manager", lambda: manager)
    asyncio.run(engine._regional_live_aircraft(*home, 15.0))  # what opening the page does

    # A stranger without an account: 100 questions, 120 a minute are allowed. Where all aircraft are, any public tracker shows.
    app = FastAPI()
    app.include_router(public_api_v1.router)
    shown = {}
    with TestClient(app) as stranger:
        for y in range(10):
            for x in range(10):
                answer = stranger.get("/api/v1/overhead", params={"lat": 47.0 + y, "lon": -6.75 + 1.5 * x, "radius_km": 80})
                assert answer.status_code == 200
                for row in answer.json()["aircraft"]:
                    ac = traffic[row["icao_hex"].lower()]
                    shown[ac.icao24] = (ac.latitude, ac.longitude)
    assert shown, "the answers are empty, so this proves nothing"
    # The middle of a circle is the point whose farthest member is nearest.
    farthest = lambda c: max(haversine_km(*c, *p) for p in shown.values())  # noqa: E731
    middle, step = (51.5, 0.0), 0.5
    while step > 0.001:
        better = min(((middle[0] + y * step, middle[1] + x * step) for y in (-1, 0, 1) for x in (-1, 0, 1)), key=farthest)
        middle, step = (better, step) if farthest(better) < farthest(middle) else (middle, step / 2)
    miss = haversine_km(*middle, *home)
    assert miss > 5.0, f"without an account, the user's home is found to within {miss:.1f} km"


async def test_next60_21_a_flight_that_has_landed_is_not_listed_as_departing(sky, monkeypatch):
    """Central London lies under the approach to Heathrow. Today this flight landed from the west instead."""
    route = FlightRouteInfo(
        "BAW123", "KJFK-EGLL", True, origin=AirportInfo(icao="KJFK", iata="JFK", latitude=40.6398, longitude=-73.7789),
        destination=AirportInfo(icao="EGLL", iata="LHR", latitude=51.4706, longitude=-0.4619),
    )
    monkeypatch.setattr(engine.route_history_service, "resolve_route", AsyncMock(return_value=route))
    now = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)
    _passes("BAW123", [now - timedelta(days=day, minutes=5) for day in range(1, 11)], km=2.5, bearing=180.0, course=268.0, altitude_m=750.0)
    sky.append(_plane("400abc", "BAW123", latitude=51.4706, longitude=-0.4619, altitude=25.0, ground_speed=12.0, heading=90.0))
    docs = await engine.build_next60_engine_docs_for_location(ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs=ALL, now=now)
    assert [(d["callsign"], d["source_detail"]) for d in docs] == []


async def test_next60_22_the_forecast_does_not_depend_on_where_midnight_utc_falls(sky, monkeypatch, tmp_path):
    """00:30 UTC is the afternoon in California and the morning in Japan.

    A place under an approach: one flight in four comes every day, the others only when traffic lands from this side, as it did
    yesterday. Today it does not, and none of them came in the last three hours. The same traffic must give the same list at noon
    and just after midnight UTC.
    """
    listed = {}
    for name, now in (
        ("noon", datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc)), ("after midnight", datetime(2026, 6, 17, 0, 30, tzinfo=timezone.utc)),
    ):
        monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path / name))
        for n in range(24):
            always, usual = n % 4 == 0, now + timedelta(minutes=10 * n - 175)
            _passes(f"{'ALL' if always else 'WEST'}{n}", [
                usual - timedelta(days=day) for day in range(0, 21) if usual - timedelta(days=day) < now and (always or day % 3)
            ])
        docs = await engine.build_next60_engine_docs_for_location(ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs=ALL, now=now)
        listed[name] = sorted(d["callsign"] for d in docs)
    assert listed["noon"] == ["ALL20"]
    assert listed["after midnight"] == listed["noon"]


async def test_next60_23_a_route_lookup_that_takes_longer_is_not_thrown_away(sky, monkeypatch):
    """Next 60 waits 1.2 s for the destination of a departure, then cancels the lookup and starts it again on every refresh."""
    from app.intelligence import route_history
    from app.intelligence.route_guard import destination_resolver

    requests = []

    async def _service(request):
        requests.append(request)
        await asyncio.sleep(1.4)
        airport = lambda icao, iata, lat, lon: {"icao_code": icao, "iata_code": iata, "name": icao, "latitude": lat, "longitude": lon}  # noqa: E731
        return httpx.Response(200, json={"response": {"flightroute": {
            "callsign": "BAW55", "origin": airport("EGLL", "LHR", 51.4706, -0.4619), "destination": airport("EHAM", "AMS", 52.3086, 4.7639),
        }}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_service))
    monkeypatch.setattr(route_history, "get_http_client", AsyncMock(return_value=client))
    destination_resolver.clear()
    sky.append(_plane("400abd", "BAW55", latitude=51.4706, longitude=-0.4619, altitude=25.0, ground_speed=12.0, heading=90.0))
    ask = lambda: engine.build_next60_engine_docs_for_location(  # noqa: E731
        ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs=ALL, now=datetime.now(timezone.utc)
    )
    await ask()
    await asyncio.sleep(0.4)
    assert [d["callsign"] for d in await ask()] == ["BAW55"], f"the destination is still unknown after {len(requests)} lookups"


async def test_next60_24_after_a_runway_change_the_usual_flights_are_not_listed_all_day(sky):
    """A house under the approach. The wind has turned: 18 flights were due in the last three hours and none came."""
    now = datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc)
    for n in range(24):
        usual = now + timedelta(minutes=10 * n - 180)
        _passes(f"BAW{n}", [usual - timedelta(days=day) for day in range(1, 21) if day % 3])
    for n in range(20):  # the feed works: other flights were recorded 25 km away all the time, and some are in the air right now
        _passes(f"EZY{n}", [now - timedelta(minutes=9 * n + 1)], km=25.0)
        lat, lon = destination_point(*HOME, 18.0 * n, 60.0)
        sky.append(_plane(f"4001{n:02x}", f"EZY{n}", latitude=lat, longitude=lon, heading=(18.0 * n) % 360.0))
    docs = await engine.build_next60_engine_docs_for_location(ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs=ALL, now=now)
    assert [d["callsign"] for d in docs] == []


async def test_next60_25_a_narrow_choice_of_aircraft_does_not_make_a_rare_flight_look_daily(sky):
    """An A380 that comes every third day. Whoever watches everything is not shown it on the days between, as it should be.

    Whoever watches only the A380 is told it "passed on 7 of 7 recorded days": the days without it are not counted any more.
    """
    now = datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc)
    for n in range(8):  # ordinary daily flights, the first three of them already seen today
        usual = now + timedelta(minutes=7 * n - 25)
        _passes(f"BAW{n}", [usual - timedelta(days=day) for day in range(0 if n < 3 else 1, 21)])
    _passes("UAE1", [now + timedelta(minutes=30) - timedelta(days=day) for day in range(2, 21, 3)], kind="A388", course=180.0, altitude_m=900.0)

    async def ask(**choice):
        docs = await engine.build_next60_engine_docs_for_location(
            ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs={"selected_categories": [], "custom_aircraft": [], "disabled_types": [], **choice},
            now=now,
        )
        return {d["callsign"]: d["source_detail"] for d in docs}

    everything = await ask(selected_categories=["All Aircraft"])
    assert "BAW7" in everything and "UAE1" not in everything
    assert await ask(custom_aircraft=["A388"]) == {}


async def test_next60_26_too_many_requests_is_not_an_outage(tmp_path):
    """The archive server takes 180 requests a minute from one address (ops-route-oracle/server.py). Each user and aircraft pair
    asks every 15 s, so 45 pairs use that up. "Too many requests" then counts as an outage, and the archive is given up for two
    minutes, for everybody.
    """
    asked = 0

    def _limited(_request):
        nonlocal asked
        asked += 1
        if asked > 180:
            return httpx.Response(429, json={"detail": "Rate limit exceeded; retry shortly"})
        return httpx.Response(200, json={"action": "ALLOW", "callsign": "X"})

    client = _archive_client(_limited, tmp_path, auto_start_ingestor=False)
    for user in range(1, 101):  # one round of the alert loop: 100 users with two approaching aircraft each
        for n in range(2):
            question = _question(f"40000{n}")
            question.user_lat += 0.01 * user  # neighbours at the very same place would share the answers
            await client.poll_or_start_evaluation(user_id=user, query=question, inline_wait_s=0.5)
    assert 100 < asked <= 180, f"{asked} requests in one round, 180 a minute are allowed"
    assert client.circuit_state == "CLOSED", f"given up after {asked} requests"


async def test_next60_27_slow_forecasts_do_not_cut_the_alerts_off_from_the_archive(tmp_path):
    """Forecasts and alerts share one breaker. Three forecasts that take too long, and the alert loop gets no answers for two
    minutes, from an archive that answers its questions at once. In the live log it opened four times, each time without a reason,
    which is what a timeout looks like there.
    """

    def _slow_forecasts(request):
        if request.url.path.endswith("/next60-project"):
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(200, json={"action": "SUPPRESS_TURN_EXPECTED", "callsign": "X", "oracle_source": "homelab"})

    client = _archive_client(_slow_forecasts, tmp_path, auto_start_ingestor=False)
    for _ in range(3):
        await client.project_next60(user_lat=HOME[0], user_lon=HOME[1], alert_radius_km=15.0, now_utc=time.time(), aircraft_list=[])
    result = await client.poll_or_start_evaluation(user_id=1, query=_question("400001"), inline_wait_s=1.0)
    assert (result.decision.action, result.decision.oracle_source) == ("SUPPRESS_TURN_EXPECTED", "homelab")


async def test_next60_28_the_archive_is_asked_about_the_nearest_aircraft(sky, monkeypatch):
    """At most 60 aircraft are sent to it: the first 60 in the order of the source, not the 60 that would be here first."""
    asked = []

    async def _project(*, aircraft_list, **_k):
        asked.extend(a.callsign for a in aircraft_list)
        return [], []

    monkeypatch.setattr(engine, "route_oracle_client", SimpleNamespace(project_next60=_project, passes_near=AsyncMock(return_value={})))
    for n in range(80):  # all on a curved way in, which is what the archive is asked for; the last ones are the nearest
        lat, lon = destination_point(*HOME, 4.5 * n, 350.0 - 3.0 * n)
        sky.append(_plane(f"4002{n:02x}", f"EZY{n}", latitude=lat, longitude=lon, heading=(4.5 * n + 180.0 + 50.0) % 360.0))
    await engine.build_next60_engine_docs_for_location(ulat=HOME[0], ulon=HOME[1], radius=15.0, prefs=ALL, now=datetime.now(timezone.utc))
    missing = [f"EZY{n}" for n in range(79, 69, -1) if f"EZY{n}" not in asked]
    assert len(asked) == 60
    assert not missing, f"{len(missing)} of the 10 nearest aircraft were left out"


async def test_next60_29_old_answers_of_the_archive_are_dropped(tmp_path, monkeypatch):
    """An answer is good for 15 s. It is deleted only when the same aircraft is looked at again for the same user.

    A plane that lands within three minutes of its pass is not looked at again, so its answer stays in memory until the restart.
    """
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time, perf_counter=time.perf_counter))
    client = _archive_client(lambda _r: httpx.Response(200, json={"action": "ALLOW", "callsign": "X"}), tmp_path, auto_start_ingestor=False)
    for n in range(100):
        answer = await client.poll_or_start_evaluation(user_id=1, query=_question(f"{n:06x}"), inline_wait_s=1.0)
        assert answer.status == "READY"
        clock.now += 60.0
    assert len(client._cache) <= 10, f"{len(client._cache)} answers kept, one of them less than a minute old"


def test_next60_30_a_muted_type_stays_muted_when_the_type_is_found_out_later(site, sky, monkeypatch):
    """The archive does not know the type of a flight. The page looks for muted types first and fills in the type afterwards."""
    _place(site, disabled_types=["A320"])
    lat, lon = destination_point(*HOME, 270.0, 150.0)
    for n, (callsign, kind) in enumerate((("BAW117", "A320"), ("UAE1", "A388"))):
        sky.append(_plane(f"40011{n}", callsign, aircraft_type=kind, latitude=lat, longitude=lon, heading=60.0))
    engine._adsb_cache[(51.5, -2.25)] = (time.monotonic() + 45.0, list(sky))  # the picture that the forecast has just fetched
    usual = [Next60CorridorCadence(ac.callsign, "EGLL", "KJFK", 2.0, 1200.0, 3.0, 9, "30d", "Historical corridor cadence") for ac in sky]
    monkeypatch.setattr(engine, "route_oracle_client", SimpleNamespace(
        project_next60=AsyncMock(side_effect=lambda **k: ([], usual if k.get("include_corridor_cadence") else [])),
        passes_near=AsyncMock(return_value={}),
    ))
    monkeypatch.setattr(bot_next60, "_live_docs", AsyncMock(return_value=[]))
    listed = {row["callsign"]: row["aircraft_type"] for row in site.get("/api/v7/me/next60").json()["rows"]}
    assert listed == {"UAE1": "A388"}


_AFTER_THE_REAL_START = """
import asyncio, json, os, socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

def refuse(*_a, **_k):
    raise OSError("no network in this test")

socket.getaddrinfo = refuse
import app.community_main_v55  # the start file of the service; importing it starts nothing
from app import next60_outcomes_v55, operational_volume_v561 as store
from app.bot import next60
from app.intelligence import next60_engine_v61
from app.prediction_lab_files_v55 import write_evidence

class Rows:
    def __init__(self, rows): self.rows = rows
    def find(self, *_a, **_k): return self
    def limit(self, _n): return self
    async def find_one(self, *_a, **_k): return self.rows[0] if self.rows else None
    async def __aiter__(self):
        for row in self.rows: yield row

user, place = {"user_id": 1, "setup_complete": True}, {"user_id": 1, "latitude": 51.5, "longitude": -0.12, "radius_km": 15.0}
db = {"users": Rows([user]), "locations": Rows([place]), "flight_route_samples": Rows([]), "approach_states": Rows([])}
now, root = datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc), Path(os.environ["PREDICTION_LAB_ROOT"])

def fly(callsign, at):  # south to north over the house at 250 m/s, saved the way the alert loop saves it
    for s in range(-300, 301, 20):
        point = {"t": (at + timedelta(seconds=s)).timestamp(), "lat": 51.5 + s * 250 / 111195, "lon": -0.12, "alt": 3000.0}
        store._append_route_sample_sync(callsign, at.date().isoformat(), point, captured_at=at.timestamp(), aircraft_type="A320")

came = now - timedelta(seconds=1300)
fly("BAW117", came)
write_evidence({
    "kind": "next60_expectation", "captured_at": now - timedelta(hours=1), "user_id": 1, "callsign": "BAW117", "predicted_cpa_at": came,
    "window_start": came - timedelta(minutes=5), "window_end": came + timedelta(minutes=5), "prediction_horizon_s": 2300.0,
    "predicted_closest_km": 1.0, "confidence": "Low"}, root=root)
for day in (1, 2, 3):
    fly("UAE1", now + timedelta(minutes=30) - timedelta(days=day))

async def broken(*_a, **_k):
    raise RuntimeError("pass store is damaged")

async def main():
    checked = await next60_outcomes_v55.resolve_next60_outcomes(db, now=now, root=root)
    next60.get_db, next60_engine_v61.build_next60_engine_docs = lambda: db, broken
    listed = [d["callsign"] for d in await next60.build_next60_docs(1, now)]
    print(json.dumps({"forecasts that could be checked": checked["scoreable"], "listed when the engine fails": listed}))

asyncio.run(main())
"""


def test_next60_31_after_the_real_start_next60_reads_the_routes_that_are_recorded(tmp_path):
    """Routes moved from a database collection to a file. Installers in app/worker/__init__.py point Next 60 at the file, but the
    start file loads that package before the Next 60 modules: they find nothing to change and never try again. Under pytest the
    installers are off, so only a real start shows it.
    """
    tree = Path(engine.__file__).resolve().parents[2]
    done = subprocess.run(
        [sys.executable, "-c", _AFTER_THE_REAL_START], cwd=tmp_path, capture_output=True, text=True, timeout=90,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1",
             "PREDICTION_LAB_ROOT": str(tmp_path / "lab"), "V7_SQLITE_PATH": str(tmp_path / "v7.db"), "SQLITE_PATH": str(tmp_path / "pa.db")},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == {
        "forecasts that could be checked": 1, "listed when the engine fails": ["UAE1"],
    }
