"""Failing proofs for prediction, turns and arrival times. Each test asserts the correct behaviour.

Flights follow real approaches: runway ends and field heights come from the compiled airport database,
turns are flown at standard rate, and tracks are stored with the app's own recorder or archive parser.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from app import operational_volume_v561 as volume
from app.aircraft.models import NormalizedAircraft
from app.intelligence import route_oracle_fallback_v68, traffic_flow
from app.intelligence.environment import detect_crossing
from app.intelligence.lifecycle import should_cancel_active_alert
from app.intelligence.route_history import RouteGateResult
from app.intelligence.route_oracle_client_v68 import RouteOracleClient
from app.intelligence.route_oracle_fallback_v68 import LocalRegionalRouteFallback
from app.intelligence.route_point_index import RoutePointIndex
from app.intelligence.traffic_flow import LiveFlow
from app.intelligence.trajectory import (
    KNOTS_TO_KM_S,
    HistorySample,
    ProjectedPoint,
    TrajectoryHistoryStore,
    bearing_deg,
    haversine_km,
    predict_trajectory,
    project_point,
)
from app.route_oracle import RouteIndexStore, RouteOracleEngine, RouteOracleQuery, ingestor, segment_readsb_trace
from app.route_oracle.models import DiscoveredRelease
from app.worker import monitor, v36
from app.worker.scale_v53 import build_user_spatial_index

AIRPORTS = Path(__file__).resolve().parents[1] / "data/aviation/compiled/global_airports.sqlite3"
FT = 3.28084


# ── helpers ──────────────────────────────────────────────────────────────────


def _runway(ident: str, end: str) -> tuple[tuple[float, float], float]:
    """Threshold and true heading of one runway end."""
    with sqlite3.connect(f"file:{AIRPORTS}?mode=ro&immutable=1", uri=True) as conn:
        rows = conn.execute(
            "SELECT le_ident, le_latitude_deg, le_longitude_deg, he_ident, he_latitude_deg, he_longitude_deg "
            "FROM runways WHERE airport_ident = ? AND closed = 0", (ident,),
        ).fetchall()
    for le, le_lat, le_lon, he, he_lat, he_lon in rows:
        if le == end:
            return (le_lat, le_lon), bearing_deg(le_lat, le_lon, he_lat, he_lon)
        if he == end:
            return (he_lat, he_lon), bearing_deg(he_lat, he_lon, le_lat, le_lon)
    raise LookupError((ident, end))


def _field_height_m(ident: str) -> float:
    with sqlite3.connect(f"file:{AIRPORTS}?mode=ro&immutable=1", uri=True) as conn:
        return float(conn.execute("SELECT elevation_m FROM airports WHERE ident = ?", (ident,)).fetchone()[0])


def _fly(start, legs, *, speed_kts: float, altitude, step_s: float = 5.0) -> list[tuple[float, float, float, float, float]]:
    """(seconds, lat, lon, altitude, heading) of one flight; legs = [(heading, seconds)], turns at 3 degrees a second."""
    (lat, lon), heading, t = start, legs[0][0], 0.0
    out = [(t, lat, lon, altitude(t), heading)]
    for wanted, seconds in legs:
        for _ in range(round(seconds / step_s)):
            turn = max(-3.0 * step_s, min(3.0 * step_s, (wanted - heading + 180.0) % 360.0 - 180.0))
            lat, lon = project_point(lat, lon, speed_kts * KNOTS_TO_KM_S * step_s, heading + turn / 2.0)
            heading, t = (heading + turn) % 360.0, t + step_s
            out.append((t, lat, lon, altitude(t), heading))
    return out


def _pass(way, home) -> tuple[float, float]:
    """Closest distance to home and when."""
    return min((haversine_km(lat, lon, *home), t) for t, lat, lon, _, _ in way)


def _seen(way, *, first: float, now: float, speed_kts: float, seconds: float = 45.0) -> list[HistorySample]:
    """What the live feed has delivered of a flight that began at ``first``."""
    return [
        HistorySample(first + t, lat, lon, altitude, speed_kts, heading, 0.0, 0.0, False)
        for t, lat, lon, altitude, heading in way
        if now - seconds <= first + t <= now
    ]


async def _record(way, callsign: str, first: float) -> None:
    recorder = SimpleNamespace(_last_sample={})
    for t, lat, lon, altitude, heading in way:
        aircraft = SimpleNamespace(
            callsign=callsign, latitude=lat, longitude=lon, altitude=altitude, heading=heading, aircraft_type="B738"
        )
        await volume.observe_route_volume(recorder, aircraft, now=first + t)
    volume.tracks.flush()


@pytest.fixture()
def recorded(tmp_path, monkeypatch) -> Path:
    """An empty store for recorded tracks."""
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path / "lab"))
    monkeypatch.setattr(volume, "_schedule_route_migration", lambda: None)
    return volume.route_db_path()


def _plane(sample: HistorySample, icao: str = "4ca8e1", callsign: str = "RYR12AB") -> SimpleNamespace:
    return SimpleNamespace(
        has_position=True, icao24=icao, callsign=callsign, aircraft_type="B738", display_type="B738",
        latitude=sample.latitude, longitude=sample.longitude, altitude=sample.altitude_m, ground_speed=sample.speed_kts,
        heading=sample.heading_deg, velocity=sample.speed_kts * 0.514444, vertical_rate_mps=sample.vertical_rate_mps,
        position_age_s=0.0, registration="EI-ABC", operator="Ryanair", source="adsb.lol", on_ground=False,
    )


def _user(home, radius_km: float, *, height_m: float | None = 0.0, **preferences) -> dict:
    return {
        "user_id": 7,
        "location": {"latitude": home[0], "longitude": home[1], "radius_km": radius_km, "elevation_m": height_m},
        "preferences": {"selected_categories": ["All Aircraft"], "custom_aircraft": [], "disabled_types": [], **preferences},
        "admin_control": {},
    }


class _States:
    """The approach_states collection."""

    def __init__(self):
        self.docs: dict = {}

    async def find_one(self, query, *_a, **_k):
        doc = self.docs.get((query["user_id"], query["aircraft_icao24"]))
        return dict(doc) if doc else None

    async def update_one(self, query, update, upsert=False, **_k):
        key = (query.get("user_id"), query.get("aircraft_icao24"))
        if key == (None, None):
            key = next(k for k, d in self.docs.items() if d.get("_id") == query["_id"])
        doc = self.docs.setdefault(key, {"_id": f"s-{len(self.docs)}", "user_id": key[0], "aircraft_icao24": key[1]})
        doc.update(update.get("$set") or {})
        for field in update.get("$unset") or {}:
            doc.pop(field, None)


@pytest.fixture()
def matcher(monkeypatch):
    """The real per-user matcher and real predictions; network, storage and delivery are replaced."""
    states, seen = _States(), SimpleNamespace(alerts=[], predictions=[])

    async def _gate(ac, *_a, **_k):
        return RouteGateResult(False, ac.callsign, "clear")

    async def _nothing(*_a, **_k):
        return None

    async def _oracle(**_k):
        return SimpleNamespace(status="DISABLED", decision=None)

    async def _send(_uid, ac, pred, stage, *_a, **_k):
        seen.alerts.append((stage, pred))
        return 1

    monkeypatch.setattr(monitor, "get_db", lambda: {"approach_states": states})
    monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore(max_age_s=120, max_samples=64))
    flow = LiveFlow(RoutePointIndex())
    for module in (monitor, traffic_flow, v36):
        monkeypatch.setattr(module, "live_flow", flow, raising=False)
    monkeypatch.setattr(monitor.route_history_service, "evaluate", _gate)
    monkeypatch.setattr(monitor.route_oracle_client, "poll_or_start_evaluation", _oracle)
    monkeypatch.setattr(
        monitor, "evaluate_pass_terrain_visibility",
        lambda **_k: SimpleNamespace(status="clear", reason_code="TERRAIN_CLEAR"),
    )
    monkeypatch.setattr(monitor, "prepare_phase1_evaluation_context", lambda **_k: None)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **k: seen.predictions.append(k["prediction"]))
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_k: None)
    monkeypatch.setattr(monitor, "_camera", _nothing)
    monkeypatch.setattr(monitor, "_environment", _nothing)
    monkeypatch.setattr(monitor, "send_or_update_approach", _send)
    return seen


# ── recorded traffic ─────────────────────────────────────────────────────────


async def test_prediction_1_running_alert_loop_uses_the_recorded_traffic(matcher, recorded, monkeypatch):
    """Amsterdam 27: aircraft come up from the south and turn onto final right above the user."""
    threshold, final = _runway("EHAM", "27")
    home = project_point(*threshold, 12.0, final + 180.0)
    joins_final = project_point(*threshold, 21.0, final + 180.0)
    start = project_point(*joins_final, 24.0, final - 90.0)  # south of it, flying north
    way = _fly(start, [(final + 90.0, 205.0), (final, 200.0)], speed_kts=220.0, altitude=lambda _t: 900.0)
    now = time.time()
    for i in range(4):
        await _record(way, f"KLM10{i}", now - 3600.0 - 900.0 * i)

    at = 145.0  # still flying north, some 6 km before the turn
    live = _seen(way, first=now - at, now=now, speed_kts=220.0)
    for sample in live[:-1]:
        monitor._history.add("4ca8e1", sample)
    user = _user(home, 5.0)
    fields = {k: v for k, v in vars(_plane(live[-1])).items() if k in NormalizedAircraft.model_fields}
    sky = v36.Sky()

    async def _nothing(*_a, **_k):
        return None

    async def _same(users):
        return users

    async def _users():
        return [user]

    monkeypatch.setattr(v36, "sky", sky)
    monkeypatch.setattr(v36, "lookout", v36.Lookout(sky))
    monkeypatch.setattr(v36.lookout, "ensure_running", lambda: None)
    monkeypatch.setattr(v36, "_people", {})
    monkeypatch.setattr(v36, "_attach_admin_controls", _same)
    monkeypatch.setattr(v36, "_record_v36_metrics", _nothing)
    monkeypatch.setattr(monitor, "_record_worker_heartbeat", _nothing)
    monkeypatch.setattr(monitor, "_get_active_users", _users)

    monkeypatch.setattr(monitor.live_flow, "REUSE_S", -1.0)  # the rounds are 5 s apart in reality, here they are not
    for age_s in (0.6, 0.3, 0.0):  # three rounds of the loop app/main.py runs, each with a new report
        report = NormalizedAircraft(**fields, timestamp=now - age_s)
        sky.take([report], time.time(), build_user_spatial_index([user]))
        v36._last_user_processed_mono.clear()
        await v36.run_monitor_cycle_v36()
        running = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if running:
            await asyncio.wait(running, timeout=2.0)

    index = RoutePointIndex()
    index.refresh(recorded)
    known = LiveFlow(index).refine(
        predict_trajectory(live, *home, 5.0, now=now, user_altitude_m=0.0), live, aircraft_id="4ca8e1", callsign="RYR12AB",
        observer=1, observer_lat=home[0], observer_lon=home[1], radius_km=5.0, observer_altitude_m=0.0, now=now,
    )
    assert known.enters_alert_radius, "set-up: the recorded tracks do show that this aircraft will come over"

    assert matcher.predictions, "the loop did look at the aircraft"
    assert monitor.live_flow._index.recorded_flow()[1], "the alert loop never loads the recorded tracks"
    assert matcher.predictions[-1].enters_alert_radius, matcher.predictions[-1].reason


async def test_prediction_2_announced_pass_is_not_taken_back_while_it_is_still_expected(recorded):
    """Amsterdam 27, home under the final: three of five earlier flights came over, then two more turned off."""
    threshold, final = _runway("EHAM", "27")
    home = project_point(*threshold, 12.0, final + 180.0)
    start = project_point(*home, 70.0, final + 180.0)
    comes = _fly(start, [(final, 700.0)], speed_kts=220.0, altitude=lambda t: 3300.0 - 4.0 * t)
    leaves = _fly(start, [(final, 330.0), (final + 70.0, 370.0)], speed_kts=220.0, altitude=lambda t: 3300.0 - 4.0 * t)
    now = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc).timestamp()
    for i, way in reversed(list(enumerate((comes, leaves, comes, leaves, comes)))):
        await _record(way, f"OLD{i}", now - 3600.0 - 600.0 * i)
    index = RoutePointIndex()
    index.refresh(recorded)
    flow = LiveFlow(index)

    def look(at: float):
        moment = now + at - 100.0
        live = _seen(comes, first=now - 100.0, now=moment, speed_kts=220.0)
        line = predict_trajectory(live, *home, 5.0, now=moment, user_altitude_m=0.0)
        assert line.enters_alert_radius, "set-up: the aircraft flies straight at the user"
        return flow.refine(
            line, live, aircraft_id="484161", callsign="KLM123", observer=1, observer_lat=home[0], observer_lon=home[1],
            radius_km=5.0, observer_altitude_m=0.0, now=moment,
        )

    first = look(100.0)
    assert first.enters_alert_radius and first.projected_closest_km <= 5.0, "set-up: the pass is announced"

    for i in range(2):
        await _record(leaves, f"NEW{i}", now - 960.0 + 60.0 * i)
    index._refreshed = -math.inf
    index.refresh(recorded)
    second = look(130.0)
    _, forecast, expected = flow._known[(1, "484161")]
    assert expected and 0.35 <= forecast.probability < 0.5, "set-up: the pass is still expected, by a smaller share"

    assert second.projected_closest_km <= 5.0, f"still expected, but {second.projected_closest_km:.1f} km away: {second.reason}"
    assert second.enters_alert_radius
    assert not should_cancel_active_alert(second, first.projected_closest_km, 5.0)


@pytest.mark.parametrize("cut", ["at midnight UTC", "by lost reception"])
async def test_prediction_3_recorded_tracks_that_end_in_the_air_did_not_turn_off(recorded, cut):
    """Los Angeles 24R: the same daily flight, always overhead. Tracks are stored per UTC day, and reception has gaps."""
    threshold, final = _runway("KLAX", "24R")
    home = project_point(*threshold, 30.0, final + 180.0)
    start = project_point(*home, 80.0, final + 180.0)
    way = _fly(start, [(final, 800.0)], speed_kts=250.0, altitude=lambda _t: 2100.0)
    closest, overhead_after = _pass(way, home)
    assert closest < 0.5
    midnight = datetime(2026, 12, 24, tzinfo=timezone.utc).timestamp()
    known, overhead = way, midnight + 90.0  # four in the afternoon in Los Angeles
    if cut == "by lost reception":  # nobody receives these flights during the last 13 km before the user
        known, overhead = [row for row in way if row[0] < overhead_after - 100.0], midnight - 6 * 3600.0
    first = overhead - overhead_after
    for day in range(5, 0, -1):
        await _record(known, "UAL1175", first - 86400.0 * day + 11.0 * day)
    index = RoutePointIndex()
    index.refresh(recorded)

    now = overhead - 200.0  # 200 s before the pass: an alert is out by now
    live = _seen(way, first=first, now=now, speed_kts=250.0)
    line = predict_trajectory(live, *home, 5.0, now=now, user_altitude_m=0.0)
    assert line.enters_alert_radius, "set-up: the aircraft flies straight at the user"
    better = LiveFlow(index).refine(
        line, live, aircraft_id="a1b2c3", callsign="UAL1175", observer=1, observer_lat=home[0], observer_lon=home[1],
        radius_km=5.0, observer_altitude_m=0.0, now=now,
    )
    assert better.enters_alert_radius, f"none of the five earlier flights turned off, yet: {better.reason}"


async def test_prediction_7_recorded_tracks_keep_the_aircraft_type(recorded, monkeypatch):
    """Next 60 filters recurring flights by type, and an unknown type passes every filter."""
    from app.intelligence import route_observe_guard_v44 as queue_guard

    monkeypatch.setattr(queue_guard, "_BASE_OBSERVE", volume.observe_route_volume)  # as in the running app
    home, _ = _runway("EGLL", "27R")
    recorder = SimpleNamespace(_last_sample={})
    aircraft = SimpleNamespace(
        callsign="UAE003", latitude=home[0], longitude=home[1], altitude=900.0, heading=270.0, aircraft_type="A388"
    )
    await queue_guard.observe_queued(recorder, aircraft)
    volume.tracks.flush()
    stored = list(RoutePointIndex().nearest(recorded, *home, 5.0, "2000-01-01"))
    assert [hit.callsign for hit in stored] == ["UAE003"], "set-up: the position is stored"
    assert stored[0].aircraft_type == "A388"


# ── flight archive ───────────────────────────────────────────────────────────


def _archive_file(way, callsign: str, icao: str, *, first: float, day_start: float, speed_kts: float) -> dict:
    """What the archive's file for one UTC day holds of a flight (readsb trace format)."""
    return {"icao": icao, "timestamp": day_start, "trace": [
        [first + t - day_start, lat, lon, altitude * FT, speed_kts, heading, 0, 0, {"flight": callsign}]
        for t, lat, lon, altitude, heading in way
        if 0.0 <= first + t - day_start < 86400.0
    ]}


def _archive_query(way, home, *, callsign: str, first: float, now: float, speed_kts: float, radius_km: float) -> RouteOracleQuery:
    """The question the alert loop asks about a live aircraft."""
    here = _seen(way, first=first, now=now, speed_kts=speed_kts)[-1]
    away = haversine_km(here.latitude, here.longitude, *home)
    return RouteOracleQuery(
        callsign=callsign, icao24="a0ffff", now_utc=now, latitude=here.latitude, longitude=here.longitude,
        altitude_ft=here.altitude_m * FT, ground_speed_kt=speed_kts, track_deg=here.heading_deg, vertical_rate_fpm=0.0,
        user_lat=home[0], user_lon=home[1], alert_radius_km=radius_km, live_eta_to_cpa_s=away / (speed_kts * KNOTS_TO_KM_S),
        live_projected_cpa_km=0.1, live_current_distance_km=away,
    )


@pytest.mark.parametrize("cut", [
    "at midnight, newest day downloaded first", "at midnight, one new day at a time", "by lost reception",
])
def test_prediction_4_archived_flights_that_end_in_the_air_did_not_turn_away(tmp_path, cut):
    """Los Angeles 24R: the daily flight always passes overhead. The archive has one file per UTC day, and gaps in reception."""
    threshold, final = _runway("KLAX", "24R")
    home = project_point(*threshold, 30.0, final + 180.0)
    way = _fly(project_point(*home, 80.0, final + 180.0), [(final, 800.0)], speed_kts=250.0, altitude=lambda _t: 2100.0)
    closest, overhead_after = _pass(way, home)
    assert closest < 0.5
    today = datetime(2026, 12, 24, tzinfo=timezone.utc)
    known, overhead = way, today.timestamp() + 120.0
    if cut == "by lost reception":  # nobody received it during the last 13 km before the user
        known, overhead = [row for row in way if row[0] < overhead_after - 100.0], today.timestamp() + 43200.0
    first = overhead - overhead_after
    store = RouteIndexStore(tmp_path / "archive", max_bytes=200 * 1024 * 1024, rolling_days=30)
    days = store.priority_backfill_queue(reference_utc=today, max_days=6)  # the order the app downloads them in
    for day in reversed(days) if cut.endswith("at a time") else days:
        start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
        legs = []
        for passes_on in (day, day + timedelta(days=1)):  # a flight just after midnight began the day before
            ago = (today.date() - passes_on).days
            if ago < 1:
                continue
            legs += segment_readsb_trace(
                _archive_file(known, "UAL1175", f"a0000{ago}", first=first - 86400.0 * ago, day_start=start, speed_kts=250.0),
                utc_date=day.isoformat(),
            )
        store.write_day_partition(day.isoformat(), legs, reference_utc=today)

    query = _archive_query(way, home, callsign="UAL1175", first=first, now=overhead - 240.0, speed_kts=250.0, radius_km=5.0)
    decision = RouteOracleEngine(store).evaluate_route(query)
    assert decision.action not in {"SUPPRESS_TURN_EXPECTED", "HOLD_UNTIL_LAST_TURN"}, (
        f"no earlier flight turned away, yet the alert is held back: {decision.explanation}"
    )


def test_prediction_12_one_old_flight_is_not_enough_to_withhold_an_alert(tmp_path):
    """Amsterdam 27, home under the final. The only archived flight of this number went to another runway two weeks ago."""
    threshold, final = _runway("EHAM", "27")
    home = project_point(*threshold, 12.0, final + 180.0)
    start = project_point(*home, 70.0, final + 180.0)
    comes = _fly(start, [(final, 700.0)], speed_kts=220.0, altitude=lambda t: 3300.0 - 4.0 * t)
    leaves = _fly(start, [(final, 460.0), (final + 70.0, 240.0)], speed_kts=220.0, altitude=lambda t: 3300.0 - 4.0 * t)
    assert _pass(leaves, home)[0] > 5.0, "set-up: the old flight stayed outside the radius"
    today = datetime(2026, 12, 24, tzinfo=timezone.utc)
    now = today.timestamp() + 43200.0
    first = now - 400.0
    query = _archive_query(comes, home, callsign="KLM123", first=first, now=now, speed_kts=220.0, radius_km=5.0)

    def decide(flights: int):
        store = RouteIndexStore(tmp_path / f"{flights} flights", max_bytes=200 * 1024 * 1024, rolling_days=30)
        for ago in range(14, 14 + flights):
            day = today - timedelta(days=ago)
            old = _archive_file(leaves, "KLM123", f"a000{ago}", first=first - 86400.0 * ago, day_start=day.timestamp(), speed_kts=220.0)
            store.write_day_partition(day.date().isoformat(), segment_readsb_trace(old, utc_date=day.date().isoformat()), reference_utc=today)
        return RouteOracleEngine(store).evaluate_route(query)

    assert decide(6).action == "SUPPRESS_TURN_EXPECTED", "set-up: six flights that all turned away are a good reason"
    single = decide(1)
    assert single.action not in {"SUPPRESS_TURN_EXPECTED", "HOLD_UNTIL_LAST_TURN"}, (
        f"one flight decides, although a period needs three to count as sufficient: {single.explanation}"
    )


def test_prediction_8_archive_covers_every_users_region(tmp_path, monkeypatch):
    """One user in Istanbul and one in Los Angeles; the archive day is downloaded once for both."""
    speed, today = 250.0, datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday = today.replace(hour=0) - timedelta(days=1)
    flights = {}
    for ident, end, callsign, icao in (("LTFM", "35L", "THY6AB", "4ba001"), ("KLAX", "24R", "UAL1175", "a00001")):
        threshold, final = _runway(ident, end)
        home = project_point(*threshold, 15.0, final + 180.0)
        way = _fly(project_point(*home, 60.0, final + 180.0), [(final, 560.0)], speed_kts=speed, altitude=lambda _t: 1500.0)
        first = today.timestamp() - 300.0
        flights[callsign] = (
            _archive_query(way, home, callsign=callsign, first=first, now=today.timestamp(), speed_kts=speed, radius_km=5.0),
            _archive_file(way, callsign, icao, first=first - 86400.0, day_start=yesterday.timestamp(), speed_kts=speed),
        )
    monkeypatch.setattr(ingestor, "stream_release_traces", lambda *_a, **_k: iter([(c, f[1]) for c, f in flights.items()]))
    archive = LocalRegionalRouteFallback(root_dir=tmp_path / "archive", max_mb=64, max_days=30, auto_start_ingestor=False)
    for query, _ in flights.values():  # each user has an aircraft on its way
        archive.evaluate_route(query)
    day = yesterday.date().isoformat()
    archive._ingestor.ingest_release(DiscoveredRelease(day, "adsblol/globe_history", day, "prod-0", "", 1, ()))

    known = {callsign: archive.evaluate_route(query).matched_leg_count for callsign, (query, _) in flights.items()}
    assert known == {"THY6AB": 1, "UAL1175": 1}, "only the region of the user who was looked up last is kept"


async def test_prediction_9_return_of_the_archive_server_does_not_freeze_everything(tmp_path, monkeypatch):
    """While the archive server is away a local download runs. When the server answers again, that download is stopped."""

    class _GitHub:
        """Takes a moment to answer."""

        active_repo = ""

        def discover_repositories(self):
            time.sleep(1.5)
            return {}

        def resolve_release_for_date(self, _day):
            return None

    class _Server:
        online = False

        async def post(self, url, **_k):
            if not self.online:
                raise httpx.ConnectError("no route to host")
            return httpx.Response(200, json={"action": "FALLBACK_LIVE_ETA"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(route_oracle_fallback_v68, "AdsbLolArchiveDiscovery", _GitHub)
    archive, server = LocalRegionalRouteFallback(root_dir=tmp_path / "archive", max_mb=64, max_days=30), _Server()
    client = RouteOracleClient(base_url="https://archive.example", fallback=archive, http_client=server)
    home, final = _runway("EHAM", "27")
    way = _fly(project_point(*home, 40.0, final + 180.0), [(final, 300.0)], speed_kts=250.0, altitude=lambda _t: 1500.0)
    now = time.time()

    async def ask(user_id: int) -> None:
        query = _archive_query(way, home, callsign="KLM123", first=now - 60.0, now=now, speed_kts=250.0, radius_km=5.0)
        query.icao24 = f"a0fff{user_id}"  # answers are shared per aircraft
        await client.poll_or_start_evaluation(user_id=user_id, query=query, inline_wait_s=5.0)

    for user_id in range(3):  # three failures in a row: the server counts as away
        await ask(user_id)
    assert client.circuit_state == "OPEN" and archive.status()["ingestor"]["running"], "set-up: the local download runs"
    client._breakers["/v1/evaluate-route"].open_until = 0.0  # two minutes later
    server.online = True
    longest, last = 0.0, time.monotonic()

    async def _heartbeat():
        nonlocal longest, last
        while True:
            await asyncio.sleep(0.01)
            longest, last = max(longest, time.monotonic() - last), time.monotonic()

    beat = asyncio.create_task(_heartbeat())
    try:
        await asyncio.sleep(0.05)
        await ask(9)
        await asyncio.sleep(0.05)
    finally:
        beat.cancel()
        archive._ingestor._stop_event.set()
    assert client.circuit_state == "CLOSED", "set-up: the server is back"
    assert longest < 0.5, f"alerts, website and bot stood still for {longest:.1f} s"


# ── terrain ──────────────────────────────────────────────────────────────────


async def test_prediction_13_failed_terrain_download_is_not_repeated_at_every_poll(recorded, monkeypatch):
    """The alert loop asks for the terrain around a new user's place at every poll, and the tile service is down."""
    from app.aircraft import providers
    from app.intelligence import terrain_horizon_v61 as horizon

    asked = []

    def _down(request):
        asked.append(request.url)
        return httpx.Response(503)

    monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(_down)))
    for memory in ("_mem_cache", "_failed"):
        monkeypatch.setattr(horizon, memory, {})
    home, _ = _runway("LTFM", "35L")
    for _ in range(12):  # one minute of polls
        horizon.schedule_horizon_mask_warmup(*home)
        running = asyncio.all_tasks() - {asyncio.current_task()}
        if running:
            await asyncio.wait(running, timeout=2.0)
    assert asked, "set-up: the terrain is wanted"
    assert len(asked) <= 18, f"{len(asked)} requests in a minute for one user, with no pause after a failure"


# ── Sun and Moon ─────────────────────────────────────────────────────────────


async def test_prediction_10_moon_crossing_is_seen_from_the_users_height(monkeypatch):
    """Mexico City: an aircraft flies exactly through the Moon as seen from 2,230 m."""
    ground, home = _field_height_m("MMMX"), _runway("MMMX", "05R")[0]
    path = []
    for i in range(-20, 21):
        lat, lon = project_point(*project_point(*home, 6.0, 120.0), 0.3 * i, 30.0)
        km = haversine_km(lat, lon, *home)
        path.append(ProjectedPoint(60.0 + 3.0 * i, lat, lon, km, km, ground + 1500.0, 30.0))
    middle = path[20]
    azimuth = bearing_deg(*home, middle.latitude, middle.longitude)
    elevation = math.degrees(math.atan2(1500.0, middle.horizontal_km * 1000.0))
    monkeypatch.setattr(monitor, "enrichment", SimpleNamespace(get=lambda *_a, **_k: None))
    monkeypatch.setattr(monitor, "celestial_positions", lambda *_a, **_k: {
        "sun_azimuth_deg": None, "sun_elevation_deg": None, "moon_azimuth_deg": azimuth, "moon_elevation_deg": elevation,
    })
    user = _user(home, 15.0, height_m=ground)
    aircraft = SimpleNamespace(latitude=path[0].latitude, longitude=path[0].longitude, altitude=ground + 1500.0, aircraft_type="B738")
    pred = SimpleNamespace(path=path, current_distance_km=path[0].horizontal_km, time_to_cpa_s=60.0, projected_closest_km=6.0)
    env = await monitor._environment(user, aircraft, pred, monitor._spotting_settings({}))
    assert env["moon_crossing"].candidate, f"missed by {env['moon_crossing'].min_separation_deg} degrees"


def test_prediction_11_moon_crossing_between_two_path_points_is_found():
    """A low, near aircraft moves several degrees between two points of the path, which are 3 s apart."""
    home, _ = _runway("EHAM", "27")
    path = []
    for i in range(20):
        lat, lon = project_point(*project_point(*home, 3.0, 90.0), 0.36 * (i - 9.5), 0.0)  # 233 kt, northbound
        km = haversine_km(lat, lon, *home)
        path.append(ProjectedPoint(3.0 * i, lat, lon, km, math.hypot(km, 1.0), 1000.0, 0.0))
    # It crosses due east of the user, half way between points 9 and 10.
    elevation = math.degrees(math.atan2(1000.0, 3000.0))
    found = detect_crossing(path, *home, 90.0, elevation, threshold_deg=1.0)
    assert found.candidate, f"it flies through the middle of the Moon, but the nearest point is {found.min_separation_deg} degrees off"


# ── limits set by the user ───────────────────────────────────────────────────


async def test_prediction_5_lowest_angle_counts_from_the_users_ground(matcher):
    """Mexico City 05R: the user lives at 2,230 m, so an approach 8 km away is barely above the roofs."""
    threshold, final = _runway("MMMX", "05R")
    ground = _field_height_m("MMMX")
    assert ground > 2200.0
    abeam = project_point(*threshold, 14.0, final + 180.0)
    home = project_point(*abeam, 8.0, final + 90.0)
    start = project_point(*abeam, 14.0, final + 180.0)
    way = _fly(start, [(final, 240.0)], speed_kts=180.0, altitude=lambda _t: ground + 770.0)
    closest, when = _pass(way, home)
    best_angle = math.degrees(math.atan2(770.0, closest * 1000.0))
    assert 5.0 < best_angle < 6.0

    now = time.time()
    live = _seen(way, first=now + 40.0 - when, now=now, speed_kts=180.0)  # 40 s before the closest point
    for sample in live:
        monitor._history.add("4ca8e1", sample)
    await monitor._match_user_aircraft(_user(home, 15.0, height_m=ground, min_elevation_deg=15.0), [_plane(live[-1])], {})
    assert matcher.predictions == [] or matcher.predictions[-1].projected_closest_km > 7.5
    assert not matcher.alerts, f"alerted for an aircraft that never gets above {best_angle:.1f} degrees; the limit is 15"


async def test_prediction_6_lowest_angle_does_not_hold_back_a_pass_overhead(matcher):
    """Frankfurt: a level overflight right above the user, who asked for at least 30 degrees."""
    (home, heading), speed = _runway("EDDF", "07C"), 300.0
    start = project_point(*home, 40.0, heading + 180.0)
    way = _fly(start, [(heading, 400.0)], speed_kts=speed, altitude=lambda _t: 3000.0)
    closest, overhead_after = _pass(way, home)
    assert closest < 0.5
    user = _user(home, 15.0, height_m=100.0, min_elevation_deg=30.0)
    now = time.time()
    first = now + 90.0 - overhead_after  # the pass is 90 s away: 14 km, already inside the radius
    live = _seen(way, first=first, now=now, speed_kts=speed)
    for sample in live:
        monitor._history.add("4ca8e1", sample)
    pred = predict_trajectory(live, *home, 15.0, now=now, user_altitude_m=100.0)
    assert pred.enters_alert_radius and pred.projected_closest_km < 0.5 and pred.current_distance_km < 15.0

    await monitor._match_user_aircraft(user, [_plane(live[-1])], {})
    assert matcher.alerts, "it will pass at about 85 degrees, but nothing is sent until it is nearly there"


# ── living next to an airport ────────────────────────────────────────────────


async def _roll(monkeypatch, runway, home, speeds, *, reported, elevation_m, airborne_from=None):
    """An aircraft moving along a runway, five seconds between two reports. In the air it climbs with 10 m/s."""
    threshold, course = runway
    began, gone_km, height = time.time() - 100.0, 0.0, elevation_m
    for i, speed in enumerate(speeds):
        at = began + 5.0 * i
        monkeypatch.setattr(time, "time", lambda at=at: at)
        flying = airborne_from is not None and i >= airborne_from
        height += 50.0 if flying else 0.0
        on_ground = False if flying else reported
        sample = HistorySample(
            at, *project_point(*threshold, gone_km, course), altitude_m=None if on_ground else height, speed_kts=float(speed),
            heading_deg=course, vertical_rate_mps=10.0 if flying else 0.0, on_ground=on_ground,
        )
        plane = _plane(sample)
        plane.on_ground, plane.timestamp = on_ground, at
        monitor._history.add(plane.icao24, sample)
        await monitor._match_user_aircraft(_user(home, 8.0, height_m=elevation_m), [plane], {})
        gone_km += speed * 0.000514444 * 5.0


def airport_height(ident: str) -> float:
    with sqlite3.connect(f"file:{AIRPORTS}?mode=ro&immutable=1", uri=True) as conn:
        return float(conn.execute("SELECT elevation_m FROM airports WHERE ident = ?", (ident,)).fetchone()[0] or 0.0)


_NEXT_TO_THE_RUNWAY = [("EHAM", "27"), ("KDEN", "16R"), ("LEMD", "32L"), ("RJTT", "34L")]


@pytest.mark.parametrize("airport,runway", _NEXT_TO_THE_RUNWAY)
@pytest.mark.parametrize("reported", [True, None])
@pytest.mark.parametrize("home_km", [1.0, 4.0])
@pytest.mark.parametrize("speeds", [[0] * 8, [12] * 10, [25] * 12, [40] * 10, [30, 30]])
async def test_parked_and_taxiing_aircraft_are_not_announced(matcher, monkeypatch, airport, runway, reported, home_km, speeds):
    where = _runway(airport, runway)
    home = project_point(*where[0], home_km, where[1])
    await _roll(monkeypatch, where, home, speeds, reported=reported, elevation_m=airport_height(airport))
    assert not matcher.alerts


@pytest.mark.parametrize("airport,runway", _NEXT_TO_THE_RUNWAY)
async def test_rolling_on_the_runway_is_not_announced_but_the_flight_after_it_is(matcher, monkeypatch, airport, runway):
    where, height = _runway(airport, runway), airport_height(airport)
    home = project_point(*where[0], 6.5, where[1])
    await _roll(monkeypatch, where, home, [135, 125, 105, 80, 60, 45, 30, 20], reported=True, elevation_m=height)
    assert not matcher.alerts, "landing roll"
    monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore(max_age_s=120, max_samples=64))
    take_off = [20, 50, 85, 115, 145]
    await _roll(monkeypatch, where, home, take_off, reported=True, elevation_m=height)
    assert not matcher.alerts, "take-off roll"
    monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore(max_age_s=120, max_samples=64))
    await _roll(monkeypatch, where, home, [*take_off, 155, 165, 170], reported=True, elevation_m=height, airborne_from=5)
    assert matcher.alerts, "it is in the air and comes over"


async def test_a_wrong_ground_report_does_not_hide_an_aircraft_in_flight(matcher, monkeypatch):
    where = _runway("EHAM", "27")
    home = project_point(*where[0], 7.0, where[1])
    await _roll(monkeypatch, where, home, [260] * 5, reported=True, elevation_m=0.0)
    assert matcher.alerts


def _landing(airport: str, runway: str) -> tuple:
    """A final of 21 km at 140 kt, the landing roll, the way to the gate and five minutes there."""
    threshold, course = _runway(airport, runway)
    ground, step_km = airport_height(airport), 140 * 0.000514444 * 5.0
    rows = [
        (*project_point(*threshold, 21.0 - i * step_km, course + 180.0), ground + (21.0 - i * step_km) * 52.4, 140.0, course, -3.7, False)
        for i in range(int(21.0 / step_km))
    ]
    rolled = 0.0
    for speed in [130, 110, 90, 65, 45, 30, 20, 18, 18, 15, 15, 15, 10, 5, *[0] * 60]:
        rows.append((*project_point(*threshold, rolled, course), None, float(speed), (course if speed > 20 else course + 90.0) % 360.0, 0.0, True))
        rolled += speed * 0.000514444 * 5.0
    return threshold, course, ground, rows


@pytest.mark.parametrize("airport,runway", _NEXT_TO_THE_RUNWAY)
@pytest.mark.parametrize("along,aside,radius,ending", [
    (-6.0, 0.0, 8.0, "passed"), (0.0, 0.0, 8.0, "passed"), (1.5, 0.8, 8.0, "passed"), (1.5, 4.0, 8.0, "passed"),
    (5.0, 0.0, 8.0, "passed"),  # it lands before it is there, but it was near enough to be seen
    (7.5, 0.0, 3.0, "cancelled"),  # it lands before it comes near
])
async def test_the_alert_of_an_aircraft_that_lands_ends_once_and_for_all(matcher, monkeypatch, airport, runway, along, aside, radius, ending):
    threshold, course, ground, rows = _landing(airport, runway)
    home = project_point(*project_point(*threshold, along, course), aside, course + 90.0)
    began, told, down = time.time() - 1000.0, [], None
    for i, (lat, lon, height, speed, heading, climb, on_ground) in enumerate(rows):
        at = began + 5.0 * i
        monkeypatch.setattr(time, "time", lambda at=at: at)
        sample = HistorySample(at, lat, lon, height, speed, heading, climb, on_ground=on_ground)
        plane = _plane(sample)
        plane.on_ground, plane.timestamp = on_ground, at
        monitor._history.add(plane.icao24, sample)
        before = len(matcher.alerts)
        await monitor._match_user_aircraft(_user(home, radius, height_m=ground), [plane], {})
        told += [(at, stage) for stage, _ in matcher.alerts[before:]]
        down = at if on_ground and down is None else down
    assert told, "set-up: it was announced on its way in"
    assert told[-1][1] == ending and [stage for _, stage in told].count(ending) == 1
    assert told[-1][0] <= down + 10.0


@pytest.mark.parametrize("gap_s", [5.0, 25.0, 30.0, 35.0])
async def test_a_plane_that_is_only_heard_now_and_then_is_announced(matcher, monkeypatch, gap_s):
    """With many places to look at, one place gets a report every half minute. That made every flight there silent."""
    home, began = (52.3, 4.8), time.time() - 1000.0
    start = project_point(*project_point(*home, 3.0, 90.0), 80.0, 180.0)
    first, passes_at = None, 80.0 / (350.0 * 0.000514444)
    at = 0.0
    while at < passes_at:
        now = began + at
        monkeypatch.setattr(time, "time", lambda now=now: now)
        sample = HistorySample(now, *project_point(*start, 350.0 * 0.000514444 * at, 0.0), 2000.0, 350.0, 0.0, 0.0, on_ground=False)
        plane = _plane(sample)
        plane.timestamp = now
        monitor._history.add(plane.icao24, sample)
        await monitor._match_user_aircraft(_user(home, 8.0, height_m=0.0), [plane], {})
        if matcher.alerts and first is None:
            first = at
        at += gap_s
    assert first is not None and passes_at - first >= 120.0


def test_reports_far_apart_only_belong_together_on_a_straight_way():
    from app.intelligence.trajectory import _contiguous_recent

    def two(gap_s: float, turned: float = 0.0, aside_km: float = 0.0) -> int:
        there = project_point(*project_point(52.0, 5.0, 350.0 * 0.000514444 * gap_s, 0.0), aside_km, 90.0)
        return len(_contiguous_recent([
            HistorySample(1000.0, 52.0, 5.0, 2000.0, 350.0, 0.0, 0.0),
            HistorySample(1000.0 + gap_s, *there, 2000.0, 350.0, turned, 0.0),
        ]))

    assert two(20.0, turned=40.0) == 2, "close together it always counts"
    assert two(40.0) == 2
    assert two(40.0, turned=20.0) == two(40.0, aside_km=2.0) == two(50.0) == 1
