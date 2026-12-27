"""OpenSky shows who could come to whom; adsb.fi says exactly where they are. Written for 9.1.0."""
from __future__ import annotations

import asyncio
import time

import pytest

from app.aircraft.models import NormalizedAircraft
from app.worker import monitor
from app.worker.lookout import SPARSE_FLIGHTS, Lookout, _is_address
from app.worker.sky import Sky


def _user(uid: int, latitude: float, longitude: float) -> dict:
    return {"user_id": uid, "location": {"latitude": latitude, "longitude": longitude, "radius_km": 10.0}, "preferences": {}}


def _coming(number: int, latitude: float, longitude: float, age: float = 5.0) -> NormalizedAircraft:
    """Forty kilometres south, flying north, straight at the place."""
    return NormalizedAircraft(icao24=f"4b{number:04x}", callsign=f"TST{number}", latitude=latitude - 0.36, longitude=longitude, altitude=3000.0,
                              velocity=200.0, heading=0.0, on_ground=False, timestamp=time.time() - age, position_age_s=age, source="opensky")


def _lookout(places: int) -> Lookout:
    lookout = Lookout(Sky())
    lookout.watch([_user(i + 1, -40.0 + 10.0 * (i % 9), -170.0 + 20.0 * (i // 9)) for i in range(places)])
    for state in lookout.watched.values():
        state.looked_at, state.area.incomplete = time.monotonic(), False
    return lookout


@pytest.fixture(autouse=True)
def _manager(monkeypatch):
    from app.aircraft.providers import ProviderManager

    monkeypatch.setattr(monitor, "_provider_manager", ProviderManager())


def _place(lookout: Lookout, uid: int) -> tuple[float, float]:
    user = next(user for user in lookout.users if user["user_id"] == uid)
    return user["location"]["latitude"], user["location"]["longitude"]


def test_an_aircraft_only_opensky_knows_is_asked_for_by_its_address():
    lookout = _lookout(3)
    asyncio.run(lookout._use_scouted([_coming(1, *_place(lookout, 1)), _coming(2, *_place(lookout, 2))]))
    assert "4b0001" not in lookout.sky.known, "OpenSky's position must not count as measured now"
    flights, by_area = lookout._flights_due(time.monotonic())
    assert [flight.icao24 for _, flight in flights] == ["4b0001", "4b0002"] and not by_area


def test_old_positions_and_aircraft_flying_away_are_not_followed():
    lookout = _lookout(3)
    place = _place(lookout, 1)
    away = _coming(2, *place).model_copy(update={"heading": 180.0, "altitude": 9000.0})
    asyncio.run(lookout._use_scouted([_coming(1, *place, age=300.0), away]))
    assert not any(state.scouted for state in lookout.watched.values())


def test_areas_are_looked_at_as_before_while_there_are_turns_enough():
    lookout = _lookout(3)
    asyncio.run(lookout._use_scouted([]))
    state = next(iter(lookout.watched.values()))
    assert not lookout.turns_are_scarce()
    state.looked_at = time.monotonic() - state.need_s - 1.0
    assert lookout._next(time.monotonic())[1] is state


def test_when_turns_are_scarce_calm_areas_wait_and_busy_ones_do_not():
    lookout = _lookout(60)
    place = _place(lookout, 1)
    asyncio.run(lookout._use_scouted([_coming(i, *place) for i in range(1, SPARSE_FLIGHTS + 2)]))
    assert lookout.turns_are_scarce()
    now, busy = time.monotonic(), lookout.watched[lookout.area_of(1)]
    calm = lookout.watched[lookout.area_of(2)]
    assert busy.sparse_until == 0.0 and not busy.scouted
    busy.looked_at = calm.looked_at = now - 40.0
    assert busy.overdue(now, True) > 1.0 > calm.overdue(now, True)
    assert calm.overdue(now + 200.0, True) > calm.overdue(now + 200.0, False) * 0.99, "without OpenSky the old pace is back"


def test_a_single_area_never_asks_by_address_because_one_look_shows_everybody():
    lookout = _lookout(1)
    asyncio.run(lookout._use_scouted([_coming(1, *_place(lookout, 1))]))
    assert lookout._flights_due(time.monotonic()) == ([], {})


def test_only_real_addresses_are_asked_for():
    assert _is_address("4b1801") and not _is_address("~4b1801") and not _is_address("4b18") and not _is_address("4b180z")
