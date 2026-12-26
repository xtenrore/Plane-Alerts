"""9.1.0: one picture of the world for everybody, and the public API that answers from it."""
from __future__ import annotations

import math
import random
import time
from types import SimpleNamespace
import zipfile

from fastapi.testclient import TestClient
import pytest

from app.aircraft import type_register as register
from app.aircraft.models import NormalizedAircraft
from app.intelligence import next60_public_sky
from app.v7 import public_api_v1
from app.worker import world as world_module
from app.worker.world import World


def _plane(number: int, lat: float, lon: float, age: float = 5.0, **more) -> NormalizedAircraft:
    at = time.time() - age
    return NormalizedAircraft(icao24=f"{number:06x}", callsign=f"T{number}", latitude=lat, longitude=lon, altitude=10_000.0, velocity=250.0, heading=90.0,
                              on_ground=more.pop("on_ground", False), timestamp=at, observed_at=at, source="opensky", **more)


def test_everything_within_reach_is_found_anywhere_on_earth():
    rng, planes = random.Random(9), []
    places = [(0.0, 0.0), (51.0, 0.0), (-33.9, 179.95), (64.0, -179.9), (89.5, 10.0), (-89.9, 0.0), (40.0, -100.0)]
    for n in range(6000):
        lat, lon = rng.choice(places)
        planes.append(_plane(n + 1, max(-90.0, min(90.0, lat + rng.uniform(-3, 3))), (lon + rng.uniform(-6, 6) + 180.0) % 360.0 - 180.0))
    world = World()
    world.take(planes, time.time())
    from app.intelligence.trajectory import haversine_km

    for lat, lon in places:
        near = [ac.icao24 for ac in world.near(lat, lon, 200.0)]
        assert len(near) == len(set(near)), "nobody is in it twice"
        assert {ac.icao24 for ac in planes if haversine_km(lat, lon, ac.latitude, ac.longitude) <= 200.0} <= set(near)


def test_old_positions_and_aircraft_on_the_ground_are_left_out():
    world = World()
    world.take([_plane(1, 0, 0), _plane(2, 0, 0, age=61), _plane(3, 0, 0, on_ground=True)], time.time())
    assert [ac.icao24 for ac in world.near(0, 0, 50)] == ["000001"]


def test_an_empty_answer_does_not_empty_the_sky():
    world, now = World(), time.time()
    assert not world.is_fresh(now)
    world.take([_plane(1, 0, 0)], now)
    world.take([], now + 90)
    assert world.count == 1 and world.is_fresh(now + 140) and not world.is_fresh(now + 160)


@pytest.fixture()
def api(monkeypatch):
    from fastapi import FastAPI

    from app.worker import monitor

    asked = []

    async def take_turn(*_):
        asked.append(1)
        return False

    monkeypatch.setattr(monitor, "get_provider_manager", lambda: SimpleNamespace(adsb_fi=SimpleNamespace(take_turn=take_turn)))
    monkeypatch.setattr(world_module, "world", World())
    monkeypatch.setattr(next60_public_sky, "_share", next60_public_sky.SmallShare())
    public_api_v1.public_rate_limiter.reset()
    app = FastAPI()
    app.include_router(public_api_v1.router)
    return SimpleNamespace(client=TestClient(app), asked=asked, world=world_module.world)


def test_the_public_api_answers_from_the_world_without_asking_anybody(api):
    api.world.take([_plane(1, 0.0, -0.2, age=40.0)], time.time())
    answer = api.client.get("/api/v1/overhead", params={"lat": 0, "lon": 0, "radius_km": 50}).json()
    row = answer["aircraft"][0]
    # 40 s at 250 m/s to the east: 10 of the 22.2 km are flown.
    assert row["callsign"] == "T1" and math.isclose(row["distance_km"], 12.2, abs_tol=0.4) and 39 <= row["position_age_s"] <= 42
    assert answer["sources"] == ["OpenSky Network"] and not api.asked


def test_without_a_fresh_world_the_other_source_is_asked(api):
    api.world.take([_plane(1, 0.0, 0.0)], time.time() - 200)
    api.client.get("/api/v1/overhead", params={"lat": 71, "lon": -141})
    assert api.asked


def test_the_register_finds_a_type_by_number(tmp_path, monkeypatch):
    monkeypatch.setattr(register, "_LEAST_ROWS", 3)
    source, target = tmp_path / "db.zip", tmp_path / "types.bin"
    rows = ['"4bb0e6","A359"', '"000001","C17"', '"ffffff","B748"', '"zzzzzz","A320"', '"abcdef",""', '"123456","TOO-LONG"']
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("x/aircraftDatabase.csv", '"icao24","typecode"\n' + "\n".join(rows))
    assert register.build(source, target) == 3
    types = register.TypeRegister()
    assert types.type_of("4bb0e6") == ""
    types.load(target)
    assert [types.type_of(n) for n in ("4bb0e6", "4BB0E6", "000001", "ffffff", "abcdef", "", "nonsense")] == ["A359", "A359", "C17", "B748", "", "", ""]
    monkeypatch.setattr(register, "_LEAST_ROWS", 10)
    before = target.read_bytes()
    with pytest.raises(ValueError):
        register.build(source, target)
    assert target.read_bytes() == before, "a broken download does not replace a good file"
