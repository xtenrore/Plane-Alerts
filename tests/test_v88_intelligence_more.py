"""What the group "intelligence" built for 8.8.0: forecasts from recorded traffic, the archive, look-ups, terrain and weather.

Flights follow real runways from the compiled airport database, as in test_v88_prediction.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import math
import random
import sqlite3
import time
from types import SimpleNamespace

import httpx
from PIL import Image
import pytest

from app import operational_volume_v561 as volume
from app.aircraft import providers
from app.intelligence import route_guard, route_history, route_oracle_client_v68 as archive_client, terrain_horizon_v61 as horizon
from app.intelligence.environment import aircraft_az_el, angular_separation_deg, detect_crossing
from app.intelligence.route_oracle_fallback_v68 import LocalRegionalRouteFallback
from app.intelligence.route_point_index import RoutePointIndex
from app.intelligence.terrain_visibility_v6 import evaluate_cached_terrain_los
from app.intelligence.traffic_flow import LiveFlow
from app.intelligence.trajectory import HistorySample, ProjectedPoint, haversine_km, predict_trajectory, project_point
from app.route_oracle import RouteIndexStore, RouteOracleEngine, RouteOracleQuery, encode_track_blob, segment_readsb_trace, stitch_midnight_legs
from app.route_oracle.landing import landing_place
from app.route_oracle.models import DiscoveredRelease
from app.route_oracle.regions import Region, Regions
from app.worker import monitor
from tests.test_v88_prediction import _archive_file, _archive_query, _field_height_m, _fly, _pass, _record, _runway, _seen, recorded  # noqa: F401

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc).timestamp()


def _forecast(index, live, home, *, now, radius_km=5.0, callsign="KLM123"):
    line = predict_trajectory(live, *home, radius_km, now=now, user_altitude_m=0.0)
    return line, LiveFlow(index).refine(
        line, live, aircraft_id="484161", callsign=callsign, observer=1, observer_lat=home[0], observer_lon=home[1],
        radius_km=radius_km, observer_altitude_m=0.0, now=now,
    )


# ── forecasts from recorded traffic ──────────────────────────────────────────


@pytest.mark.parametrize("airport, end", [("EHAM", "27"), ("KLAX", "24R"), ("LTFM", "35L"), ("YSSY", "16R"), ("SBGR", "10L")])
async def test_flights_that_landed_did_stay_away(recorded, airport, end):  # noqa: F811
    """The user lives behind the runway. Every earlier flight on this final landed and never reached them."""
    threshold, final = _runway(airport, end)
    field, home = _field_height_m(airport), project_point(*threshold, 14.0, final)
    start = project_point(*threshold, 45.0, final + 180.0)
    seconds = 45.0 / (150.0 * 0.000514444)
    lands = _fly(start, [(final, seconds)], speed_kts=150.0, altitude=lambda t: field + max(0.0, 52.0 * 45.0 * (1.0 - t / seconds)))
    for i in range(5):
        await _record(lands, f"OLD{i}", NOW - 3600.0 - 900.0 * i)
    index = RoutePointIndex()
    index.refresh(recorded)
    live = _seen(lands, first=NOW - 200.0, now=NOW, speed_kts=150.0)
    line, better = _forecast(index, live, home, now=NOW)
    assert line.enters_alert_radius, "set-up: a straight line leads over the user"
    assert not better.enters_alert_radius, "all five landed before, so this one will not come either"


async def test_flights_lost_low_on_the_final_before_the_user_are_no_evidence(recorded):  # noqa: F811
    """The user lives below the final. Reception always ends 4 km before them, so nobody knows that those flights came over."""
    threshold, final = _runway("EDDF", "25C")
    field, home = _field_height_m("EDDF"), project_point(*threshold, 6.0, final + 180.0)
    start = project_point(*threshold, 45.0, final + 180.0)
    lands = _fly(start, [(final, 580.0)], speed_kts=150.0, altitude=lambda t: field + max(0.0, 52.0 * (45.0 - t * 150.0 * 0.000514444)))
    _, overhead = _pass(lands, home)
    for i in range(5):
        await _record([row for row in lands if row[0] < overhead - 70.0], f"OLD{i}", NOW - 3600.0 - 900.0 * i)
    index = RoutePointIndex()
    index.refresh(recorded)
    line, better = _forecast(index, _seen(lands, first=NOW - 200.0, now=NOW, speed_kts=150.0), home, now=NOW, radius_km=3.0)
    assert line.enters_alert_radius and better.enters_alert_radius, better.reason


async def test_forecasts_work_across_the_date_line(recorded):  # noqa: F811
    """East of Fiji: earlier flights turn north right above somebody who lives on the other side of 180 degrees."""
    home = (-16.8, -179.85)
    turn = project_point(*home, 4.0, 180.0)
    start = project_point(*turn, 60.0, 270.0)
    assert start[1] > 179.0 and home[1] < 0.0
    way = _fly(start, [(90.0, 430.0), (0.0, 200.0)], speed_kts=280.0, altitude=lambda _t: 3000.0)
    for i in range(5):
        await _record(way, f"OLD{i}", NOW - 3600.0 - 900.0 * i)
    index = RoutePointIndex()
    index.refresh(recorded)
    assert len(index.recorded_flow()[1]) < 500, "a stretch across the date line is not filed all around the world"
    _, better = _forecast(index, _seen(way, first=NOW - 200.0, now=NOW, speed_kts=280.0), home, now=NOW)
    assert better.enters_alert_radius and "earlier flights" in better.reason
    assert better.projected_closest_km < 5.0


def test_what_counts_as_landed():
    for airport, end in (("EGLL", "27R"), ("RJTT", "34L"), ("KDEN", "35R")):
        threshold, final = _runway(airport, end)
        field = _field_height_m(airport)
        for km in (2.0, 8.0, 15.0):
            here = project_point(*threshold, km, final + 180.0)
            glide = field + 52.0 * km
            assert landing_place(*here, glide, final, -3.5), f"{airport}: on the glide path, {km} km out"
            assert not landing_place(*here, glide + 2500.0, final, 0.0), "far above it: an overflight"
            assert not landing_place(*here, glide, final, 8.0), "climbing: a go-around or a take-off"
            if km > 4.0:
                other = landing_place(*here, glide, final + 180.0, -3.5)
                assert other is None or haversine_km(*other, *threshold) > 10.0, "flying away from this runway, at most towards another one"
        assert landing_place(*threshold, None, None, on_ground=True)
    assert landing_place(45.0, -40.0, 200.0, 90.0, -3.0) is None, "there is no runway in the middle of the ocean"


# ── the recorder ─────────────────────────────────────────────────────────────


def _report(callsign: str, lat: float, lon: float, at: float, **more) -> SimpleNamespace:
    return SimpleNamespace(callsign=callsign, latitude=lat, longitude=lon, altitude=3000.0, heading=90.0, aircraft_type="A321", timestamp=at, **more)


async def test_recording_never_waits_for_the_disk(recorded):  # noqa: F811
    """Somebody else holds the file for a while. The alert loop goes on, and nothing is lost."""
    service = SimpleNamespace(_last_sample={})
    await volume.observe_route_volume(service, _report("THY1", 41.0, 28.0, NOW), now=NOW)
    volume.tracks.flush()
    blocker = sqlite3.connect(recorded, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.perf_counter()
    for n in range(300):
        await volume.observe_route_volume(service, _report(f"THY{n}", 41.0, 28.5, NOW + 60.0), now=NOW + 60.0)
    assert time.perf_counter() - started < 0.5
    writing = asyncio.create_task(asyncio.to_thread(volume.tracks.flush))
    await asyncio.sleep(0.2)
    blocker.execute("ROLLBACK")
    await writing
    blocker.close()
    with sqlite3.connect(recorded) as conn:
        assert conn.execute("SELECT count(*), min(aircraft_type) FROM route_days").fetchone() == (300, "A321")
        assert conn.execute("SELECT json_array_length(points_json) FROM route_days WHERE callsign = 'THY1'").fetchone() == (2,)


async def test_a_position_is_recorded_once_and_with_its_own_time(recorded):  # noqa: F811
    """The same report arrives in three pictures, the last one 40 s old by then."""
    service = SimpleNamespace(_last_sample={})
    for late in (5.0, 20.0, 40.0):
        await volume.observe_route_volume(service, _report("THY1", 41.0, 28.0, NOW), now=NOW + late)
    (doc,) = await volume.load_route_docs("THY1", ["2026-12-23"])
    assert [p["t"] for p in doc["points"]] == [NOW]


async def test_nothing_is_recorded_on_a_full_disk_and_forecasts_go_on(recorded, monkeypatch):  # noqa: F811
    way = _fly((41.0, 28.0), [(90.0, 600.0)], speed_kts=250.0, altitude=lambda _t: 3000.0)
    await _record(way, "OLD1", NOW - 7200.0)
    index = RoutePointIndex()
    index.refresh(recorded)
    monkeypatch.setattr(volume, "disk_is_full", lambda: True)
    monkeypatch.setattr(sqlite3, "connect", lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")))
    before = volume.tracks.snapshot()["dropped"]
    await volume.observe_route_volume(SimpleNamespace(_last_sample={}), _report("THY1", 41.0, 28.0, NOW), now=NOW)
    assert volume.tracks.snapshot()["dropped"] == before + 1
    index._refreshed = -math.inf
    index.refresh(recorded)  # over the connection that is open already
    assert index.tracks_of("OLD1")


async def test_the_index_sees_a_flight_that_was_written_later_than_others(recorded):  # noqa: F811
    service, index = SimpleNamespace(_last_sample={}), RoutePointIndex()
    await volume.observe_route_volume(service, _report("AAA1", 41.0, 28.0, NOW - 50.0), now=NOW)
    await volume.observe_route_volume(service, _report("BBB2", 42.0, 28.0, NOW), now=NOW)
    volume.tracks.flush("BBB2")
    index.refresh(recorded)
    volume.tracks.flush("AAA1")  # its position is older than what the index has seen already
    index._refreshed = -math.inf
    index.refresh(recorded)
    assert index.tracks_of("AAA1") and index.tracks_of("BBB2")


def _rows(path, days, flights=40, points=50):
    """Many flights on many days, written straight into the file. The latest day was written last."""
    with contextlib.closing(volume._connect(path)) as conn, conn:
        for day in range(days):
            date = f"2026-12-{day + 1:02d}"
            for n in range(flights):
                t0 = 1000.0 * n + 86400.0 * day
                way = [{"t": t0 + 20.0 * i, "lat": 41.0 + n * 0.01, "lon": 28.0 + 0.02 * i, "altitude_m": 3000.0} for i in range(points)]
                conn.execute("INSERT OR REPLACE INTO route_days VALUES(?,?,?,?,?,?)", (f"FL{n}", date, t0, 9e9, "A320", json.dumps(way)))


def test_the_index_keeps_the_latest_flights_within_its_limit(recorded):  # noqa: F811
    whole = RoutePointIndex()
    _rows(recorded, days=12)
    whole.refresh(recorded)
    index = RoutePointIndex(max_bytes=whole.bytes_used() * 3 // 4)
    index.refresh(recorded)
    dates = lambda flight: [t.utc_date for t in index.tracks_of(flight)]  # noqa: E731
    assert index._max_bytes // 2 < index.bytes_used() <= index._max_bytes
    assert dates("FL0")[0] == "2026-12-12" and "2026-12-01" not in dates("FL39")
    _rows(recorded, days=16)  # four more days arrive while it is running
    index._refreshed = -math.inf
    index.refresh(recorded)
    assert index.bytes_used() <= index._max_bytes
    assert dates("FL0")[:4] == [f"2026-12-{day}" for day in (16, 15, 14, 13)] and dates("FL39")[-1] > "2026-12-04"
    tracks, cells = index.recorded_flow()
    assert None not in tracks and sum(map(len, cells.values())) == index._filed == sum(t.filed for t in tracks)
    assert index._points == sum(len(t.points) // 4 for t in tracks)


def test_the_tracks_on_disk_have_a_limit_and_the_oldest_days_go_first(recorded, monkeypatch):  # noqa: F811
    _rows(recorded, days=5)
    with contextlib.closing(volume._connect(recorded)) as conn:
        used = conn.execute("SELECT sum(length(points_json)) FROM route_days").fetchone()[0]
        monkeypatch.setattr(volume, "TRACKS_MAX_BYTES", used // 2)
        monkeypatch.setattr(volume, "_last_prune_mono", -math.inf)
        volume._prune_if_due(conn, 0.0)
        left = conn.execute("SELECT utc_date, count(*) FROM route_days GROUP BY 1 ORDER BY 1").fetchall()
        monkeypatch.setattr(volume, "TRACKS_MAX_BYTES", 10**9)
        monkeypatch.setattr(volume, "_last_prune_mono", -math.inf)
        volume._prune_if_due(conn, 0.0)
        assert conn.execute("SELECT utc_date, count(*) FROM route_days GROUP BY 1 ORDER BY 1").fetchall() == left
    assert left[-1] == ("2026-12-05", 40) and 1 <= len(left) <= 3


async def test_what_was_prepared_for_one_report_is_not_kept(recorded):  # noqa: F811
    """Near a busy airport it is about 0.2 MB for each aircraft, and there can be thousands of them."""
    way = _fly((41.0, 28.0), [(90.0, 1200.0)], speed_kts=250.0, altitude=lambda _t: 3000.0)
    for n in range(8):
        await _record(way, f"OLD{n}", NOW - 7200.0 - 86400.0 * n)
    index = RoutePointIndex()
    index.refresh(recorded)
    flow, home = LiveFlow(index), (41.0, 29.0)
    for n in range(30):
        now = NOW + 60.0 * n
        samples = [HistorySample(now - 10.0 * k, 41.0, 28.1 - 0.0153 * k, 3000.0, 250.0, 90.0, 0.0, 0.5) for k in (4, 3, 2, 1, 0)]
        said = predict_trajectory(samples, *home, 10.0, now=now, altitude_relevance=False)
        flow.refine(said, samples, aircraft_id=f"a{n}", callsign=f"NEW{n}", observer=1, observer_lat=home[0], observer_lon=home[1], radius_km=10.0, now=now)
    assert any(kept[1] for kept in flow._traffic.values()), "nothing was found, so this test shows nothing"
    assert len(flow._traffic) <= 2 and len(flow._known) <= 7
    assert sum(kept[1] is not None for kept in flow._known.values()) <= 2


async def test_waiting_positions_are_written_when_the_server_stops(recorded):  # noqa: F811
    recorder = volume.TrackRecorder()
    recorder.put("THY1", "2026-12-23", {"t": NOW, "lat": 41.0, "lon": 28.0}, seen_at=NOW, aircraft_type="B77W")
    await asyncio.to_thread(recorder.close)
    with sqlite3.connect(recorded) as conn:
        assert conn.execute("SELECT callsign, aircraft_type FROM route_days").fetchall() == [("THY1", "B77W")]


# ── the archive ──────────────────────────────────────────────────────────────


def _daily_flight(days: int, *, home=None, callsign="UAL1175", airport="KLAX", end="24R", at_hour=12.0):
    """The same flight over the same house on each of the last days, as (day, archive file) with the newest day first."""
    threshold, final = _runway(airport, end)
    home = home or project_point(*threshold, 30.0, final + 180.0)
    way = _fly(project_point(*home, 80.0, final + 180.0), [(final, 1250.0)], speed_kts=250.0, altitude=lambda _t: 2100.0)
    today = datetime(2026, 12, 24, tzinfo=timezone.utc)
    first = today.timestamp() + at_hour * 3600.0 - _pass(way, home)[1]
    out = []
    for ago in range(1, days + 1):
        day = today - timedelta(days=ago)
        file = _archive_file(way, callsign, f"a000{ago:02d}", first=first - 86400.0 * ago, day_start=day.timestamp(), speed_kts=250.0)
        out.append((day.date().isoformat(), file))
    return home, way, first, today, out


def test_a_new_region_is_filled_in_later_and_the_day_stays_in_use(tmp_path):
    store = RouteIndexStore(tmp_path / "archive")
    home, _, _, today, days = _daily_flight(3)
    here, there = Region(round(home[0], 1), round(home[1], 1), 450.0), Region(41.0, 29.0, 450.0)
    for day, file in days:
        store.write_day_partition(day, segment_readsb_trace(file, utc_date=day, regions=Regions([here])), reference_utc=today, regions=Regions([here]))
    queue = lambda *regions: [d.isoformat() for d in store.priority_backfill_queue(reference_utc=today, max_days=3, regions=Regions(regions))]  # noqa: E731
    assert queue(here) == []
    assert queue(here, there) == [day for day, _ in days], "somebody in Istanbul has joined: these days lack their region"
    newest = days[0][0]
    store.mark_day_in_progress(DiscoveredRelease(newest, "adsblol/globe_history", newest, "prod-0", "", 1, ()))
    assert newest in store.list_complete_days(), "the old file is in use until the new one is there"
    store.mark_day_failed(newest, "connection lost")
    assert newest in store.list_complete_days()
    store.write_day_partition(newest, [], reference_utc=today, regions=Regions([here, there]))
    assert queue(here, there) == [day for day, _ in days[1:]]


async def test_regions_survive_a_restart_and_neighbours_share_one(tmp_path):
    archive = LocalRegionalRouteFallback(root_dir=tmp_path / "archive", auto_start_ingestor=False)
    for lat, lon in ((41.0, 29.0), (41.4, 28.2), (34.0, -118.2)):
        archive.passes_near(["THY1"], user_lat=lat, user_lon=lon, radius_km=10.0, now_utc=NOW)
    assert len(archive._regions().all) == 2
    again = LocalRegionalRouteFallback(root_dir=tmp_path / "archive", auto_start_ingestor=False)
    again.passes_near(["THY1"], user_lat=41.0, user_lon=29.0, radius_km=10.0, now_utc=NOW)
    assert set(again._regions().all) == set(archive._regions().all)


def _old_form(path) -> None:
    """Turn a day file into what releases before 8.8.0 wrote."""
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE leg_cells (cell_id TEXT NOT NULL, leg_id TEXT NOT NULL);"
            "INSERT INTO leg_cells SELECT c.cell_id, l.leg_id FROM cell_times c JOIN legs l ON l.rowid = c.leg;"
            "CREATE INDEX idx_leg_cells ON leg_cells(cell_id); DROP TABLE cell_times;"
        )


def test_day_files_of_older_releases_are_read_and_converted(tmp_path):
    store = RouteIndexStore(tmp_path / "archive")
    home, _, _, today, days = _daily_flight(4)
    for day, file in days:
        store.write_day_partition(day, segment_readsb_trace(file, utc_date=day), reference_utc=today)
        _old_form(store.day_db_path(day))
    now = today.timestamp() + 11.5 * 3600.0
    ask = lambda: sorted(  # noqa: E731
        (p.callsign, p.days_ago, round(p.km, 2)) for p in store.passes_at_this_hour(*home, 10.0, from_ts=now, to_ts=now + 3600.0, days=5)[0]
    )
    before = ask()
    assert [row[:2] for row in before] == [("UAL1175", ago) for ago in (1, 2, 3, 4)]
    converted = [store.convert_old_day() for _ in range(5)]
    assert converted == [day for day, _ in days] + [None]
    assert ask() == before


def test_a_flight_over_midnight_is_one_flight_whoever_stored_it(tmp_path):
    """8.7.0 stored the whole flight with the second day and kept the cut piece with the first one."""
    store = RouteIndexStore(tmp_path / "archive")
    home, way, first, today, _ = _daily_flight(0, at_hour=0.03)
    pieces = {}
    for ago in (2, 1):
        start = today.timestamp() - 86400.0 * ago
        file = _archive_file(way, "UAL1175", "a00001", first=first - 86400.0, day_start=start, speed_kts=250.0)
        pieces[ago] = segment_readsb_trace(file, utc_date=datetime.fromtimestamp(start, timezone.utc).date().isoformat())
    (tail,), (head,) = pieces[2], pieces[1]
    whole = stitch_midnight_legs(tail, head)
    for name, second in (("in two pieces", head), ("by 8.7.0", whole)):
        store = RouteIndexStore(tmp_path / name)
        store.write_day_partition(tail.utc_date, [tail], reference_utc=today)
        store.write_day_partition(head.utc_date, [second], reference_utc=today)
        legs = store.query_callsign_legs("UAL1175", start_date_iso="2026-12-20", end_date_iso="2026-12-24")
        assert [(round(leg.start_ts), round(leg.end_ts)) for leg in legs] == [(round(tail.start_ts), round(head.end_ts))], name
        near = RouteOracleEngine(store).passes_near(["UAL1175"], user_lat=home[0], user_lon=home[1], radius_km=10.0, now_utc=today.timestamp())
        assert len(near["UAL1175"]) == 1, name


def test_usual_flights_are_counted_on_the_days_this_place_was_recorded(tmp_path):
    """The archive holds ten days, but only the last four with this region. The flight came on all four."""
    store = RouteIndexStore(tmp_path / "archive")
    home, _, _, today, days = _daily_flight(10)
    here, there = Region(round(home[0], 1), round(home[1], 1), 450.0), Region(41.0, 29.0, 450.0)
    for n, (day, file) in enumerate(days):
        regions = Regions([here, there] if n < 4 else [there])
        store.write_day_partition(day, segment_readsb_trace(file, utc_date=day, regions=regions), reference_utc=today, regions=regions)
    _, usual = RouteOracleEngine(store).project_next60_batch(
        user_lat=home[0], user_lon=home[1], alert_radius_km=10.0, now_utc=today.timestamp() + 11.5 * 3600.0, aircraft_list=[],
    )
    assert [(c.callsign, c.sample_count) for c in usual] == [("UAL1175", 4)]
    assert usual[0].expected_eta_s == pytest.approx(1800.0, abs=60.0)


# ── the client of the archive ────────────────────────────────────────────────

HOME = (51.5007, -0.1246)


def _question(icao="400001", **more) -> RouteOracleQuery:
    lat, lon = project_point(*HOME, 40.0, 0.0)
    return RouteOracleQuery(**{**dict(
        callsign="BAW1", icao24=icao, now_utc=time.time(), latitude=lat, longitude=lon, altitude_ft=9000.0, ground_speed_kt=250.0,
        track_deg=180.0, vertical_rate_fpm=0.0, user_lat=HOME[0], user_lon=HOME[1], alert_radius_km=15.0, live_eta_to_radius_s=200.0,
        live_current_distance_km=40.0,
    ), **more})


def _client(handler, tmp_path) -> archive_client.RouteOracleClient:
    return archive_client.RouteOracleClient(
        base_url="https://archive.test", fallback=LocalRegionalRouteFallback(root_dir=tmp_path / "archive", auto_start_ingestor=False),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def _answered(client) -> None:
    await asyncio.gather(*(search.task for search in client._inflight.values()))


async def test_neighbours_share_one_search(tmp_path):
    asked = []

    async def _slow(request):
        asked.append(request)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"action": "CONFIRM_NOTIFY", "callsign": "BAW1"})

    client = _client(_slow, tmp_path)
    looks = [await client.poll_or_start_evaluation(user_id=user, query=_question()) for user in range(30)]
    assert looks[0].status == "STARTED" and {look.status for look in looks[1:]} == {"PENDING"}
    await asyncio.sleep(0)
    assert client.cancel_search(0, "400001") is False, "29 others still wait for it"
    await _answered(client)
    assert [(await client.poll_or_start_evaluation(user_id=user, query=_question())).status for user in (1, 2)] == ["READY"] * 2
    assert len(asked) == 1


async def test_an_alert_that_is_held_back_stays_so_while_the_answer_is_renewed(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(archive_client, "time", SimpleNamespace(monotonic=lambda: clock.now))
    gate = asyncio.Event()
    gate.set()

    async def _answer(_request):
        await gate.wait()
        return httpx.Response(200, json={"action": "SUPPRESS_TURN_EXPECTED", "callsign": "BAW1"})

    client = _client(_answer, tmp_path)
    look = lambda: client.poll_or_start_evaluation(user_id=1, query=_question())  # noqa: E731
    assert (await look()).status == "STARTED"
    await _answered(client)
    gate.clear()  # from now on the archive takes its time
    for _ in range(2):
        clock.now += 6.0
        result = await look()
        assert (result.status, result.decision and result.decision.action) == ("READY", "SUPPRESS_TURN_EXPECTED")
    clock.now += 20.0  # it never answers: then the live prediction decides again
    assert (await look()).status == "TIMEOUT_FAIL_OPEN"


async def test_held_alerts_together_cost_a_round_a_quarter_of_a_second(tmp_path):
    slow = False

    async def _answer(_request):
        await asyncio.sleep(2.0 if slow else 0.0)
        return httpx.Response(200, json={"action": "HOLD_UNTIL_LAST_TURN", "callsign": "BAW1"})

    client = _client(_answer, tmp_path)
    for n in range(12):
        await client.poll_or_start_evaluation(user_id=1, query=_question(f"4000{n:02x}"))
    await _answered(client)
    for cached in client._cache.values():
        cached.renew_at = 0.0
    slow, started = True, time.monotonic()
    looks = [await client.poll_or_start_evaluation(user_id=1, query=_question(f"4000{n:02x}")) for n in range(12)]
    assert time.monotonic() - started < 0.4
    assert {look.decision.action for look in looks} == {"HOLD_UNTIL_LAST_TURN"}


async def test_too_many_requests_is_a_pause_and_not_a_failure(tmp_path):
    asked = []

    def _busy(request):
        asked.append(request)
        return httpx.Response(429, headers={"Retry-After": "30"})

    client = _client(_busy, tmp_path)
    for n in range(8):
        result = await client.poll_or_start_evaluation(user_id=1, query=_question(f"40000{n}"), inline_wait_s=1.0)
        assert result.decision.action == "FALLBACK_LIVE_ETA"
    assert len(asked) == 1 and client.circuit_state == "CLOSED"
    assert not client._fallback.active


# ── where a flight is going ──────────────────────────────────────────────────

IST = {"icao_code": "LTFM", "iata_code": "IST", "name": "Istanbul", "latitude": 41.2753, "longitude": 28.7519}
LHR = {"icao_code": "EGLL", "iata_code": "LHR", "name": "Heathrow", "latitude": 51.4700, "longitude": -0.4543}
AYT = {"icao_code": "LTAI", "iata_code": "AYT", "name": "Antalya", "latitude": 36.8987, "longitude": 30.8005}


class _Routes:
    """Both route sources. ``known`` and ``lol`` hold what they answer: (origin, destination), or an HTTP status."""

    def __init__(self, monkeypatch, known=404, lol=404):
        self.known, self.lol, self.asked = known, lol, []
        self.clock = SimpleNamespace(now=5000.0)
        monkeypatch.setattr(route_guard, "time", SimpleNamespace(monotonic=lambda: self.clock.now))
        monkeypatch.setattr(monitor, "_provider_manager", providers.ProviderManager())
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        monkeypatch.setattr(providers, "_http_client", client)
        self.resolver = route_guard.DestinationResolver()
        monkeypatch.setattr(route_guard, "destination_resolver", self.resolver)

    async def _answer(self, request):
        source = "adsbdb" if "adsbdb" in request.url.host else "adsb.lol"
        self.asked.append(source)
        await asyncio.sleep(0)
        answer = self.known if source == "adsbdb" else self.lol
        if isinstance(answer, int):
            return httpx.Response(answer)
        origin, destination = answer
        if source == "adsbdb":
            return httpx.Response(200, json={"response": {"flightroute": {"origin": origin, "destination": destination}}})
        airports = [{"icao": a["icao_code"], "iata": a["iata_code"], "lat": a["latitude"], "lon": a["longitude"]} for a in (origin, destination)]
        return httpx.Response(200, json={"callsign": "THY1", "airport_codes": "A-B", "plausible": True, "_airports": airports})

    async def settle(self):
        tasks = [*self.resolver._inflight.values(), *self.resolver._confirming]
        if tasks:
            await asyncio.gather(*tasks)
        await asyncio.sleep(0)


def _flying(lat, lon, **more):
    return SimpleNamespace(**{**dict(
        callsign="THY1", icao24="4bb001", latitude=lat, longitude=lon, altitude=9000.0, heading=100.0, velocity=230.0, ground_speed=447.0,
        vertical_rate_mps=0.0, on_ground=False,
    ), **more})


async def test_one_question_per_flight_for_everybody_and_for_hours(monkeypatch):
    routes = _Routes(monkeypatch, known=(LHR, IST))
    service = route_history.RouteHistoryService()
    for _ in range(50):  # the alert loop, for fifty people
        assert routes.resolver.lookup(_flying(48.0, 12.0)) == (None, True)
    waiting = [asyncio.create_task(service.resolve_route(_flying(48.0, 12.0))) for _ in range(5)]  # Next 60, for five more
    await asyncio.sleep(0)
    waiting[0].cancel()  # one of them does not want to wait any longer
    found = await asyncio.gather(*waiting[1:])
    assert {route.destination.iata for route in found} == {"IST"}
    for hour in range(5):  # it flies on, and the question is not asked again
        routes.clock.now += 3600.0
        entry, pending = routes.resolver.lookup(_flying(48.0 - hour, 12.0 + 3.0 * hour))
        assert entry.state == "resolved" and not pending
    assert routes.asked == ["adsbdb"]
    assert service.cached_route("THY 1").destination.iata == "IST"


async def test_whether_a_route_fits_is_decided_for_every_position(monkeypatch):
    """The callsign is known as London to Istanbul. Over Spain that cannot be right, over Austria it can."""
    routes = _Routes(monkeypatch, known=(LHR, IST))
    routes.resolver.lookup(_flying(38.0, -4.0))
    await routes.settle()
    assert routes.resolver.lookup(_flying(38.0, -4.0))[0].state == "unavailable"
    assert routes.resolver.lookup(_flying(47.5, 13.0))[0].resolution.route.destination.iata == "IST"
    assert routes.asked.count("adsbdb") == 1


async def test_an_unknown_flight_is_asked_about_less_and_less_often(monkeypatch):
    routes = _Routes(monkeypatch)
    asked_at = []
    for _ in range(0, 24 * 3600, 60):
        before = routes.asked.count("adsbdb")
        entry, pending = routes.resolver.lookup(_flying(48.0, 12.0))
        assert entry is not None or pending
        await routes.settle()
        if routes.asked.count("adsbdb") > before:
            asked_at.append(routes.clock.now - 5000.0)
        routes.clock.now += 60.0
    gaps = [b - a for a, b in zip(asked_at, asked_at[1:])]
    assert gaps[:5] == [600.0, 1200.0, 2400.0, 4800.0, 9600.0] and max(gaps) <= 6 * 3600.0


async def test_adsb_lol_is_only_asked_within_its_daily_allowance(monkeypatch):
    routes = _Routes(monkeypatch)
    for n in range(200):
        routes.resolver.lookup(_flying(48.0, 12.0, callsign=f"THY{n}"))
        await routes.settle()
    assert routes.asked.count("adsbdb") == 200
    assert routes.asked.count("adsb.lol") <= 12, "500 a day are allowed for the whole server"


async def test_a_wrong_route_does_not_hold_back_an_alert_when_the_other_source_knows_better(monkeypatch):
    """adsbdb says the flight ends in Istanbul, just before the user. adsb.lol knows that it goes on to Antalya."""
    routes = _Routes(monkeypatch, known=(LHR, IST), lol=(LHR, AYT))
    ac = _flying(42.0, 27.2, altitude=11000.0, heading=130.0)
    path = [SimpleNamespace(seconds=float(t), latitude=42.0 - 0.0012 * t, longitude=27.2 + 0.0024 * t) for t in range(0, 900, 30)]
    pred = SimpleNamespace(stale=False, current_distance_km=250.0, radius_entry_s=850.0, time_to_cpa_s=880.0, path=path)
    look = lambda: route_guard.evaluate_destination_path(  # noqa: E731
        None, ac, pred, user_lat=40.95, user_lon=29.35, alert_radius_km=10.0, current_samples=[],
    )
    await look()
    await routes.settle()
    first = await look()
    assert first.suppress_alert and first.destination_code == "IST"
    await routes.settle()
    second = await look()
    assert not second.suppress_alert and "disagree" in second.reason
    assert routes.asked == ["adsbdb", "adsb.lol"]


async def test_an_alert_waits_only_a_moment_for_a_route(monkeypatch):
    routes = _Routes(monkeypatch)
    started = asyncio.Event()

    async def _never(*_a):
        started.set()
        await asyncio.sleep(3600.0)

    monkeypatch.setattr(routes.resolver, "_refresh", _never)

    async def held(entry_s: float) -> bool:
        pred = SimpleNamespace(stale=False, current_distance_km=80.0, radius_entry_s=entry_s, time_to_cpa_s=entry_s + 20.0, path=[])
        result = await route_guard.evaluate_destination_path(
            None, _flying(42.0, 28.0), pred, user_lat=41.0, user_lon=29.0, alert_radius_km=10.0, current_samples=[],
        )
        return result.suppress_alert

    seen = []
    for _ in range(4):
        seen.append(await held(240.0))
        routes.clock.now += 5.0
    assert seen == [False, True, True, False]
    routes.clock.now -= 15.0
    assert not await held(40.0), "the pass is 40 s away: too late to wait for anything"
    routes.resolver.clear()


# ── terrain ──────────────────────────────────────────────────────────────────


def _tile(height_m: float) -> bytes:
    value = height_m + 32768.0
    picture = io.BytesIO()
    Image.new("RGB", (256, 256), (int(value // 256), int(value % 256), 0)).save(picture, "PNG")
    return picture.getvalue()


async def test_a_map_with_holes_is_not_kept(recorded, monkeypatch):  # noqa: F811
    asked, broken = [], True

    def _answer(request):
        asked.append(request)
        return httpx.Response(503) if broken and len(asked) % 3 == 0 else httpx.Response(200, content=_tile(500.0))

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(horizon, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
    monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(_answer)))
    for memory, empty in (("_mem_cache", {}), ("_failed", {}), ("_tiles", OrderedDict())):
        monkeypatch.setattr(horizon, memory, empty)
    home, _ = _runway("LOWI", "26")

    async def warm_up():
        horizon.schedule_horizon_mask_warmup(*home)
        others = asyncio.all_tasks() - {asyncio.current_task()}
        if others:
            await asyncio.wait(others, timeout=10.0)

    await warm_up()
    assert horizon.cached_horizon_mask(*home) is None
    assert horizon.load_horizon_mask_sync(*home) is None, "half a map must not be stored"
    broken, before = False, len(asked)
    await warm_up()
    assert len(asked) == before, "it is not asked again right away"
    clock.now += 61.0
    await warm_up()
    assert len(asked) - before == 3, "only the missing parts"
    mask = horizon.cached_horizon_mask(*home)
    assert mask is not None and mask.observer_elevation_m == pytest.approx(500.0, abs=0.1)
    assert len(mask.sector_profiles) == 360 and mask.sector_profiles[17] == horizon.load_horizon_mask_sync(*home).sector_profiles[17]


async def test_the_alert_loop_never_reads_terrain_from_the_disk(recorded, monkeypatch):  # noqa: F811
    from app.worker import optional_work

    home, _ = _runway("LOWI", "26")
    monkeypatch.setattr(horizon, "_mem_cache", {})
    monkeypatch.setattr(horizon, "schedule_horizon_mask_warmup", lambda *_a: None)
    monkeypatch.setattr(optional_work.terrain_dem_cache, "get", lambda *_a, default=None, **_k: default)
    monkeypatch.setattr(sqlite3, "connect", lambda *_a, **_k: pytest.fail("a file was opened"))
    result = evaluate_cached_terrain_los(
        observer_lat=home[0], observer_lon=home[1], observer_elevation_m=580.0, aircraft_lat=home[0] + 0.1, aircraft_lon=home[1],
        aircraft_altitude_m=3000.0,
    )
    assert result.status == "unknown"


# ── Sun and Moon ─────────────────────────────────────────────────────────────


def test_crossings_are_found_as_precisely_as_with_a_point_every_millisecond():
    rnd = random.Random(8)
    for airport, end in (("EHAM", "27"), ("MMMX", "05R"), ("NZAA", "05R"), ("ZSPD", "17L")):
        home, ground = _runway(airport, end)[0], _field_height_m(airport)
        for _ in range(20):
            km, course, height, climb = rnd.uniform(1.0, 12.0), rnd.uniform(0, 360), rnd.uniform(300, 5000), rnd.uniform(-8, 8)
            middle, speed = project_point(*home, km, rnd.uniform(0, 360)), rnd.uniform(0.08, 0.25)

            def at(seconds: float) -> ProjectedPoint:
                lat, lon = project_point(*middle, speed * (seconds - 60.0), course)
                away = haversine_km(lat, lon, *home)
                return ProjectedPoint(seconds, lat, lon, away, away, ground + height + climb * (seconds - 60.0), course)

            aim = at(rnd.uniform(20.0, 100.0))
            azimuth, elevation = aircraft_az_el(*home, aim, ground)
            azimuth, elevation = azimuth + rnd.uniform(-2, 2), elevation + rnd.uniform(-2, 2)
            apart = lambda seconds: angular_separation_deg(*aircraft_az_el(*home, at(seconds), ground), azimuth, elevation)  # noqa: E731
            about = min((n / 4.0 for n in range(481)), key=apart)
            exact = min(apart(min(120.0, max(0.0, about + n / 1000.0))) for n in range(-250, 251))
            found = detect_crossing([at(3.0 * i) for i in range(41)], *home, azimuth, elevation, threshold_deg=1.0, observer_alt_m=ground)
            assert found.min_separation_deg == pytest.approx(exact, abs=0.06)


# ── weather ──────────────────────────────────────────────────────────────────


class _Weather:
    """Open-Meteo, MET Norway and METAR reports with a clock of their own. Cloud cover equals the hour of the day."""

    def __init__(self, monkeypatch):
        from app.intelligence import open_meteo_guard_v62 as guard, upper_air, weather_visibility_v61 as sky

        self.guard, self.sky, self.upper_air = guard, sky, upper_air
        self.start, self.passed, self.asked, self.open_meteo = 1_798_113_600.0, 0.0, [], 200
        self.others = 200
        clock = SimpleNamespace(time=lambda: self.start + self.passed, monotonic=lambda: 50_000.0 + self.passed)
        for module in (guard, sky, upper_air):
            monkeypatch.setattr(module, "time", clock)
        for module, memories in ((sky, ("_CELL_CACHE", "_FORECASTS", "_LOOKING", "_STATIONS", "_METAR_CACHE")), (upper_air, ("_CACHE", "_INFLIGHT")),
                                 (guard, ("_fallback_cache", "_fallback_inflight"))):
            for name in memories:
                monkeypatch.setattr(module, name, {})
        monkeypatch.setattr(sky, "nearest_metar_station_icao", lambda *_a: None)
        for name, value in (("_calls_left", 600.0), ("_calls_at", 50_000.0), ("_rate_limit_until_mono", 0.0), ("_consecutive_429s", 0)):
            monkeypatch.setattr(guard, name, value)
        monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(self._answer)))

    async def _answer(self, request):
        await asyncio.sleep(0)
        if "open-meteo" not in request.url.host:
            self.asked.append("met.no")
            row = {"time": "x", "data": {"instant": {"details": {"cloud_area_fraction": 77.0}}}}
            return httpx.Response(self.others, json={"properties": {"timeseries": [row]}})
        q = request.url.params
        self.asked.append("upper" if "hPa" in q["hourly"] else "sky")
        if self.open_meteo != 200:
            return httpx.Response(self.open_meteo)
        first = int((self.start + self.passed) // 3600) - int(q.get("past_hours", 0))
        hours = range(first, first + int(q["forecast_hours"]) + int(q.get("past_hours", 0)))
        stamps = [datetime.fromtimestamp(3600.0 * h, timezone.utc).strftime("%Y-%m-%dT%H:%M") for h in hours]
        values = [float(h % 24) for h in hours]
        return httpx.Response(200, json={"hourly": {"time": stamps, **{name: values for name in q["hourly"].split(",")}}})


async def test_clouds_are_asked_for_a_few_times_a_day_and_follow_the_clock(monkeypatch):
    weather = _Weather(monkeypatch)
    for _ in range(24 * 12):  # every five minutes for a day, for ten neighbours
        seen = await asyncio.gather(*(weather.sky.get_cell_sky_snapshot(41.01 + n / 1000.0, 29.0) for n in range(10)))
        hour = datetime.fromtimestamp(weather.start + weather.passed, timezone.utc)
        assert all(abs((snap.cloud_cover_total_pct - hour.hour - hour.minute / 60.0 + 12.0) % 24.0 - 12.0) <= 0.8 for snap in seen)
        weather.passed += 300.0
    assert weather.asked.count("sky") <= 9 and set(weather.asked) == {"sky"}


async def test_a_day_with_400_map_cells_stays_within_the_free_calls(monkeypatch):
    weather = _Weather(monkeypatch)
    cells = [(40.0 + n // 20, 10.0 + n % 20) for n in range(400)]
    cost = 0
    for _ in range(24 * 4):
        before = len(weather.asked)
        for lat, lon in cells:
            await weather.sky.get_cell_sky_snapshot(lat, lon)
            weather.upper_air.prefetch_upper_air_cell(lat, lon)
        await asyncio.sleep(0.01)
        cost += sum({"sky": 1.0, "upper": 1.8}.get(kind, 0.0) for kind in weather.asked[before:])
        weather.passed += 900.0
    assert 2_000 < cost <= 10_000, f"{cost:.0f} calls in a day, 10,000 are free"
    assert weather.asked.count("sky") >= 0.9 * 8 * 400, "contrails give way first, the clouds go on"


async def test_without_an_answer_the_last_known_sky_is_used(monkeypatch):
    weather = _Weather(monkeypatch)

    async def clouds_after(hours: float) -> float | None:
        weather.passed = hours * 3600.0
        return (await weather.sky.get_cell_sky_snapshot(41.0, 29.0)).cloud_cover_total_pct

    first = await clouds_after(0.0)
    weather.open_meteo, weather.others = 429, 500
    assert await clouds_after(9.0) == (first + 9.0) % 24.0, "the forecast of nine hours ago still covers this hour"
    asked = weather.asked.count("sky")
    assert await clouds_after(12.6) == (first + 9.0) % 24.0, "it ends here, so the last known sky stays for a while"
    for minutes in (16, 17, 18):
        await clouds_after(12.6 + minutes / 60.0)
    assert weather.asked.count("sky") <= asked + 2, "a source that refuses is left alone for a while"
    weather.others = 200
    assert await clouds_after(14.0) == 77.0, "the other weather service steps in"


async def test_one_who_gives_up_does_not_take_the_weather_away_from_the_others(monkeypatch):
    weather = _Weather(monkeypatch)
    waiting = [asyncio.create_task(weather.guard.fetch_fallback_weather(41.0, 29.0)) for _ in range(3)]
    await asyncio.sleep(0)
    waiting[0].cancel()
    answers = await asyncio.gather(*waiting, return_exceptions=True)
    assert isinstance(answers[0], asyncio.CancelledError)
    assert [answer["cloud_cover_pct"] for answer in answers[1:]] == [77.0, 77.0]
    assert weather.asked == ["met.no"]


async def test_upper_air_is_known_without_waiting_for_hours(monkeypatch):
    weather = _Weather(monkeypatch)
    assert weather.upper_air.get_cached_upper_air_layers(41.0, 29.0) is None
    weather.upper_air.prefetch_upper_air_cell(41.0, 29.0)
    await asyncio.gather(*weather.upper_air._INFLIGHT.values())
    await asyncio.sleep(0)
    weather.open_meteo = 503
    for _ in range(11):
        layers = weather.upper_air.get_cached_upper_air_layers(41.0, 29.0)
        hour = datetime.fromtimestamp(weather.start + weather.passed, timezone.utc).hour
        assert layers and layers[0].temperature_c == float(hour)
        weather.upper_air.prefetch_upper_air_cell(41.0, 29.0)
        await asyncio.sleep(0.005)
        weather.passed += 3600.0
