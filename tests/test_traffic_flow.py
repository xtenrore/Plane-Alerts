"""Forecasts from how earlier flights continued: turns, runway changes, late flights and the drawn path."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from app.intelligence import estimated_path, flight_positions as positions_module, next60_engine_v61 as engine
from app.intelligence.flight_positions import FlightPosition, FlightPositions
from app.intelligence.next60_clock import LocalClock
from app.intelligence.route_point_index import RoutePointIndex
from app.intelligence.traffic_flow import LiveFlow, forecast
from app.intelligence.trajectory import KNOTS_TO_KM_S, HistorySample, haversine_km, predict_trajectory, project_point

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
SPEED = 280.0
RADIUS = 10.0
# Real airports on four continents; nothing here depends on the place.
PLACES = [(51.4706, -0.4619), (-33.9461, 151.1772), (40.6398, -73.7789), (-23.4356, -46.4731)]


def _way(place, legs, *, shift_km=0.0, step_s=15.0):
    """Points along (heading, km) legs that end at the place, as (seconds, lat, lon, heading)."""
    corners = [place]
    for heading, km in reversed(legs):
        corners.insert(0, project_point(*corners[0], km, heading + 180.0))
    corners = [project_point(*corner, shift_km, legs[0][0] + 90.0) for corner in corners]
    out, t = [], 0.0
    for (heading, km), a, b in zip(legs, corners, corners[1:]):
        n = round(km / (SPEED * KNOTS_TO_KM_S * step_s))
        for k in range(n):
            out.append((t, a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n, heading))
            t += step_s
    return [*out, (t, *corners[-1], legs[-1][0])]


TURNS_IN = [(90.0, 60.0), (180.0, 60.0)]  # flies by in the north, then turns to the place
TURNS_OFF = [(90.0, 60.0), (0.0, 60.0)]


def _database(tmp_path, tracks):
    path = tmp_path / "route_history.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS route_days(callsign TEXT, utc_date TEXT, updated_at REAL, expires_at REAL, aircraft_type TEXT, points_json TEXT, PRIMARY KEY(callsign, utc_date))")
        for callsign, start, way in tracks:
            points = [{"t": start + t, "lat": lat, "lon": lon, "altitude_m": 2500.0, "heading_deg": h} for t, lat, lon, h in way]
            day = datetime.fromtimestamp(start, timezone.utc).date().isoformat()
            conn.execute("INSERT OR REPLACE INTO route_days VALUES(?,?,?,?,?,?)", (callsign, day, time.time(), start + 9e6, "A321", json.dumps(points)))
    return path


def _index(tmp_path, tracks):
    index = RoutePointIndex()
    index.refresh(_database(tmp_path, tracks))
    return index


def _forecast(place, way, index, at=8, **kwargs):
    _, lat, lon, heading = way[at]
    options = dict(latitude=lat, longitude=lon, heading_deg=heading, speed_kts=SPEED, altitude_m=2500.0, observer_lat=place[0], observer_lon=place[1], radius_km=RADIUS, now=NOW)
    return forecast(**{**options, **kwargs}, index=index)


def _samples(way, at=8):
    return [HistorySample(NOW - (at - i) * 15.0, way[i][1], way[i][2], 2500.0, SPEED, way[i][3], 0.0, 0.5) for i in range(at - 5, at + 1)]


@pytest.mark.parametrize("place", PLACES)
def test_a_turn_that_earlier_flights_made_is_foreseen(tmp_path, place):
    way = _way(place, TURNS_IN)
    index = _index(tmp_path, [(f"OLD{i}", NOW - 3600.0 * (4 + i), _way(place, TURNS_IN, shift_km=0.2 * (i - 2))) for i in range(5)])
    result = _forecast(place, way, index)
    assert result.usable and result.probability > 0.95 and result.closest_km < 1.5
    assert result.eta_s == pytest.approx(way[-1][0] - way[8][0], abs=25.0)
    line = predict_trajectory(_samples(way), *place, RADIUS, now=NOW)
    assert not line.enters_alert_radius
    better = LiveFlow(index).refine(line, _samples(way), aircraft_id="a", callsign="NEW1", observer=1, observer_lat=place[0], observer_lon=place[1], radius_km=RADIUS, now=NOW)
    assert better.enters_alert_radius and better.time_to_cpa_s == pytest.approx(result.eta_s, abs=1.0)
    assert min(p.horizontal_km for p in better.path) < 2.0


@pytest.mark.parametrize("place", PLACES)
def test_a_straight_line_is_not_believed_when_everybody_turns_off(tmp_path, place):
    straight = _way(place, [(90.0, 120.0)])
    lat, lon = straight[0][1], straight[0][2]
    away = _way(project_point(*project_point(lat, lon, 60.0, 90.0), 60.0, 0.0), TURNS_OFF)
    index = _index(tmp_path, [(f"OLD{i}", NOW - 3600.0 * (4 + i), away) for i in range(5)])
    line = predict_trajectory(_samples(straight), *place, 25.0, now=NOW)
    flow = LiveFlow(index)
    result = flow.refine(line, _samples(straight), aircraft_id="a", callsign="NEW1", observer=1, observer_lat=place[0], observer_lon=place[1], radius_km=25.0, now=NOW)
    assert not result.enters_alert_radius


def test_the_runway_in_use_now_counts_most(tmp_path):
    place = PLACES[0]
    way = _way(place, TURNS_IN)
    off = _way(project_point(way[0][1], way[0][2], 60.0, 90.0), [(90.0, 60.0)]) + [
        (240.0 + 15.0 * (k + 1), *project_point(*project_point(way[0][1], way[0][2], 60.0, 90.0), 2.16 * (k + 1), 0.0), 0.0) for k in range(25)
    ]
    yesterday = [(f"OLD{i}", NOW - 86400.0 - 1800.0 * i, way) for i in range(6)]
    today = [(f"DAY{i}", NOW - 5400.0 - 600.0 * i, off) for i in range(6)]
    assert _forecast(place, way, _index(tmp_path, yesterday)).probability > 0.95
    assert _forecast(place, way, _index(tmp_path, yesterday + today)).probability < 0.35


def test_nothing_changes_without_comparable_flights(tmp_path):
    place, way = PLACES[1], _way(PLACES[1], TURNS_IN)
    line = predict_trajectory(_samples(way), *place, RADIUS, now=NOW)
    for tracks in ([], [("OLD1", NOW - 9000.0, way)], [(f"OLD{i}", NOW - 9000.0 * i - 9000.0, [(t, lat, lon, (h + 180.0) % 360.0) for (t, *_), (_, lat, lon, h) in zip(way, reversed(way))]) for i in range(5)]):
        index = _index(tmp_path, tracks)
        assert LiveFlow(index).refine(line, _samples(way), aircraft_id="a", callsign="N1", observer=1, observer_lat=place[0], observer_lon=place[1], radius_km=RADIUS, now=NOW) is line


def test_the_flights_own_positions_and_later_ones_are_no_evidence(tmp_path):
    place, way = PLACES[0], _way(PLACES[0], TURNS_IN)
    own = [("NEW1", NOW - way[8][0] - 1.0, way[:9])]
    future = [(f"FUT{i}", NOW + 60.0 * i, way) for i in range(5)]
    assert _forecast(place, way, _index(tmp_path, own + future), callsign="NEW1") is None


def test_new_positions_are_added_without_reading_everything_again(tmp_path):
    place, way = PLACES[0], _way(PLACES[0], TURNS_IN)
    tracks = [(f"OLD{i}", NOW - 3600.0 * (4 + i), way) for i in range(4)]
    path = _database(tmp_path, [(c, s, w[:20]) for c, s, w in tracks])
    index = RoutePointIndex()
    index.refresh(path)
    _database(tmp_path, tracks)
    index._refreshed = float("-inf")
    index.refresh(path)
    grown = _forecast(place, way, index)
    fresh = _forecast(place, way, _index(tmp_path, tracks))
    assert (grown.tracks, round(grown.eta_s), round(grown.closest_km, 2)) == (fresh.tracks, round(fresh.eta_s), round(fresh.closest_km, 2))


CLOCK = LocalClock(51.4706, -0.4619, NOW, 28)


def _doc(callsign="ABC1", in_s=1200.0, **more):
    at = datetime.fromtimestamp(NOW + in_s, timezone.utc)
    return {"callsign": callsign, "predicted_cpa_at": at, "window_start": at, "window_end": at, "prediction_horizon_s": in_s, "predicted_closest_km": 3.0, "source_detail": "Usual time", **more}


def test_the_usual_time_is_the_middle_of_four_weeks():
    archive = {"ABC1": [{"at": NOW - 86400.0 * d + s, "km": 3.0} for d, s in enumerate((1800, 1860, 1750, 1810, 9000), start=1)]}
    (doc,) = engine.settle_times([_doc()], archive, now=datetime.fromtimestamp(NOW, timezone.utc), clock=CLOCK)
    assert doc["prediction_horizon_s"] == pytest.approx(1810.0, abs=10.0)
    assert doc["window_start"] < doc["predicted_cpa_at"] < doc["window_end"]


def test_a_flight_that_should_be_on_the_radar_by_now_is_late():
    now = datetime.fromtimestamp(NOW, timezone.utc)
    archive = {"ABC1": [{"at": NOW - 86400.0 * d + s, "km": 3.0} for d, s in enumerate((120, 150, 180, 1500, 1560), start=1)]}
    (doc,) = engine.settle_times([_doc(in_s=150.0, usual_lead_s=600.0)], archive, now=now, clock=CLOCK)
    assert 1490.0 <= doc["prediction_horizon_s"] <= 1570.0
    (doc,) = engine.settle_times([_doc(in_s=150.0, usual_lead_s=600.0)], {}, now=now, clock=CLOCK)
    assert doc["prediction_horizon_s"] == 600.0


@pytest.mark.parametrize("place", PLACES)
def test_a_flight_far_away_gets_the_time_it_needs(place):
    lat, lon = project_point(*place, 600.0, 300.0)
    far = FlightPosition("ABC1", "abc123", "A321", lat, lon, 11000.0, 450.0, 120.0)
    here, now = engine.Place(*place, 15.0), datetime.fromtimestamp(NOW, timezone.utc)
    doc = engine._where_it_is_now(here, _doc(), far, now)
    assert doc["prediction_horizon_s"] == pytest.approx(60.0 + 597.0 / (450.0 * KNOTS_TO_KM_S), rel=0.01)
    leaving = FlightPosition("ABC1", "abc123", "A321", lat, lon, 11000.0, 450.0, 300.0)
    assert engine._where_it_is_now(here, _doc(), leaving, now) is None


def _turns(monkeypatch, allowed=True):
    async def take():
        return allowed

    monkeypatch.setattr(positions_module, "_take_turn", take)
    monkeypatch.setattr(positions_module, "_tell_the_others", lambda: None)


@pytest.mark.asyncio
async def test_positions_are_asked_once_for_all_flights_and_only_by_number(monkeypatch):
    _turns(monkeypatch)
    asked = []

    def answer(request):
        asked.append(str(request.url))
        air = {"flight": "ABC1 ", "hex": "ABC123", "t": "A321", "lat": 50.0, "lon": 8.0, "gs": 440.0, "track": 90.0, "alt_baro": 35000, "seen_pos": 1.0}
        return httpx.Response(200, json={"ac": [air, {**air, "flight": "GND1", "alt_baro": "ground"}, {**air, "flight": "OLD1", "seen_pos": 900.0}, {"flight": "BAD1"}]})

    lookup = FlightPositions(httpx.MockTransport(answer))
    names = ["ABC1", "GND1", "OLD1", "BAD1", "NONE1", "a/b?c"]
    found = await lookup.of(names)
    assert set(found) == {"ABC1"} and found["ABC1"].altitude == pytest.approx(10668.0)
    assert set(await lookup.of(names)) == {"ABC1"}
    assert len(asked) == 1 and asked[0].endswith("/callsign/ABC1,GND1,OLD1,BAD1,NONE1")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", (429, 503))
async def test_a_tracker_that_refuses_is_left_alone_for_a_while(monkeypatch, status):
    _turns(monkeypatch)
    calls = []
    lookup = FlightPositions(httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(status)))
    assert await lookup.of(["ABC1"]) == {} and await lookup.of(["ABC1"]) == {}
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_alert_loop_keeps_its_turn_at_the_tracker():
    from app.worker.monitor import get_provider_manager

    provider = get_provider_manager().adsb_fi
    provider._last_request_mono = 0.0
    assert await positions_module._take_turn()
    assert not provider.can_request_now()
    provider._last_request_mono = 0.0


async def _path(monkeypatch, tmp_path, place, *, position, tracks=(), **kwargs):
    index = RoutePointIndex()
    path = _database(tmp_path, tracks)
    index.refresh(path)

    async def where(*_a):
        return position

    monkeypatch.setattr(estimated_path, "_position_now", where)
    monkeypatch.setattr(estimated_path, "route_point_index", index)
    monkeypatch.setattr(estimated_path, "route_db_path", lambda: path)
    monkeypatch.setattr(estimated_path, "forecast", lambda **k: forecast(**{**k, "now": NOW}, index=index))
    now = datetime.fromtimestamp(NOW, timezone.utc)
    return await estimated_path.estimate_path(callsign="ABC1", icao_hex="", latitude=place[0], longitude=place[1], radius_km=RADIUS, expected_at=now + timedelta(minutes=20), now=now, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", PLACES)
async def test_a_flight_on_the_ground_shows_its_usual_way_at_the_listed_time(monkeypatch, tmp_path, place):
    result = await _path(monkeypatch, tmp_path, place, position=None, tracks=[("ABC1", NOW - 86400.0, _way(place, TURNS_IN))])
    assert not result["in_air"] and result["position"] is None and len(result["path"]) > 20
    assert result["closest"]["km"] < 3.0
    assert datetime.fromisoformat(result["closest"]["at"]).timestamp() == pytest.approx(NOW + 1200.0, abs=20.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", PLACES)
async def test_a_flight_in_the_air_is_drawn_from_where_it_is(monkeypatch, tmp_path, place):
    way = _way(place, TURNS_IN)
    ac = SimpleNamespace(latitude=way[8][1], longitude=way[8][2], altitude=2500.0, ground_speed=SPEED, heading=90.0)
    known = await _path(monkeypatch, tmp_path, place, position=ac, tracks=[(f"OLD{i}", NOW - 3600.0 * (4 + i), way) for i in range(5)])
    assert known["in_air"] and haversine_km(*known["path"][0], ac.latitude, ac.longitude) < 0.1 and known["closest"]["km"] < 1.5
    unknown = await _path(monkeypatch, tmp_path, project_point(*place, 1.0, 0.0), position=SimpleNamespace(**{**vars(ac), "heading": 0.0}))
    assert unknown["path"] and "present direction" in unknown["basis"]


@pytest.mark.asyncio
async def test_no_record_means_no_invented_path(monkeypatch, tmp_path):
    result = await _path(monkeypatch, tmp_path, PLACES[0], position=None)
    assert result["path"] == [] and result["closest"] is None and result["basis"] == ""
