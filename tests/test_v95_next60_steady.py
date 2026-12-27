"""The Next 60 list from one minute to the next: times do not jump about, and a flight in a turn stays listed."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.intelligence import next60_engine_v61 as engine
from app.route_oracle.geo_math import destination_point

PLACE = engine.Place(0.0, 0.0, 20.0)
T0 = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)


def aircraft(km: float, callsign: str = "ABC123"):
    latitude, longitude = destination_point(0.0, 0.0, 90.0, km)
    return SimpleNamespace(callsign=callsign, icao24="abc123", latitude=latitude, longitude=longitude, heading=270.0, ground_speed=300.0, has_position=True)


def row(now, minutes: float, ac=None, stage: str = "inbound", source: str = "arrival"):
    return engine._row(now, 60.0 * minutes, 120.0, 120.0, callsign="ABC123", aircraft=ac, stage=stage, source=source, predicted_closest_km=3.0)


def steadied(minute: float, rows, *, here=(), not_coming=(), public: bool = False, place=PLACE):
    now = T0 + timedelta(minutes=minute)
    made = {"ABC123": rows(now)} if rows else {}
    out = engine._steadied(place, public, made, now, here={ac.callsign: ac for ac in here}, not_coming=set(not_coming))
    doc = out.get("ABC123")
    return None if doc is None else (doc["predicted_cpa_at"] - T0).total_seconds() / 60.0


def test_a_far_flight_does_not_jump_between_the_short_and_the_long_way_in():
    ac, seen = aircraft(200.0), []
    for minute in range(8):
        seen.append(steadied(minute, lambda now: row(now, (30.0 if minute % 2 else 40.0) - minute, ac), here=[ac]))
    assert seen[0] == pytest.approx(40.0)
    assert max(abs(b - a) for a, b in zip(seen, seen[1:])) < 2.5  # it was ten minutes every time
    assert 30.0 < seen[-1] < 40.0


def test_a_real_delay_is_followed():
    ac = aircraft(200.0)
    steadied(0, lambda now: row(now, 30.0, ac), here=[ac])
    for minute in range(1, 15):
        at = steadied(minute, lambda now: row(now, 38.0 - minute, ac), here=[ac])
    assert at == pytest.approx(38.0, abs=1.0)


def test_close_by_the_newest_position_counts_at_once():
    ac = aircraft(25.0)
    steadied(0, lambda now: row(now, 5.0, ac), here=[ac])
    assert steadied(1, lambda now: row(now, 2.5, ac), here=[ac]) == pytest.approx(3.5, abs=0.15)


def test_the_first_position_replaces_the_usual_time_at_once():
    steadied(0, lambda now: row(now, 30.0, None, "scheduled", "seasonal_pattern"))
    ac = aircraft(100.0)
    assert steadied(1, lambda now: row(now, 14.0, ac), here=[ac]) == pytest.approx(15.0)


def test_a_flight_in_a_turn_stays_listed_until_it_is_known_to_go_elsewhere():
    ac = aircraft(90.0)
    steadied(0, lambda now: row(now, 14.0, ac), here=[ac])
    for minute in (1, 2, 3, 4):
        assert steadied(minute, None, here=[aircraft(85.0)]) == pytest.approx(14.0)
    assert steadied(5, None, here=[aircraft(85.0)], not_coming=["ABC123"]) is None
    assert steadied(6, None, here=[aircraft(85.0)]) is None  # and it does not come back by itself


def test_a_flight_that_flies_away_is_dropped():
    steadied(0, lambda now: row(now, 14.0, aircraft(90.0)), here=[aircraft(90.0)])
    assert steadied(1, None, here=[aircraft(106.0)]) is None


def test_a_flight_nobody_receives_stays_for_three_minutes_only():
    steadied(0, lambda now: row(now, 20.0, aircraft(90.0)), here=[aircraft(90.0)])
    assert [steadied(minute, None) is not None for minute in (1, 2, 3, 4)] == [True, True, True, False]


def test_what_is_kept_ends_before_the_pass_and_after_ten_minutes():
    steadied(0, lambda now: row(now, 5.0, aircraft(40.0)), here=[aircraft(40.0)])
    assert steadied(1, None, here=[aircraft(40.0)]) == pytest.approx(5.0)
    assert steadied(2.5, None, here=[aircraft(40.0)]) is None  # the alerts know better now, and nothing is promised blindly
    engine._listed.clear()
    steadied(0, lambda now: row(now, 40.0, aircraft(90.0)), here=[aircraft(90.0)])
    assert [steadied(m, None, here=[aircraft(90.0)]) is not None for m in range(1, 12)] == [True] * 10 + [False]


def test_a_rough_guess_does_not_replace_what_the_way_in_said():
    ac = aircraft(80.0)
    steadied(0, lambda now: row(now, 20.0, ac), here=[ac])
    assert steadied(1, lambda now: row(now, 9.0, ac, "scheduled", "seasonal_pattern"), here=[ac]) == pytest.approx(20.0)


def test_the_usual_time_alone_is_never_kept():
    steadied(0, lambda now: row(now, 30.0, None, "scheduled", "seasonal_pattern"))
    assert steadied(1, None) is None


def test_lists_of_other_places_and_of_strangers_are_kept_apart():
    ac = aircraft(90.0)
    steadied(0, lambda now: row(now, 14.0, ac), here=[ac])
    assert steadied(1, None, here=[ac], public=True) is None
    assert steadied(1, None, here=[ac], place=engine.Place(0.0, 0.5, 20.0)) is None


def test_an_old_list_says_nothing_any_more():
    ac = aircraft(200.0)
    steadied(0, lambda now: row(now, 30.0, ac), here=[ac])
    assert steadied(5, lambda now: row(now, 15.0, ac), here=[ac]) == pytest.approx(20.0)


def test_the_memory_for_places_is_limited(monkeypatch):
    monkeypatch.setattr(engine, "_REMEMBERED_PLACES", 3)
    for n in range(6):
        steadied(0, lambda now: row(now, 20.0), place=engine.Place(float(n), 0.0, 20.0))
    assert len(engine._listed) == 3
