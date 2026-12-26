"""Next 60 must show flights that usually come, not every flight that was once seen nearby."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.intelligence import next60_engine_v61 as engine
from app.intelligence.next60_likelihood import PassHistory, learned_confidence_label, straight_track_probability
from app.intelligence.next60_passes import LATELY_S, Pass
from app.intelligence.trajectory import project_point

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
# Real airports on four continents; nothing here depends on the place.
PLACES = [(51.4706, -0.4619), (-33.9461, 151.1772), (40.6398, -73.7789), (-23.4356, -46.4731)]


def _pass(callsign: str, at: datetime, km: float = 5.0) -> Pass:
    return Pass(callsign, at.timestamp(), km, 0.0, 0.0, aircraft_type="A321")


def _ordinary_traffic(days: int = 4) -> list[Pass]:
    """The same six flights every day, three already past at this hour and three still to come."""
    rows = []
    for day in range(0, days + 1):
        for index, minutes in enumerate((-90, -60, -30, 15, 30, 45)):
            at = NOW - timedelta(days=day) + timedelta(minutes=minutes)
            if at <= NOW:
                rows.append(_pass(f"DAY{index}", at))
    return rows


def _aircraft(place, *, bearing: float, distance: float, heading: float, callsign: str = "ABC1", speed: float = 440.0, altitude: float = 10500.0, vr: float = 0.0):
    lat, lon = project_point(place[0], place[1], distance, bearing)
    return SimpleNamespace(
        has_position=True, callsign=callsign, icao24="abc123", aircraft_type="A321", latitude=lat, longitude=lon,
        altitude=altitude, ground_speed=speed, heading=heading % 360.0, vertical_rate_mps=vr, position_age_s=1.0,
    )


def _day(row: Pass) -> str:
    return datetime.fromtimestamp(row.at, timezone.utc).date().isoformat()


def _shown(rows: list[Pass]) -> set[str]:
    """The usual flights that are listed, without those that have already been here today."""
    lately = {row.callsign for row in rows if NOW.timestamp() - row.at <= LATELY_S}
    return {doc["callsign"] for doc in engine.usual_flights(PassHistory(rows, now=NOW, radius_km=15.0), radius_km=15.0)} - lately


def test_regular_flights_are_listed():
    assert _shown(_ordinary_traffic()) == {"DAY3", "DAY4", "DAY5"}


def test_a_flight_that_already_passed_today_is_not_announced_again():
    rows = _ordinary_traffic()
    rows.append(_pass("DAY4", NOW - timedelta(minutes=6)))  # half an hour early today
    assert "DAY4" not in _shown(rows)


def test_a_flight_seen_on_a_minority_of_days_is_not_a_schedule():
    rows = _ordinary_traffic(days=10)
    rows += [_pass("ODD1", NOW - timedelta(days=9) + timedelta(minutes=20)), _pass("ODD1", NOW - timedelta(days=4) + timedelta(minutes=20))]
    assert "ODD1" not in _shown(rows)


def test_a_flight_that_stays_outside_the_circle_is_not_listed():
    rows = _ordinary_traffic()
    rows += [_pass("FAR1", NOW - timedelta(days=day) + timedelta(minutes=20), km=17.5) for day in range(1, 5)]
    assert "FAR1" not in _shown(rows)


def test_days_without_reception_do_not_count_against_a_flight():
    rows = [row for row in _ordinary_traffic(days=6) if _day(row) not in {"2026-12-19", "2026-12-20"}]
    likelihood = PassHistory(rows, now=NOW).likelihood("DAY3", 900.0)
    assert (likelihood.days_passed, likelihood.days_covered) == (4, 4)


def test_when_today_uses_another_runway_yesterdays_flights_are_doubted():
    earlier = [row for row in _ordinary_traffic() if _day(row) != NOW.date().isoformat()]
    today = [_pass(f"NEW{i}", NOW - timedelta(minutes=30 * i + 10)) for i in range(4)]
    assert _shown(earlier + today) == set()


def test_usual_time_rows_never_claim_high_confidence():
    assert {learned_confidence_label(p) for p in (0.25, 0.5, 1.0)} == {"Low", "Medium"}


def test_a_straight_line_is_trusted_less_the_further_it_reaches():
    near, far = (straight_track_probability(cross_track_km=3.0, along_track_km=km, radius_km=15.0, altitude_m=11000.0, vertical_rate_mps=0.0) for km in (60.0, 300.0))
    assert near > 0.8 and far < 0.4


async def _live_rows(monkeypatch, place, traffic, passes=(), **kwargs):
    async def regional(*_args, **_kwargs):
        return traffic

    async def no_projection(*_args, **_kwargs):
        return [], []

    async def no_route(_aircraft):
        return None

    from app.intelligence.route_oracle_client_v68 import route_oracle_client

    monkeypatch.setattr(engine, "_regional_live_aircraft", regional)
    monkeypatch.setattr(engine, "passes_from_book", lambda *_a, **_k: list(passes))
    monkeypatch.setattr(engine, "passed_lately", lambda *_a: {row.callsign: row for row in passes if NOW.timestamp() - row.at <= LATELY_S})
    engine._places.clear()
    monkeypatch.setattr(engine.route_history_service, "resolve_route", no_route)
    monkeypatch.setattr(route_oracle_client, "project_next60", no_projection)
    return await engine.build_next60_engine_docs_for_location(
        ulat=place[0], ulon=place[1], radius=15.0, prefs={}, now=NOW, **kwargs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("bearing", (20.0, 200.0))
async def test_a_cruising_aircraft_on_course_is_listed_with_the_right_time(monkeypatch, place, bearing):
    rows = await _live_rows(monkeypatch, place, [_aircraft(place, bearing=bearing, distance=90.0, heading=bearing + 180.0)])
    assert [row["callsign"] for row in rows] == ["ABC1"]
    assert rows[0]["prediction_horizon_s"] == pytest.approx(90.0 / (440.0 * 0.000514444), rel=0.03)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", PLACES)
async def test_a_descending_aircraft_is_not_drawn_as_a_straight_line(monkeypatch, place):
    assert await _live_rows(monkeypatch, place, [_aircraft(place, bearing=20.0, distance=90.0, heading=200.0, altitude=4500.0, vr=-8.0)]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("place", PLACES)
async def test_a_departure_that_passed_and_flies_on_is_not_listed(monkeypatch, place):
    """The reported fault: a plane that had just gone by was shown as arriving in 36 minutes."""
    passes = [_pass("ABC1", NOW - timedelta(days=day) + timedelta(minutes=36)) for day in range(1, 5)] + _ordinary_traffic()
    leaving = _aircraft(place, bearing=60.0, distance=14.0, heading=60.0, speed=230.0, altitude=2200.0, vr=9.0)
    rows = await _live_rows(monkeypatch, place, [leaving], passes)
    assert "ABC1" not in {row["callsign"] for row in rows}
    far_away = _aircraft(place, bearing=60.0, distance=70.0, heading=60.0)
    assert "ABC1" not in {row["callsign"] for row in await _live_rows(monkeypatch, place, [far_away], passes)}


@pytest.mark.asyncio
@pytest.mark.parametrize("place", PLACES)
async def test_a_late_flight_gets_the_earliest_time_it_can_really_arrive(monkeypatch, place):
    late = _aircraft(place, bearing=300.0, distance=260.0, heading=170.0, callsign="DAY3", speed=420.0)
    rows = {row["callsign"]: row for row in await _live_rows(monkeypatch, place, [late], _ordinary_traffic())}
    assert rows["DAY3"]["prediction_horizon_s"] >= 0.95 * (260.0 - 5.0) / (420.0 * 0.000514444)
    assert rows["DAY4"]["prediction_horizon_s"] == pytest.approx(1800.0, abs=5.0)
