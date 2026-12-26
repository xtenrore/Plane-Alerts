"""Next 60, the public address and what strangers may learn from it: what the first proofs did not cover."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import random
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.aircraft.filtering import filter_of
from app.aircraft.models import NormalizedAircraft
from app.bot import next60 as bot_next60
from app.intelligence import next60_engine_v61 as engine, next60_passes, next60_public_sky, weather_visibility_v61
from app.intelligence.next60_clock import LocalClock
from app.intelligence.next60_desk import Desk, NotNow
from app.intelligence.next60_passes import Pass, PassRecorder, passes_from_book, save_passes, spot_key
from app.intelligence.route_guard import destination_resolver
from app.intelligence.route_history import AirportInfo, FlightRouteInfo
from app.intelligence.trajectory import haversine_km
from app.next60_outcomes_v55 import resolve_next60_outcomes
from app.operational_volume_v561 import _append_route_sample_sync
from app.prediction_lab_files_v55 import write_evidence
from app.route_oracle.geo_math import destination_point
from app.v7 import auth_routes, live_bridge, public_api_v1, user_routes
from app.v7.db import v7_db
from app.v7.rarity import record_spotted_pass
from app.v7.security import auth_rate_limiter

LONDON, NEW_YORK, TOKYO, SYDNEY = (51.5007, -0.1246), (40.7128, -74.0060), (35.6895, 139.6917), (-33.8688, 151.2093)
ALL = {"selected_categories": ["All Aircraft"], "custom_aircraft": [], "disabled_types": []}


class World:
    """The one flight-data source, with a list of what it was asked."""

    def __init__(self, aircraft=()) -> None:
        self.aircraft, self.asked, self.answering = list(aircraft), [], True
        self.adsb_fi, self.shared_picture, self._type_cache = self, None, {}

    async def take_turn(self, *_a) -> bool:
        return self.answering

    async def get_aircraft_in_area(self, latitude, longitude, radius_nm):
        self.asked.append((latitude, longitude))
        return [ac for ac in self.aircraft if haversine_km(latitude, longitude, ac.latitude, ac.longitude) <= radius_nm * 1.852]

    async def answer(self, _source, question):
        return await question

    async def query_providers(self, *, latitude, longitude, radius_nm, priority):
        if not self.answering:
            return [], {}
        near = await self.get_aircraft_in_area(latitude, longitude, radius_nm)
        return near, {"adsb.fi": near}


@pytest.fixture
def world(monkeypatch):
    there = World()
    monkeypatch.setattr("app.worker.monitor.get_provider_manager", lambda: there)
    return there


def _forget() -> None:
    desks = (public_api_v1._forecasts, public_api_v1._airframes, public_api_v1._routes, public_api_v1._totals, next60_public_sky._pictures)
    for memory in (engine._adsb_cache, engine._members, engine._places, weather_visibility_v61._CELL_CACHE, *desks):
        memory.clear()
    public_api_v1.public_rate_limiter.reset()
    destination_resolver.clear()
    auth_rate_limiter.clear()
    engine._ways_on.clear()
    next60_public_sky._share._used_at = engine._share._used_at = float("-inf")
    engine.route_point_index.__init__()  # the recorded tracks of the test before


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path / "lab"))
    original = v7_db.path
    v7_db.reconfigure(tmp_path / "v7.db")
    v7_db.initialize()
    _forget()
    yield
    _forget()
    v7_db.reconfigure(original)


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(auth_routes.router, prefix="/api/v7")
    app.include_router(user_routes.router, prefix="/api/v7")
    app.include_router(public_api_v1.router)
    return app


@pytest.fixture
def member(monkeypatch):
    monkeypatch.setattr(bot_next60, "_live_docs", AsyncMock(return_value=[]))
    with TestClient(_app()) as client:
        boot = client.post("/api/v7/auth/bootstrap-owner", json={"email": "spotter@example.com", "username": "spotter", "password": "StrongPassword123!", "timezone": "UTC"})
        assert boot.status_code == 201, boot.text
        client.headers["X-CSRF-Token"] = boot.json()["csrf_token"]
        yield client


def _place(client, place=LONDON, **more) -> dict:
    made = client.post("/api/v7/me/profiles", json={"name": "Home", "latitude": place[0], "longitude": place[1], "radius_km": 15.0, "filter": ALL, **more})
    assert made.status_code == 201, made.text
    return made.json()["profile"]


def _aircraft(icao: str, callsign: str, latitude: float, longitude: float, **more) -> NormalizedAircraft:
    base = dict(altitude=10_000.0, velocity=230.0, heading=90.0, vertical_rate_mps=0.0, aircraft_type="A320", timestamp=time.time(), on_ground=False, source="adsb.fi")
    return NormalizedAircraft(icao24=icao, callsign=callsign, latitude=latitude, longitude=longitude, **{**base, **more})


def _user_id() -> str:
    return v7_db.fetch_one("SELECT id FROM users")["id"]


# ---- strangers learn nothing about the users -----------------------------------------------------------------


def _somebody_lives_at(place, monkeypatch, world: World) -> None:
    """Everything the server knows because of one user: pictures, clouds, a private pass, recorded flights, a route."""
    now = time.time()
    near = [_aircraft(f"{n:06x}", f"SEEN{n}", *destination_point(*place, 40.0 * n, 8.0 * n)) for n in range(1, 9)]
    engine._adsb_cache[(round(place[0] * 4) / 4, round(place[1] * 4) / 4)] = (time.monotonic() + 45.0, near)
    world.shared_picture = lambda *_a, **_k: list(near)
    weather_visibility_v61._CELL_CACHE[(round(place[0], 1), round(place[1], 1))] = (
        time.monotonic() + 3600.0, SimpleNamespace(cloud_cover_total_pct=97.0, wind_direction_deg=270.0, wind_speed_kmh=30.0),
    )
    with v7_db.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) VALUES ('u', 'u@example.com', 'u', 'x', 'user', 1, '', '')"
        )
    record_spotted_pass(user_id="u", icao_hex="4BB044", callsign="THY1", aircraft_type="A321", registration="TC-JVB", db=v7_db)
    for flight in range(12):
        for day in range(1, 8):
            at = now + 240.0 * (flight + 1) - 86400.0 * day
            save_passes([(spot_key(*place), Pass(f"USUAL{flight}", at, 1.0, place[0] + 0.009, place[1], 90.0, 900.0, "A320"))])
            for s in range(-300, 301, 20):
                lat, lon = destination_point(place[0] + 0.009, place[1], 90.0 if s > 0 else 270.0, abs(s) * 0.2)
                _append_route_sample_sync(f"USUAL{flight}", f"{datetime.fromtimestamp(at + s, timezone.utc):%Y-%m-%d}", {"t": at + s, "lat": lat, "lon": lon}, captured_at=at + s, aircraft_type="A320")
    engine.route_point_index.refresh(next60_passes.route_db_path())
    assert engine.route_point_index.recorded_flow()[1]
    london = AirportInfo("EGLL", "LHR", latitude=51.47, longitude=-0.46)
    monkeypatch.setattr(destination_resolver, "known", lambda _cs: FlightRouteInfo("THY1", "EGLL-LTFM", True, london, london))


QUESTIONS = (
    "/api/v1/overhead?lat={lat}&lon={lon}&radius_km=50", "/api/v1/next60?lat={lat}&lon={lon}&radius_km=20", "/api/v1/visibility?lat={lat}&lon={lon}",
    "/api/v1/aircraft/4BB044", "/api/v1/routes/THY1", "/api/v1/routes/SEEN1",
)


@pytest.mark.parametrize("place", (LONDON, NEW_YORK, TOKYO, SYDNEY))
def test_public_answers_are_the_same_whether_or_not_somebody_lives_there(world, monkeypatch, place):
    registers = []

    async def register(url, _allowance):
        registers.append(url)
        return {}

    monkeypatch.setattr(public_api_v1, "_ask_register", register)
    world.aircraft = [_aircraft("400001", "BAW1", *destination_point(*place, 270.0, 90.0)), _aircraft("400002", "BAW2", *destination_point(*place, 10.0, 30.0))]

    def ask() -> list:
        answers = []
        with TestClient(_app()) as stranger:
            for question in QUESTIONS:
                reply = stranger.get(question.format(lat=place[0], lon=place[1]))
                assert reply.status_code == 200, reply.text
                body = {k: v for k, v in reply.json().items() if k not in ("generated_at", "timestamp_utc", "solar_elevation_deg")}
                for row in [*body.get("aircraft", []), *body.get("rows", [])] if "icao_hex" not in body else []:
                    for moving in ("position_age_s", "distance_km", "eta_seconds", "predicted_cpa_at", "closest_km"):
                        row.pop(moving, None)
                answers.append((question, body, reply.headers.get("cache-control")))
        return answers

    nobody, asked_for_nobody, looked_up = ask(), list(world.asked), list(registers)
    assert nobody[0][1]["aircraft"] and nobody[1][1]["rows"], "the answers are empty, so this proves nothing"
    _forget()
    world.asked.clear()
    registers.clear()
    _somebody_lives_at(place, monkeypatch, world)
    assert ask() == nobody
    # An answer that was at hand already would come faster, which tells just as much.
    assert (world.asked, registers) == (asked_for_nobody, looked_up)


def test_the_totals_do_not_show_the_moment_of_an_alert(monkeypatch):
    with v7_db.connection(write=True) as conn:
        conn.execute("INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) VALUES ('u', 'u@example.com', 'u', 'x', 'user', 1, '', '')")
    with TestClient(_app()) as stranger:
        before = stranger.get("/api/v1/stats").json()
        record_spotted_pass(user_id="u", icao_hex="4BB044", callsign="THY1", aircraft_type="A388", db=v7_db)
        assert stranger.get("/api/v1/stats").json() == before


async def test_the_data_source_never_learns_where_a_user_lives(world):
    for place in (LONDON, NEW_YORK, TOKYO, SYDNEY):
        await engine._regional_live_aircraft(*place, 15.0)
        neighbour = place[0] + 0.01, place[1] + 0.01
        await engine._regional_live_aircraft(*neighbour, 15.0)
    assert world.asked == [next60_public_sky.tile_of(*place) for place in (LONDON, NEW_YORK, TOKYO, SYDNEY)]


async def test_a_pin_nearby_does_not_show_that_somebody_lives_there(world, monkeypatch):
    """Anybody may open an account and put a pin wherever they like."""
    now = datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc)
    for flight in range(6):
        save_passes((spot_key(*LONDON), Pass(f"BAW{flight}", (now + timedelta(minutes=8 * flight + 5) - timedelta(days=d)).timestamp(), 1.0, 51.51, -0.12)) for d in range(1, 15))

    async def listed(place):
        try:
            docs = await engine.build_next60_engine_docs_for_location(ulat=place[0], ulon=place[1], radius=15.0, prefs=ALL, now=now)
        except NotNow:
            docs = []
        return {doc["callsign"] for doc in docs}

    assert len(await listed(LONDON)) == 6
    for km in (0.05, 0.3, 2.0, 12.0):
        assert await listed(destination_point(*LONDON, 77.0, km)) == set(), f"a pin {km} km away knows the passes of this home"


def test_plane_info_does_not_tell_what_flies_near_other_people(member, world):
    _place(member, LONDON)
    engine._adsb_cache[(round(SYDNEY[0] * 4) / 4, round(SYDNEY[1] * 4) / 4)] = (time.monotonic() + 45.0, [_aircraft("7c0001", "QFA1", *SYDNEY)])
    engine._adsb_cache[(51.5, 0.0)] = (time.monotonic() + 45.0, [_aircraft("400001", "BAW1", 51.6, -0.1, altitude=3000.0)])
    ask = lambda hex_: member.get("/api/v7/me/plane-info", params={"icao_hex": hex_}).json()["plane"]  # noqa: E731
    assert ask("400001")["is_live"] is True and ask("400001")["altitude_ft"] == 9843
    assert ask("7C0001")["is_live"] is False and ask("7C0001")["altitude_ft"] is None


# ---- a rush of visitors --------------------------------------------------------------------------------------


def test_good_answers_may_be_kept_by_caches_and_carry_nothing_personal(world, monkeypatch):
    monkeypatch.setattr(public_api_v1, "_ask_register", AsyncMock(return_value={}))
    with TestClient(_app()) as stranger:
        for question in (*QUESTIONS, "/api/v1/stats"):
            reply = stranger.get(question.format(lat=51.5, lon=-0.12))
            assert reply.status_code == 200, reply.text
            assert reply.headers["cache-control"].startswith("public, max-age="), question
            assert not [name for name in reply.headers if name.startswith("x-ratelimit")], question
        for question in ("/api/v1/limits", "/api/v1/health"):
            reply = stranger.get(question)
            assert "public" not in reply.headers.get("cache-control", "") and "x-ratelimit-remaining-minute" in reply.headers


async def test_a_full_server_says_so_at_once(world, monkeypatch):
    release = asyncio.Event()

    async def _slow(**_k):
        await release.wait()
        return []

    monkeypatch.setattr(engine, "build_next60_engine_docs_for_location", _slow)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as crowd:
        asks = [asyncio.create_task(crowd.get("/api/v1/next60", params={"lat": n, "lon": 10.0})) for n in range(60)]
        for _ in range(40):  # the first question of a process loads a lot
            await asyncio.sleep(0.05)
            refused = [task.result() for task in asks if task.done()]
            if len(refused) >= 50:
                break
        assert len(refused) >= 50, "people wait in a line that never ends"
        assert {r.status_code for r in refused} == {503}
        assert all(1 <= int(r.headers["Retry-After"]) <= 60 and r.json()["detail"]["code"] == "busy" for r in refused)
        release.set()
        assert {(await task).status_code for task in asks} == {200, 503}


def test_a_public_question_nobody_answers_is_not_an_empty_sky(world):
    world.answering = False
    with TestClient(_app()) as stranger:
        for question in QUESTIONS[:2]:
            reply = stranger.get(question.format(lat=51.5, lon=-0.12))
            assert reply.status_code == 503 and int(reply.headers["Retry-After"]) >= 1


async def test_a_thousand_visitors_of_one_region_cost_one_question(world):
    rng = random.Random(3)
    world.aircraft = [_aircraft(f"{n:06x}", f"T{n}", 51 + rng.uniform(-1, 1), rng.uniform(-1, 1)) for n in range(300)]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as crowd:
        public_api_v1.public_rate_limiter.per_minute = 5000
        try:
            replies = await asyncio.gather(*(crowd.get("/api/v1/overhead", params={"lat": 50.1 + rng.random() * 1.8, "lon": rng.uniform(-1, 1)}) for _ in range(300)))
        finally:
            public_api_v1.public_rate_limiter.per_minute = public_api_v1.PUBLIC_API_LIMIT_PER_MINUTE
    assert {r.status_code for r in replies} == {200} and len(world.asked) == 1


async def test_visitors_and_unwatched_places_get_a_turn_while_the_alerts_want_every_one(monkeypatch):
    """With thirty areas the alerts use all that adsb.fi allows. Every public question was refused, for hours."""
    from app.aircraft.providers import ALERTS, ProviderManager

    manager = ProviderManager()
    source, given = manager.adsb_fi, {"alerts": 0}
    source._min_interval = 0.02
    monkeypatch.setattr(source, "get_aircraft_in_area", AsyncMock(return_value=[_aircraft("400001", "BAW1", 51.6, -0.1, position_age_s=0.5)]))
    monkeypatch.setattr("app.worker.monitor.get_provider_manager", lambda: manager)

    async def alerts():
        while True:
            got = await source.take_turn(ALERTS, 3.0)  # not in the line below: three loops would overwrite each other's count
            given["alerts"] += got

    for module in (next60_public_sky, engine):
        monkeypatch.setattr(module, "_share", next60_public_sky.SmallShare())
    loops = [asyncio.create_task(alerts()) for _ in range(3)]
    try:
        await asyncio.sleep(0.1)
        assert [ac.callsign for ac in await next60_public_sky.public_picture(*LONDON, 50.0)] == ["BAW1"]
        assert await engine._regional_live_aircraft(*LONDON, 15.0)
        # But no more than that: the next place has to wait, and the alerts keep nearly all turns.
        before, asked = given["alerts"], source.request_count
        with pytest.raises(NotNow):
            await next60_public_sky.public_picture(*TOKYO, 50.0)
        assert given["alerts"] - before > 50
        assert source.request_count - asked - (given["alerts"] - before) <= 3, "somebody else got turns"  # one per loop may be under way
    finally:
        for loop in loops:
            loop.cancel()


async def test_what_is_remembered_has_an_end(world, monkeypatch):
    desk = Desk("t", at_once=1, in_line=5, fresh_s=0.0, usable_s=0.02, kept=1000)
    for n in range(20):
        await desk.get(n, AsyncMock(return_value=n))
    await asyncio.sleep(0.03)
    await desk.get("new", AsyncMock(return_value=1))
    assert len(desk._known) == 1
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time, thread_time=time.thread_time))
    for n in range(50):
        await engine._regional_live_aircraft(-80.0 + 3 * n, 0.0, 15.0)
        clock.now += 60.0
    assert len(engine._adsb_cache) <= 4
    monkeypatch.setattr(engine, "continuations", lambda **_k: [])
    for n in range(20_000):
        engine._ways_from(SimpleNamespace(icao24=f"{n:06x}", callsign="", latitude=0.0, longitude=0.0, heading=1.0, ground_speed=400.0, altitude=None), n * 0.5, float("inf"))
    assert len(engine._ways_on) <= 1200
    recorder = PassRecorder()
    for hour in range(12):
        at = 1_781_000_000.0 + 3600.0 * hour
        recorder.observe([(*LONDON, 15.0)], [_aircraft(f"{n:06x}", f"H{hour}N{n}", *LONDON, timestamp=at) for n in range(200)], at)
    assert len(recorder._visits) <= 400


async def test_a_desk_gives_the_last_answer_while_the_next_one_takes_long():
    desk, slow, made = Desk("t", at_once=1, in_line=0, fresh_s=0.0, usable_s=60.0), asyncio.Event(), []

    async def work():
        made.append(1)
        if len(made) > 1:
            await slow.wait()
        return len(made)

    desk.PATIENCE_S = 0.05
    assert await desk.get("place", work) == 1
    started = time.monotonic()
    assert await desk.get("place", work) == 1 and time.monotonic() - started < 0.5
    with pytest.raises(NotNow) as refused:
        await desk.get("another place", work)
    assert refused.value.status_code == 503 and desk.refused == 1
    slow.set()
    await asyncio.sleep(0.01)
    assert await desk.get("place", work) >= 2


async def test_a_failed_calculation_is_told_to_everybody_waiting_and_tried_again(caplog):
    desk, tries = Desk("t", at_once=1, in_line=5, fresh_s=60.0, usable_s=60.0), []

    async def work():
        tries.append(1)
        await asyncio.sleep(0.01)
        if len(tries) == 1:
            raise RuntimeError("damaged")
        return "fine"

    first = await asyncio.gather(*(desk.get("place", work) for _ in range(5)), return_exceptions=True)
    assert [type(r) for r in first] == [RuntimeError] * 5 and len(tries) == 1
    assert "next60_forecast_failed" in caplog.text
    assert await desk.get("place", work) == "fine"


async def test_somebody_who_leaves_does_not_stop_the_calculation_for_the_others():
    desk, go = Desk("t", at_once=1, in_line=5, fresh_s=60.0, usable_s=60.0), asyncio.Event()

    async def work():
        await go.wait()
        return "ready"

    leaving, staying = (asyncio.create_task(desk.get("place", work)) for _ in range(2))
    await asyncio.sleep(0.01)
    leaving.cancel()
    await asyncio.sleep(0.01)
    go.set()
    assert await staying == "ready"


# ---- the list on the website ---------------------------------------------------------------------------------


def test_a_busy_hour_is_listed_to_its_end(member, world):
    """The list stopped after 24 flights, so at a busy place the second half of the hour looked empty."""
    _place(member)
    now = datetime.now(timezone.utc)
    for n in range(50):
        save_passes((spot_key(*LONDON), Pass(f"BAW{n}", (now + timedelta(minutes=2 + 1.1 * n) - timedelta(days=d)).timestamp(), 1.0, 51.51, -0.12)) for d in range(1, 9))
    rows = member.get("/api/v7/me/next60").json()["rows"]
    assert len(rows) >= 48 and max(row["minutes"] for row in rows) > 50


@pytest.mark.parametrize("seed", range(4))
def test_the_list_follows_the_same_choice_as_the_alerts(member, seed):
    rng = random.Random(seed)
    kinds, airlines = ["A320", "A388", "B738", "B38M", "C17", "GLF6", "AT76", "H60", "B744", "C172"], ["BAW", "RYR", "THY", "RCH", "NJE"]
    categories = ["Military", "Large Airliners", "Government"]
    profile = _place(member, filter={
        "selected_categories": rng.choice([["All Aircraft"], [], rng.sample(categories, 2)]), "custom_aircraft": rng.sample(kinds, 2), "disabled_types": rng.sample(kinds, 2),
    }, rules={"excluded_airlines": rng.sample(airlines, 1)})
    v7_db.execute("INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) VALUES ('p', ?, 'https://push.example/1', 'p', 'a', 1, '', '')", (_user_id(),))
    (user,) = live_bridge.load_active_v7_monitor_users(db=v7_db)
    alerts = filter_of(user)
    docs = [
        {"callsign": f"{airline}{n}", "aircraft_type": kind, "predicted_closest_km": 1.0}
        for n, (kind, airline) in enumerate((k, a) for k in [*kinds, ""] for a in airlines)
    ]
    told = {doc["callsign"] for doc in docs if alerts.evaluate(SimpleNamespace(**doc, altitude=3000.0), 15.0).matched}
    row = v7_db.fetch_one("SELECT * FROM user_profiles WHERE id = ?", (profile["id"],))
    assert {doc["callsign"] for doc in engine.choose(docs, user_routes._wanted_aircraft(user_routes._decode_profile(row)), limit=1000)} == told


def test_a_height_limit_does_not_hide_flights_whose_height_is_not_known_yet(member):
    profile = _place(member, max_alt_ft=10_000)
    prefs = user_routes._wanted_aircraft({**profile, "max_alt_ft": 10_000})
    docs = [{"callsign": "NEW1", "aircraft_type": "A320"}, {"callsign": "HIGH1", "aircraft_type": "A320", "usual_altitude_m": 11_000.0}, {"callsign": "LOW1", "aircraft_type": "A320", "usual_altitude_m": 900.0}]
    assert {doc["callsign"] for doc in engine.choose(docs, prefs)} == {"NEW1", "LOW1"}


def test_an_announced_plane_is_not_listed_as_passed_before_it_has_passed(member):
    now = datetime.now(timezone.utc)
    for callsign, minutes in (("THY1", 4), ("THY2", -4)):
        record_spotted_pass(user_id=_user_id(), icao_hex=f"4BB00{callsign[-1]}", callsign=callsign, aircraft_type="A321", spotted_at_utc=(now + timedelta(minutes=minutes)).isoformat(), db=v7_db)
    for query in ("", "?max_age_minutes=20"):
        assert [item["callsign"] for item in member.get(f"/api/v7/me/passes{query}").json()["items"]] == ["THY2"]


def test_no_flight_data_and_nothing_known_is_not_a_quiet_sky(member, world):
    _place(member)
    world.answering = False
    reply = member.get("/api/v7/me/next60")
    assert reply.status_code == 503 and int(reply.headers["Retry-After"]) >= 1
    now = datetime.now(timezone.utc)
    _forget()
    save_passes((spot_key(*LONDON), Pass("BAW1", (now + timedelta(minutes=20) - timedelta(days=d)).timestamp(), 1.0, 51.51, -0.12)) for d in range(1, 9))
    assert [row["callsign"] for row in member.get("/api/v7/me/next60").json()["rows"]] == ["BAW1"]


async def test_a_plane_at_the_gate_leaves_at_its_usual_time(world):
    now = datetime.now(timezone.utc)
    save_passes(
        (spot_key(*LONDON), Pass("BAW9", (now + timedelta(minutes=45) - timedelta(days=d)).timestamp(), 1.0, 51.51, -0.12, 95.0, 1200.0, "A320")) for d in range(1, 9)
    )
    world.aircraft = [_aircraft("400009", "BAW9", 51.4706, -0.4619, altitude=25.0, velocity=0.0, vertical_rate_mps=None, on_ground=True)]
    (doc,) = await engine.build_next60_engine_docs_for_location(ulat=LONDON[0], ulon=LONDON[1], radius=15.0, prefs=ALL, now=now)
    assert doc["source"] == "departure" and 40 <= doc["prediction_horizon_s"] / 60 <= 50


# ---- the memory of earlier passes ----------------------------------------------------------------------------


def _fly_past(recorder: PassRecorder, place, at: float, callsign="BAW1", *, km=2.0, every_s=20.0, course=90.0, until_s=400.0):
    """Hand over pictures of one aircraft that passes ``km`` beside a place."""
    middle = destination_point(*place, course + 90.0, km)
    for step in range(int(-until_s / every_s), int(until_s / every_s) + 1):
        t = step * every_s + 7.0
        lat, lon = destination_point(*middle, course if t > 0 else course + 180.0, abs(t) * 0.23)
        recorder.observe([(*place, 15.0)], [_aircraft("400001", callsign, lat, lon, heading=course, timestamp=at + t)], at + t)


def _book(place, now: float) -> list[Pass]:
    return passes_from_book(*place, 40.0, now)


@pytest.mark.parametrize("place", (LONDON, NEW_YORK, SYDNEY, (71.0, 179.95), (-0.01, 0.01)))
def test_a_pass_is_written_once_and_with_its_true_moment(place, monkeypatch):
    """Pictures come every half minute. The closest approach lies somewhere between two of them."""
    writes, real = [], next60_passes.save_passes
    monkeypatch.setattr(next60_passes, "save_passes", lambda passes, **k: writes.append(1) or real(passes, **k))
    at = 1_781_000_000.0
    _fly_past(PassRecorder(), place, at, every_s=30.0)
    (p,) = _book(place, at + 600.0)
    assert abs(p.at - at) < 2.0 and abs(p.km - 2.0) < 0.1 and len(writes) == 1


def test_a_pass_waits_while_the_book_is_locked(monkeypatch):
    recorder, at = PassRecorder(), 1_781_000_000.0
    real, trouble = next60_passes._open_book, [True]

    def locked():
        if trouble[0]:
            raise sqlite3.OperationalError("database is locked")
        return real()

    monkeypatch.setattr(next60_passes, "_open_book", locked)
    _fly_past(recorder, LONDON, at)
    assert _book(LONDON, at + 600.0) == []
    trouble[0] = False
    recorder.observe([(*LONDON, 15.0)], [], at + 430.0)
    assert [p.callsign for p in _book(LONDON, at + 600.0)] == ["BAW1"]


def test_two_visits_are_two_passes_and_parked_aircraft_are_none():
    recorder, at = PassRecorder(), 1_781_000_000.0
    _fly_past(recorder, LONDON, at)
    _fly_past(recorder, LONDON, at + 7200.0)
    recorder.observe([(*LONDON, 15.0)], [_aircraft("400002", "PARKED", *LONDON, on_ground=True, velocity=0.0), _aircraft("400003", "TAXI", *LONDON, velocity=8.0, on_ground=None)], at)
    recorder.observe([(*LONDON, 15.0)], [], at + 9000.0)
    assert [p.callsign for p in _book(LONDON, at + 9000.0)] == ["BAW1", "BAW1"]


async def test_a_flight_around_midnight_utc_keeps_all_its_days(world):
    """A few minutes early or late put it on another date, and one date had room for one pass only."""
    now = datetime(2026, 6, 17, 23, 30, tzinfo=timezone.utc)
    recorder, minutes = PassRecorder(), (-9, 6, -4, 12, -7, 3, 9, -2, 5, -11)
    for day in range(10, 0, -1):
        _fly_past(recorder, NEW_YORK, (now + timedelta(minutes=30 + minutes[day - 1]) - timedelta(days=day)).timestamp())
    assert len(_book(NEW_YORK, now.timestamp())) == 10
    (doc,) = await engine.build_next60_engine_docs_for_location(ulat=NEW_YORK[0], ulon=NEW_YORK[1], radius=15.0, prefs=ALL, now=now)
    assert doc["historical_days"] == 10 and 20 <= doc["prediction_horizon_s"] / 60 <= 45


def test_old_passes_go_and_far_ones_go_sooner():
    now = time.time()
    save_passes([(spot_key(*LONDON), Pass(name, now - days * 86400.0, km, 51.5, -0.1)) for name, days, km in (("OLD", 40, 1.0), ("KEPT", 20, 1.0), ("FAR", 5, 30.0), ("FARNOW", 0.1, 30.0))])
    PassRecorder().observe([(*LONDON, 15.0)], [], now)
    with sqlite3.connect(next60_passes.pass_db_path()) as conn:
        assert {row[0] for row in conn.execute("SELECT callsign FROM place_passes")} == {"KEPT", "FARNOW"}


def test_an_older_version_still_finds_its_table_untouched(tmp_path):
    path = next60_passes.pass_db_path()
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE next60_passes (callsign TEXT, utc_date TEXT, region_cell TEXT, observed_at REAL)")
        conn.execute("INSERT INTO next60_passes VALUES ('THY1', '2026-06-01', '41.00:29.00', 1.0)")
    assert _book(LONDON, time.time()) == []
    save_passes([(spot_key(*LONDON), Pass("BAW1", 1.0, 1.0, 51.5, -0.1))])
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM next60_passes").fetchall() == [("THY1", "2026-06-01", "41.00:29.00", 1.0)]


@pytest.mark.parametrize("place, now, days_ago, shift_h", (
    (LONDON, datetime(2026, 10, 27, tzinfo=timezone.utc), 5, 1), (LONDON, datetime(2026, 4, 1, tzinfo=timezone.utc), 5, -1), (LONDON, datetime(2026, 7, 1, tzinfo=timezone.utc), 27, 0),
    (NEW_YORK, datetime(2026, 11, 3, tzinfo=timezone.utc), 5, 1), (NEW_YORK, datetime(2026, 10, 27, tzinfo=timezone.utc), 5, 0), (SYDNEY, datetime(2026, 10, 6, tzinfo=timezone.utc), 5, -1),
    (TOKYO, datetime(2026, 10, 27, tzinfo=timezone.utc), 5, 0), ((41.01, 28.98), datetime(2026, 10, 27, tzinfo=timezone.utc), 5, 0), ((33.43, -112.0), datetime(2026, 11, 3, tzinfo=timezone.utc), 5, 0),
))
def test_clock_changes_are_those_of_the_place(place, now, days_ago, shift_h):
    at = now.timestamp()
    assert LocalClock(*place, at, 28).shift(at - days_ago * 86400.0) == shift_h * 3600.0


# ---- Telegram and the check of earlier forecasts -------------------------------------------------------------


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def find(self, *_a, **_k):
        return self

    def limit(self, _n):
        return self

    async def find_one(self, *_a, **_k):
        return self.rows[0] if self.rows else None

    async def __aiter__(self):
        for row in self.rows:
            yield row


def _telegram(monkeypatch, states=()) -> None:
    place = {"user_id": 1, "latitude": LONDON[0], "longitude": LONDON[1], "radius_km": 15.0}
    db = {"locations": _Rows([place]), "preferences": _Rows([]), "approach_states": _Rows(list(states)), "users": _Rows([{"user_id": 1, "setup_complete": True}])}
    monkeypatch.setattr(bot_next60, "get_db", lambda: db)
    monkeypatch.setattr(engine, "get_db", lambda: db)
    monkeypatch.setattr(bot_next60, "users_col", lambda: db["users"])
    monkeypatch.setattr(bot_next60, "_record_next60_evidence", lambda *_a: None)


async def test_the_type_of_a_live_row_is_a_type(world, monkeypatch):
    """The sources keep type and source together. The page showed both: ('A320', 'ADSB.FI')."""
    now = datetime.now(timezone.utc)
    world._type_cache["4bb001"] = ("A320", "adsb.fi")
    _telegram(monkeypatch, [{"aircraft_icao24": "4bb001", "route_callsign": "THY1", "time_to_cpa_s": 300.0, "prediction_at": now, "projected_closest_km": 2.0}])
    assert [doc["aircraft_type"] for doc in await bot_next60._live_docs(1, now)] == ["A320"]


async def test_telegram_says_that_it_does_not_know(world, monkeypatch):
    world.answering = False
    _telegram(monkeypatch)
    said = AsyncMock()
    await bot_next60.cmd_next60(SimpleNamespace(effective_user=SimpleNamespace(id=1), message=SimpleNamespace(reply_text=said)), None)
    text = said.await_args.args[0]
    assert "again" in text and "No next-hour candidates" not in text


async def test_a_forecast_around_midnight_utc_can_be_checked(tmp_path, monkeypatch):
    root = tmp_path / "lab"
    came = datetime(2026, 6, 17, 0, 1, tzinfo=timezone.utc)
    for s in range(-300, 301, 20):
        at = came + timedelta(seconds=s)
        lat, lon = destination_point(*LONDON, 0.0 if s > 0 else 180.0, abs(s) * 0.25)
        _append_route_sample_sync("BAW117", f"{at:%Y-%m-%d}", {"t": at.timestamp(), "lat": lat, "lon": lon}, captured_at=at.timestamp(), aircraft_type="A320")
    write_evidence({
        "kind": "next60_expectation", "captured_at": came - timedelta(hours=1), "user_id": 1, "callsign": "BAW117", "predicted_cpa_at": came - timedelta(minutes=3),
        "window_start": came - timedelta(minutes=8), "window_end": came + timedelta(minutes=5), "prediction_horizon_s": 2300.0, "predicted_closest_km": 1.0, "confidence": "Low",
    }, root=root)
    db = {"users": _Rows([{"user_id": 1, "setup_complete": True}]), "locations": _Rows([{"user_id": 1, "latitude": LONDON[0], "longitude": LONDON[1], "radius_km": 15.0}])}
    assert (await resolve_next60_outcomes(db, now=came + timedelta(minutes=30), root=root))["scoreable"] == 1
    outcome = next(doc for path in (root / "raw").rglob("*.json") if (doc := json.loads(path.read_text()))["kind"] == "next60_outcome")
    assert outcome["actual_pass"] is True and abs(outcome["timing_error_s"] - 180.0) < 30.0
