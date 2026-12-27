"""The alert round and the flight data behind it: more proofs that go with the fixes of 8.8.0."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import random
import time
from types import SimpleNamespace

import httpx
import pytest

from app.aircraft import api_keys, providers
from app.aircraft.filtering import compile_filter
from app.aircraft.providers import parse_adsb_response
from app.config import settings
from app.intelligence.lifecycle import resolve_initial_alert_confirmation
from app.intelligence.trajectory import HistorySample, TrajectoryHistoryStore
from app.worker import lookout as lookout_module
from app.worker import monitor
from app.worker.areas import WATCH_KM, AreaMap, place_of
from app.worker.geo import haversine
from app.worker.lookout import Lookout, Wanted, flights_wanted
from app.worker.sky import Sky, carried, closest_seen_km
from tests.virtual_time import run_virtually


def _looks(interval_s: float, *, etas=None, cpas=None, looks: int = 6) -> int | None:
    """Look at one approaching flight every ``interval_s``. Returns the number of the look that confirms it."""
    count, cpa, eta, since, last = 0, None, None, 0.0, None
    for n in range(looks):
        now = 1000.0 + n * interval_s
        prediction = SimpleNamespace(
            projected_closest_km=(cpas or [4.0] * looks)[n],
            time_to_cpa_s=(etas or [320.0 - i * interval_s for i in range(looks)])[n],
            current_distance_km=60.0, stale=False,
        )
        ready, count, cpa, eta = resolve_initial_alert_confirmation(
            count, cpa, eta, qualifies=True, fresh_observation=True, prediction=prediction, alert_radius_km=10.0,
            observation_gap_s=None if last is None else now - last, evidence_span_s=now - since,
        )
        if count <= 1:
            since = now
        last = now
        if ready:
            return n + 1
    return None


@pytest.mark.parametrize(("interval_s", "look"), [(1.0, 10), (5.0, 3), (4.9, 3), (10.0, 3), (20.0, 2), (40.0, 2), (60.0, 2)])
def test_confirmation_needs_the_same_evidence_at_every_pace(interval_s, look):
    """Fresh reports every second, as today every five, or every minute on a crowded server."""
    assert _looks(interval_s, looks=12) == look


def test_confirmation_never_joins_reports_that_do_not_fit():
    turning = [4.0, 18.0, 33.0, 21.0, 9.0, 27.0]
    assert _looks(40.0, cpas=turning) is None
    assert _looks(5.0, cpas=turning) is None
    circling = [200.0] * 6  # the pass stays as far away as it was
    assert _looks(60.0, etas=circling) is None
    assert _looks(90.0) is None, "reports minutes apart prove nothing about the way between"


def test_a_pass_between_two_reports_counts_as_seen():
    """At 250 m/s an aircraft crosses a 5 km circle within one 40 s picture interval."""
    track = [HistorySample(t, 41.0 + d / 111.2, 29.0) for t, d in ((100.0, 7.0), (140.0, -3.0), (180.0, -13.0))]
    assert closest_seen_km(track, 41.0, 29.0, since=100.0, default=99.0) < 0.1
    assert closest_seen_km(track, 41.0, 29.0, since=140.0, default=99.0) == pytest.approx(3.0, abs=0.05)
    assert closest_seen_km(track, 41.0, 29.0, since=180.0, default=99.0) == 99.0
    assert closest_seen_km(track, 41.0, 29.0, since=0.0, default=13.0) == 13.0, "what flew by before the user was watching is not theirs"


def test_a_rule_by_age_knows_how_old_the_aircraft_is():
    """The profile assistant offers rules like "no 737 older than twenty years", but nothing ever filled in the age."""
    rows = [{"hex": f"4b180{i}", "lat": 41.0, "lon": 29.0, "seen_pos": 1.0, "t": "B738", "year": year} for i, year in enumerate(("1998", "2024", None))]
    old, young, unknown = parse_adsb_response({"now": time.time(), "ac": rows}, source="adsb.fi")
    rule = {"action": "exclude", "aircraft_types": ["B738"], "min_age_years": 20}
    compiled = compile_filter({"aircraft_filter": {"mode": "all"}, "filter_rules": {"custom_predicates": [rule]}})
    assert [compiled.evaluate(ac, 15.0).matched for ac in (old, young, unknown)] == [False, True, True]


# ── areas ────────────────────────────────────────────────────────────────────


def _person(uid: int, latitude: float, longitude: float, radius_km: float = 15.0, **preferences) -> dict:
    return {"user_id": uid, "location": {"latitude": latitude, "longitude": longitude, "radius_km": radius_km}, "preferences": preferences}


EUROPE = [
    (51.5, -0.1), (48.9, 2.4), (52.4, 4.9), (50.1, 8.7), (52.5, 13.4), (48.1, 11.6), (41.9, 12.5), (40.4, -3.7), (41.0, 29.0), (59.3, 18.1), (55.7, 12.6),
    (53.3, -6.3), (45.5, 9.2), (47.4, 8.5), (50.1, 14.4), (48.2, 16.4), (52.2, 21.0), (47.5, 19.0), (41.4, 2.2), (38.7, -9.1), (38.0, 23.7), (60.2, 24.9),
]


def _covered(areas) -> None:
    for area in areas:
        assert area.radius_nm <= 250
        for user in area.users:
            place = place_of(user)
            apart = haversine(area.latitude, area.longitude, place.latitude, place.longitude)
            assert apart + place.reach_km <= area.radius_nm * 1.852 + 1.0, f"{area.key} does not reach far enough around user {user['user_id']}"


def test_areas_cover_everybody_with_few_questions():
    rng = random.Random(5)
    users = [_person(i + 1, EUROPE[i % 22][0] + rng.uniform(-0.3, 0.3), EUROPE[i % 22][1] + rng.uniform(-0.4, 0.4)) for i in range(220)]
    areas = AreaMap().update(users)
    _covered(areas)
    assert sorted(user["user_id"] for area in areas for user in area.users) == list(range(1, 221))
    assert len(areas) <= 12, "22 cities that lie close together need about half as many questions"


@pytest.mark.parametrize("places", [
    [(-17.0, -179.9), (-16.5, 179.9)],  # both sides of the date line
    [(89.0, 10.0), (88.7, -170.0)],  # around the pole
    [(-54.8, -68.3), (-51.6, -69.2)],  # the far south
])
def test_areas_work_where_longitudes_jump(places):
    (area,) = AreaMap().update([_person(i + 1, *place) for i, place in enumerate(places)])
    _covered([area])
    assert -180.0 <= area.longitude <= 180.0


def test_area_keeps_its_key_while_people_come_go_and_move():
    areas, rng = AreaMap(), random.Random(3)
    users = {1: _person(1, 41.0, 29.0)}
    (key,) = [area.key for area in areas.update(list(users.values()))]
    for uid in range(2, 60):
        users[uid] = _person(uid, 41.0 + rng.uniform(-1.0, 1.0), 29.0 + rng.uniform(-1.0, 1.0))
        if uid % 3 == 0:
            users.pop(rng.choice(sorted(users)))
        for user in users.values():
            user["location"]["latitude"] += rng.uniform(-0.01, 0.01)
        now = areas.update([dict(user, location=dict(user["location"])) for user in users.values()])
        assert [area.key for area in now] == [key]
        _covered(now)


def test_areas_become_one_when_one_circle_covers_both():
    areas = AreaMap()
    paris, prague, between = _person(1, 48.9, 2.4), _person(2, 50.1, 14.4), _person(3, 50.1, 8.7)
    assert len(areas.update([paris, prague])) == 2
    assert len(areas.update([paris, prague, between])) == 2, "somebody in Frankfurt joins one of the two"
    _covered(areas.update([paris, prague, between]))
    paris["location"] = {"latitude": 50.0, "longitude": 8.5, "radius_km": 15.0}
    assert len(areas.update([paris, prague, between])) == 1


def test_a_source_is_never_told_where_somebody_lives():
    homes = [(41.37, 28.61), (41.12, 29.33), (40.71, 28.94)]
    circles = [AreaMap().update([_person(1, *home)]) for home in homes]
    assert {(area.latitude, area.longitude, area.radius_nm) for (area,) in circles} == {(41.0, 29.0, 190)}, "the circle gives the home away"
    for circle in circles:
        _covered(circle)


def test_a_wider_radius_for_one_type_widens_the_area_and_the_search():
    user = _person(1, 41.0, 29.0, aircraft_filter={"mode": "all"}, filter_rules={"aircraft": {"C17": {"radius_km": 150.0}}})
    assert place_of(user).reach_km == 150.0 + WATCH_KM


# ── who gets the next question ───────────────────────────────────────────────


class _Sources:
    """adsb.fi as it is: at most one request a second, for areas or for flight numbers. Everything else refuses."""

    def __init__(self, monkeypatch, planes=()) -> None:
        self.planes = list(planes)
        self.down = False
        self.asked: list[tuple[float, str]] = []
        self.refused = 0
        self.others: list[str] = []
        self.knows_flights = True
        monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(self)))
        monkeypatch.setattr(monitor, "_provider_manager", providers.ProviderManager())
        monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore(max_aircraft=40_000))
        monkeypatch.setattr(lookout_module, "remember_passes", lambda *_a: asyncio.sleep(0))

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if "adsb.fi" not in request.url.host:
            self.others.append(request.url.host)
            return httpx.Response(403)
        now, path = time.monotonic(), request.url.path.split("/")
        self.asked.append((now, "flights" if "icao" in path else "area"))
        if self.down:
            raise httpx.ConnectError("network is unreachable", request=request)
        if len(self.asked) > 1 and now - self.asked[-2][0] < 1.0:
            self.refused += 1
            return httpx.Response(429)
        await asyncio.sleep(0.3)
        rows = [self._row(plane) for plane in self.planes]
        if "icao" in path:
            wanted = set(path[-1].split(",")) if self.knows_flights else set()
            rows = [row for row in rows if row["hex"] in wanted]
        else:
            latitude, longitude, radius = (float(path[path.index(name) + 1]) for name in ("lat", "lon", "dist"))
            rows = [row for row in rows if haversine(latitude, longitude, row["lat"], row["lon"]) <= radius * 1.852]
        return httpx.Response(200, json={"now": time.time(), "ac": rows})

    @staticmethod
    def _row(plane) -> dict:
        icao24, latitude, longitude, track, speed_kts = plane
        km = speed_kts * 1.852 / 3600.0 * (time.monotonic() - 1000.0)
        latitude, longitude = carried(latitude, longitude, track, km)
        return {"hex": icao24, "flight": f"THY{int(icao24, 16) % 9000}", "lat": latitude, "lon": longitude, "track": track, "gs": speed_kts,
                "alt_baro": 30000, "seen_pos": 0.0, "t": "A321"}


def _spread_out(count: int) -> list[dict]:
    """People so far apart that everybody needs a question of their own."""
    return [_person(i + 1, -50.0 + 25.0 * (i % 5), -175.0 + 17.0 * (i // 5)) for i in range(count)]


async def _watching(users) -> Lookout:
    lookout = Lookout(Sky())
    lookout.watch(users)
    lookout.ensure_running()
    return lookout


def test_every_area_gets_its_share_however_many_there_are(monkeypatch):
    async def scenario():
        sources = _Sources(monkeypatch)
        lookout = await _watching(_spread_out(100))
        assert len(lookout.watched) == 100
        looks = {key: [] for key in lookout.watched}
        end = time.monotonic() + 900.0
        while time.monotonic() < end:
            for key in lookout.since_last_round()[0]:
                looks[key].append(time.monotonic())
            await asyncio.sleep(0.5)
        return sources, looks

    sources, looks = run_virtually(scenario())
    assert sources.refused == 0
    per_minute = len(sources.asked) / 15.0
    assert 48.0 <= per_minute <= 51.0, f"{per_minute:.0f} questions a minute of the 60 that are allowed"
    longest = max(b - a for times in looks.values() for a, b in zip(times, times[1:]))
    assert longest < 135.0, f"an area waited {longest:.0f} s for its next picture"
    assert max(times[0] for times in looks.values()) - 1000.0 < 125.0, "somebody waited too long for the very first picture"


def test_flights_in_many_areas_are_followed_with_one_question(monkeypatch):
    users = _spread_out(30)
    planes = [(f"4b{i:04x}", user["location"]["latitude"], user["location"]["longitude"], 90.0, 200.0) for i, user in enumerate(users)]

    async def scenario(knows_flights: bool):
        sources = _Sources(monkeypatch, planes)
        sources.knows_flights = knows_flights
        lookout = await _watching(users)
        await asyncio.sleep(60.0)
        oldest = 0.0
        for _ in range(24):  # two minutes of rounds in which every area has a flight that is being confirmed
            wanted = [
                (lookout.area_of(i + 1), Wanted(plane[0], f"THY{int(plane[0], 16) % 9000}", 5.0, 2.5)) for i, plane in enumerate(planes)
            ]
            lookout.set_wanted(flights_wanted(wanted))
            await asyncio.sleep(5.0)
            oldest = max(oldest, *(time.time() - known.reported_at for known in lookout.sky.known.values()))
        return oldest, [kind for at, kind in sources.asked if at > 1060.0]

    oldest, kinds = run_virtually(scenario(True))
    assert oldest <= 10.0, f"a flight that is being confirmed was not seen for {oldest:.0f} s"
    assert kinds.count("flights") <= 26 and kinds.count("area") >= 75, "the areas still get most of the questions"
    oldest, kinds = run_virtually(scenario(False))
    assert oldest <= 60.0, "a source that does not know the numbers must not leave the flights without reports"


def test_one_busy_area_is_looked_at_as_a_whole(monkeypatch):
    """With a single area nothing changes: its picture is renewed every five seconds while something is close."""

    async def scenario():
        sources = _Sources(monkeypatch, [("4b0001", 41.0, 29.0, 90.0, 200.0)])
        lookout = await _watching([_person(1, 41.0, 29.0)])
        await asyncio.sleep(2.0)
        lookout.set_wanted({next(iter(lookout.watched)): [Wanted("4b0001", "THY1", 5.0, 2.5)]})
        await asyncio.sleep(60.0)
        return [kind for _, kind in sources.asked]

    kinds = run_virtually(scenario())
    assert set(kinds) == {"area"} and 11 <= len(kinds) <= 14


def test_everything_down_then_back(monkeypatch):
    """No flood while the internet is gone, no empty sky, and the picture is back within two rounds."""

    async def scenario():
        users = _spread_out(30)
        planes = [(f"4b{i:04x}", user["location"]["latitude"], user["location"]["longitude"] - 1.0, 90.0, 200.0) for i, user in enumerate(users)]
        sources = _Sources(monkeypatch, planes)
        lookout = await _watching(users)
        await asyncio.sleep(60.0)
        assert len(lookout.sky.known) == 30
        sources.down, before = True, len(sources.asked)
        await asyncio.sleep(30.0)
        assert len(lookout.sky.known) == 30, "aircraft vanish although nobody said that they are gone"
        await asyncio.sleep(570.0)
        tries, others = len(sources.asked) - before, len(sources.others)
        assert not lookout.fresh_pictures(20.0)
        place = users[0]["location"]
        assert lookout.picture(place["latitude"], place["longitude"], 100) is None, "an old picture is passed on as if it were fresh"
        sources.down, back = False, time.monotonic()
        while len(lookout.fresh_pictures(15.0)) < 5:
            await asyncio.sleep(0.5)
        first = time.monotonic() - back
        while len(lookout.fresh_pictures(60.0)) < 30:
            await asyncio.sleep(0.5)
        return tries, others, first, time.monotonic() - back

    tries, others, first, everybody = run_virtually(scenario())
    assert tries <= 75, f"{tries} requests in ten minutes without a connection"
    assert others <= 25, f"{others} requests to the backups"
    assert first <= 15.0 and everybody <= 50.0, f"first areas back after {first:.0f} s, the last after {everybody:.0f} s"


async def test_requests_keep_their_distance_when_they_arrive_not_only_when_they_are_booked(monkeypatch):
    """Connecting took half a second for the first request, so the second one arrived right behind it and was refused."""
    arrived = []

    async def answer(reader, writer):
        while line := await reader.readline():
            if line.startswith(b"GET"):
                arrived.append(time.monotonic())
            elif line == b"\r\n":
                writer.write(b'HTTP/1.1 200 OK\r\ncontent-length: 9\r\n\r\n{"ac":[]}')
                await writer.drain()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    monkeypatch.setattr(settings, "adsb_fi_base_url", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/v2")
    monkeypatch.setattr(providers, "_http_client", None)
    get_client = providers.get_http_client

    async def slow_to_connect():
        if not arrived:
            await asyncio.sleep(0.5)
        return await get_client()

    monkeypatch.setattr(providers, "get_http_client", slow_to_connect)
    manager = providers.ProviderManager()
    await asyncio.gather(*(manager.query_providers(41.0, 29.0 + n, 100, ["adsb.fi"]) for n in range(2)))
    server.close()
    await providers.close_http_client()
    assert len(arrived) == 2 and arrived[1] - arrived[0] >= 1.05, f"the second request arrived {arrived[1] - arrived[0]:.2f} s after the first"


def test_the_allowance_of_the_backup_lasts_all_day(monkeypatch):
    async def scenario():
        source, taken = providers.ADSBLolProvider(), 0
        for _ in range(24 * 60 * 6):  # one try every ten seconds for a day
            taken += source.reserve(providers.ALERTS)
            await asyncio.sleep(10.0)
        return taken

    assert 480 <= run_virtually(scenario()) <= 515


def test_our_own_receiver_serves_all_areas_without_using_up_questions(monkeypatch):
    async def scenario():
        sources = _Sources(monkeypatch)
        monkeypatch.setattr(settings, "local_adsb_url", "http://receiver.local/aircraft.json")

        async def answer(request):
            if request.url.host != "receiver.local":
                return await sources(request)
            row = {"hex": "4b0001", "flight": "THY1", "lat": 41.2, "lon": 29.0, "seen_pos": 0.1, "gs": 200, "track": 90, "alt_baro": 9000, "t": "A321"}
            return httpx.Response(200, json={"now": time.time(), "aircraft": [row]})

        monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        lookout = await _watching([_person(1, 41.0, 29.0), _person(2, -33.9, 151.2)])
        await asyncio.sleep(8.0)
        ages = []
        for _ in range(10):
            await asyncio.sleep(5.0)
            ages.append(time.time() - lookout.sky.known["4b0001"].reported_at)
        return max(ages), lookout.sky.known["4b0001"].source

    age, source = run_virtually(scenario())
    assert age <= 6.0 and source == "local"


@pytest.mark.parametrize("account", [False, True])
def test_an_opensky_account_spares_calm_areas_when_turns_are_scarce(monkeypatch, account):
    """One worldwide look every 90 s. Without an account nothing is asked and nothing changes."""

    async def scenario():
        sources, worldwide = _Sources(monkeypatch), []

        async def answer(request):
            if "opensky" not in request.url.host:
                return await sources(request)
            worldwide.append(time.monotonic())
            state = ["4b0001", "THY1", "", int(time.time()), int(time.time()), -175.0, -50.2, 9000.0, False, 200.0, 0.0, 0.0, None, 9000.0, None, False, 0]
            return httpx.Response(200, json={"time": int(time.time()), "states": [state]})

        monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        keys = api_keys.OpenSkyKeyManager()
        if account:
            keys._keys = [api_keys.OpenSkyKey("id", "x", "slot", access_token="token", token_expires_at=time.monotonic() + 9000.0)]
            keys._keys[0].last_reset_day = datetime.now(timezone.utc).timetuple().tm_yday
        monkeypatch.setattr(providers, "opensky_key_manager", keys)
        lookout = await _watching(_spread_out(20))
        for key in list(lookout.watched) * 20:
            lookout.set_need(key, close=False, aircraft=0)
        await asyncio.sleep(1200.0)
        busy = lookout.area_of(1)
        return len(sources.asked) / 20.0, len(worldwide), keys._keys[0].requests_made if account else 0, [k for k, s in lookout.watched.items() if s.scouted], busy

    per_minute, worldwide, credits, awake, busy = run_virtually(scenario())
    if account:
        assert 12 <= worldwide <= 14 and credits == 4 * worldwide, "4,000 credits a day allow one worldwide look every 87 s"
        assert awake == [busy], "only the area with an aircraft nearby needs a close look"
        assert per_minute < 24.0, "twenty calm areas, each every sixty seconds, and one flight followed"
    else:
        assert worldwide == 0
        assert per_minute == pytest.approx(40.0, abs=2.5), "twenty quiet areas, each every thirty seconds"


async def test_a_round_that_fails_is_counted_as_failed(monkeypatch):
    """The health page said that every round had succeeded, whatever happened in it."""
    from app.worker import timing, v36

    async def broken():
        raise RuntimeError("no users")

    monkeypatch.setattr(monitor, "_get_active_users", broken)
    before = timing.snapshot()
    started = timing.start_cycle()
    await v36.run_monitor_cycle_v36()
    timing.finish_cycle(started)
    after = timing.snapshot()
    assert after["failed_cycles"] == before["failed_cycles"] + 1
    assert after["last_succeeded_at"] == before["last_succeeded_at"]


@pytest.mark.parametrize(("place", "track", "altitude_m", "speed", "expected"), [
    ((41.0, 28.4), 90.0, 10_000.0, 230.0, "HERE"),  # 50 km away, but the report is three minutes old
    ((41.0, 28.0), 90.0, 10_000.0, 230.0, "COMING"),
    ((41.0, 28.0), 180.0, 10_000.0, 230.0, "NOT_NOW"),  # high up and flying past
    ((41.0, 28.5), 180.0, 1_500.0, 110.0, "MAY_COME"),  # low, it may still turn towards a runway
    ((41.0, 28.0), 90.0, 1_500.0, 80.0, "NOT_NOW"),  # on its way, but too slow to arrive while an alert could go out
    ((41.0, 27.0), 90.0, 10_000.0, 230.0, "NOT_NOW"),  # still too far
])
def test_only_aircraft_that_can_matter_by_now_are_worked_out(place, track, altitude_m, speed, expected):
    from app.worker import v36

    ac = SimpleNamespace(latitude=place[0], longitude=place[1], heading=track, altitude=altitude_m, velocity=speed, turn_rate=0.0)
    age_s = 180.0 if expected == "HERE" else 2.0
    assert v36.how_near(ac, age_s, 41.0, 29.0, 15.0)[0] == getattr(v36, expected)
