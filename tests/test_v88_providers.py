"""Failing proofs for the flight data / provider area. Each test asserts the correct behaviour."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time as real_time
from types import MethodType, SimpleNamespace

import httpx
import pytest

from app.aircraft import providers as P
from app.aircraft.api_keys import OpenSkyKey, OpenSkyKeyManager
from app.intelligence import next60_engine_v61 as next60
from app.intelligence import route_guard, route_history
from app.intelligence.flight_positions import FlightPositions
from app.intelligence.trajectory import TrajectoryHistoryStore
from app.worker import lookout as lookout_module
from app.worker import monitor
from app.worker.areas import AreaMap
from app.worker.geo import haversine
from app.worker.lookout import Lookout
from app.worker.scale_v53 import build_user_spatial_index
from app.worker.sky import Sky
from tests.virtual_time import run_virtually


class Clock:
    """Stands in for the time module inside the app modules; asyncio keeps the real one."""

    def __init__(self) -> None:
        self.t = 100_000.0

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return 1_800_000_000.0 + self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    for module in (P, route_guard):
        monkeypatch.setattr(module, "time", c)
    return c


class Feeds:
    """Mocked providers: every host answers what ``answers`` holds, and requests are written down."""

    def __init__(self, clock=real_time) -> None:
        self.clock = clock
        self.requests: list[tuple[str, float]] = []
        self.answers = {"adsb.fi": [], "adsb.lol": 429, "airplanes.live": 403, "adsb.one": 403}
        self.delay_s = 0.0

    def count(self, name: str) -> int:
        return sum(1 for n, _ in self.requests if n == name)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        name = next(n for n in self.answers if request.url.host.endswith(n))
        self.requests.append((name, self.clock.monotonic()))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        answer = self.answers[name]
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, json={"now": self.clock.time() * 1000.0, "ac": answer})


def _plane(icao: str, lat: float, lon: float) -> dict:
    return {"hex": icao, "flight": "THY1AB", "lat": lat, "lon": lon, "seen_pos": 0.5, "gs": 400, "track": 180, "alt_baro": 30000, "t": "A321"}


def _user(uid: int, lat: float, lon: float, radius: float = 30.0) -> dict:
    return {"user_id": uid, "location": {"latitude": lat, "longitude": lon, "radius_km": radius}, "preferences": {}}


def _install(monkeypatch, feeds) -> P.ProviderManager:
    monkeypatch.setattr(P, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(feeds)))
    monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore(max_age_s=120, max_samples=64))
    monkeypatch.setattr(lookout_module, "remember_passes", lambda *_a: asyncio.sleep(0))
    manager = P.ProviderManager()
    monkeypatch.setattr(monitor, "_provider_manager", manager)
    return manager


def _out_of_order(provider: P.AircraftDataProvider, seconds: float) -> None:
    provider.circuit_state, provider._cooldown_until_mono = "open", real_time.monotonic() + seconds


async def _watching(*users: dict) -> Lookout:
    """The background task that asks for flight data, as the alert round starts it."""
    lookout = Lookout(Sky())
    lookout.watch(list(users))
    lookout.ensure_running()
    return lookout


def test_providers_1_long_outage_of_one_source_does_not_break_polling(monkeypatch):
    """adsb.lol refusing for a day and a half must not take adsb.fi down with it."""

    async def scenario():
        feeds = Feeds()
        feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
        manager = _install(monkeypatch, feeds)
        lol = manager.adsb_lol
        lol.consecutive_failures = 1026  # reached after about 34 hours of refusals at 120 s each
        _out_of_order(lol, -1.0)
        _out_of_order(manager.adsb_fi, 20.0)  # so that adsb.lol is asked at all
        lookout = await _watching(_user(1, 41.0, 29.0))
        await asyncio.sleep(30.0)
        assert feeds.count("adsb.lol") > 0 and lol.consecutive_failures > 1026
        assert 0.0 < lol.cooldown_remaining_s <= lol.max_cooldown_s
        return set(lookout.sky.known)

    assert run_virtually(scenario()) == {"4bb001"}


async def test_providers_2_two_callers_do_not_ask_adsb_fi_at_the_same_moment(monkeypatch):
    feeds = Feeds()
    manager = _install(monkeypatch, feeds)
    await asyncio.gather(
        manager.query_providers(41.0, 29.0, 100, ["adsb.fi"]),
        manager.query_providers(51.0, 0.0, 100, ["adsb.fi"]),
    )
    asked = [t for name, t in feeds.requests if name == "adsb.fi"]
    assert all(b - a >= 1.0 for a, b in zip(asked, asked[1:])), f"adsb.fi was asked {len(asked)} times at once"


async def test_providers_3_flight_without_known_route_is_not_held_for_ever(monkeypatch, clock):
    """With 30 areas on one source at one request per two seconds, an area is looked at once a minute."""

    async def missing(_request):
        return httpx.Response(404)

    monkeypatch.setattr(P, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(missing)))
    monkeypatch.setattr(route_guard, "destination_resolver", route_guard.DestinationResolver())
    held = []
    for step in range(6):
        ac = SimpleNamespace(callsign="ABC123", icao24="4bb001", latitude=43.0 - step * 0.05, longitude=29.0, altitude=10000.0,
                             heading=180.0, velocity=220.0, ground_speed=430.0, vertical_rate_mps=0.0, on_ground=False)
        result = await route_guard.evaluate_destination_path(
            route_history.route_history_service, ac, SimpleNamespace(stale=True, current_distance_km=200.0, path=[]),
            user_lat=41.0, user_lon=29.0, alert_radius_km=30.0, current_samples=[],
        )
        held.append(result.suppress_alert)
        await asyncio.gather(*route_guard.destination_resolver._inflight.values())
        clock.t += 59.0
    assert not all(held[1:]), "the alert is held at every look, although the route is known to be missing"


async def test_providers_4_missing_route_is_not_asked_again_and_again(monkeypatch, clock):
    asked = []

    async def missing(request):
        asked.append(request.url.host)
        return httpx.Response(404)

    monkeypatch.setattr(P, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(missing)))
    resolver = route_guard.DestinationResolver()
    for step in range(120):  # ten minutes of five-second looks at one flight
        resolver.lookup(SimpleNamespace(callsign="ABC123", latitude=41.0 + step * 0.01, longitude=29.0))
        await asyncio.gather(*resolver._inflight.values())
        clock.t += 5.0
    assert asked.count("api.adsbdb.com") <= 4, f"{len(asked)} route requests in 10 minutes for one flight without a route"


async def test_providers_5_next60_does_not_keep_an_empty_sky_because_adsb_fi_was_busy(monkeypatch):
    feeds = Feeds()
    feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
    manager = _install(monkeypatch, feeds)
    monkeypatch.setattr(next60, "_adsb_cache", {})
    # The alert loop has just asked adsb.fi; it may be asked again in 0.1 s.
    manager.adsb_fi._last_request_mono = real_time.monotonic() - manager.adsb_fi._min_interval + 0.1
    await next60._regional_live_aircraft(41.0, 29.0, 30.0)
    await asyncio.sleep(0.2)
    aircraft = await next60._regional_live_aircraft(41.0, 29.0, 30.0)
    assert [ac.icao24 for ac in aircraft] == ["4bb001"], "the only working source was busy for 0.1 s, yet the empty answer is kept for 45 s"


def test_providers_6_area_nobody_was_asked_about_is_not_an_empty_sky(monkeypatch):
    async def scenario():
        feeds = Feeds()
        feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
        manager = _install(monkeypatch, feeds)
        for provider in manager._public_providers:
            _out_of_order(provider, 1000.0)
        _out_of_order(manager.adsb_fi, 3.0)
        lookout = await _watching(_user(1, 41.0, 29.0))
        await asyncio.sleep(2.0)
        assert not feeds.requests
        assert lookout.picture(41.0, 29.0, 100) is None, "nobody was asked, yet the sky is reported to be empty"
        await asyncio.sleep(3.0)  # adsb.fi may be asked again
        return [ac.icao24 for ac in lookout.picture(41.0, 29.0, 100) or []]

    assert run_virtually(scenario()) == ["4bb001"], "the area stays blind although adsb.fi answers again"


def test_providers_7_overlapping_areas_with_different_sources_both_see_the_aircraft(monkeypatch):
    """Two areas overlap and one is served by adsb.lol while the other one is served by adsb.fi."""

    async def scenario():
        _install(monkeypatch, Feeds())
        users = [_user(1, 48.9, 2.4), _user(2, 52.4, 4.9)]
        sky, index = Sky(), build_user_spatial_index(users)
        oldest, sources = 0.0, set()
        for step in range(120):  # ten minutes; every five seconds the picture of the other area arrives
            source = ("adsb.fi", "adsb.lol")[step % 2]
            row = _plane("4bb001", 51.0 + step * 0.002, 4.0)
            sky.take(P.parse_adsb_response({"now": real_time.time(), "ac": [row]}, source=source), real_time.time(), index)
            oldest = max(oldest, real_time.time() - sky.known["4bb001"].reported_at)
            sources.add(sky.known["4bb001"].source)
            await asyncio.sleep(5.0)
        return oldest, sources

    oldest, sources = run_virtually(scenario())
    assert oldest <= 11.0, "one of the areas loses the aircraft: every report from the other source starts the confirmation again"
    assert sources == {"adsb.fi"}, "the track hops between two sources"


def test_providers_8_new_neighbour_does_not_interrupt_an_area(monkeypatch):
    async def scenario():
        feeds = Feeds()
        feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
        _install(monkeypatch, feeds)
        first = _user(1, 41.0, 29.0)
        lookout = await _watching(first)
        await asyncio.sleep(3.0)
        before = {key: state.looked_at for key, state in lookout.watched.items()}
        assert len(before) == 1 and None not in before.values()
        joined, moved = [first, _user(2, 41.01, 29.01)], [_user(1, 41.02, 29.0), _user(2, 41.01, 29.01)]
        for users in (joined, moved, [first]):  # somebody joins, somebody moves a little, somebody leaves
            lookout.watch(users)
            assert {key: state.looked_at for key, state in lookout.watched.items()} == before, "the area starts again like a new one"
            assert lookout.picture(41.0, 29.0, 100), "user 1 lost the picture"

    run_virtually(scenario())


def test_providers_9_a_slow_answer_is_not_thrown_away(monkeypatch):
    """Waiting for a turn and a slow answer used to share one limit of 2.75 s, after which a good answer was dropped."""

    async def scenario():
        feeds = Feeds()
        feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
        feeds.delay_s = 5.0
        manager = _install(monkeypatch, feeds)
        manager.adsb_fi._last_request_mono = real_time.monotonic()
        lookout = await _watching(_user(1, 41.0, 29.0))
        await asyncio.sleep(6.5)
        assert feeds.count("adsb.fi") == 1
        return set(lookout.sky.known)

    assert run_virtually(scenario()) == {"4bb001"}, "adsb.fi was asked and its healthy answer thrown away"


def test_providers_10_busy_area_stays_on_the_fast_cadence_during_a_change_of_source(monkeypatch):
    async def scenario():
        feeds = Feeds()
        near = _plane("4bb001", 41.1, 29.0)
        feeds.answers["adsb.fi"] = [near]
        _install(monkeypatch, feeds)
        lookout = await _watching(_user(1, 41.0, 29.0))
        lookout.set_need(next(iter(lookout.watched)), close=True, aircraft=5)
        await asyncio.sleep(21.0)
        assert lookout.sky.known["4bb001"].source == "adsb.fi"
        feeds.answers.update({"adsb.fi": 429, "adsb.lol": [near]})
        last = lookout.sky.known["4bb001"].reported_at
        while lookout.sky.known["4bb001"].source == "adsb.fi" and real_time.time() - last < 100.0:
            assert lookout.picture(41.0, 29.0, 100), "the aircraft near the user is missing"
            await asyncio.sleep(0.5)
        return real_time.time() - last

    back_after = run_virtually(scenario())
    assert back_after <= 15.0, f"no new report of the aircraft near the user for {back_after:.0f} s"


async def test_providers_11_one_refusal_does_not_use_up_two_opensky_accounts(monkeypatch):
    """An area on the date line is asked for in two boxes with the same account."""
    keys = OpenSkyKeyManager()
    today = datetime.now(timezone.utc).timetuple().tm_yday
    keys._keys = [
        OpenSkyKey(f"id{i}", "x", f"slot{i}", access_token=f"token{i}", token_expires_at=real_time.monotonic() + 3000.0, last_reset_day=today)
        for i in range(2)
    ]
    monkeypatch.setattr(P, "opensky_key_manager", keys)
    used = []

    async def refuse(request):
        used.append(request.headers["Authorization"])
        await asyncio.sleep(0.01)
        return httpx.Response(429)

    monkeypatch.setattr(P, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    with pytest.raises(P.ProviderRateLimited):
        await P.OpenSkyProvider().get_aircraft_in_area(-17.0, 179.5, 100)
    await asyncio.sleep(0.05)
    assert set(used) == {"Bearer token0"}
    assert not keys._keys[1].is_exhausted, "the second account was never used but is out until midnight UTC"


def test_providers_12_shared_area_on_the_date_line_has_a_valid_longitude():
    users = [_user(1, -17.0, -179.9), _user(2, -16.5, 179.9)]
    (area,) = AreaMap().update(users)
    assert len(area.users) == 2
    assert -180.0 <= area.longitude <= 180.0, f"asked for longitude {area.longitude}"
    for user in users:
        place = user["location"]
        assert haversine(area.latitude, area.longitude, place["latitude"], place["longitude"]) + 150.0 < area.radius_nm * 1.852


async def test_providers_13_expected_time_does_not_slip_while_a_position_is_reused(monkeypatch):
    """A flight on its way must not be expected later only because its position is an old one."""
    from app.intelligence import flight_positions as fp

    clock = Clock()
    monkeypatch.setattr(fp, "time", clock)
    monkeypatch.setattr(fp, "_take_turn", lambda: asyncio.sleep(0, result=True))
    row = {**_plane("4bb001", 46.0, 29.0), "flight": "THY1AB", "seen_pos": 1.0}
    asked = []
    positions = FlightPositions(httpx.MockTransport(lambda r: asked.append(r) or httpx.Response(200, json={"ac": [row]})))

    async def expected_at() -> float:
        flight = (await positions.of(["THY1AB"]))["THY1AB"]
        km = haversine(flight.latitude, flight.longitude, 41.0, 29.0)
        return clock.time() + km / (flight.ground_speed * 1.852) * 3600.0

    first = await expected_at()
    clock.t += 80.0
    second = await expected_at()
    assert len(asked) == 1
    assert abs(second - first) < 5.0, f"expected {second - first:.0f} s later than before"


def test_providers_14_refusals_do_not_starve_the_same_areas(monkeypatch):
    """adsb.fi refuses one request in four. Every area must still get its share."""
    users = [_user(i + 1, 40.0, -150.0 + 30.0 * i) for i in range(10)]
    served = {i + 1: 0 for i in range(10)}

    async def scenario():
        feeds = Feeds()
        feeds.answers["adsb.fi"] = [_plane("4bb001", 0.0, 0.0)]

        async def handler(request: httpx.Request) -> httpx.Response:
            response = await feeds(request)
            if not request.url.host.endswith("adsb.fi"):
                return response
            if feeds.count("adsb.fi") % 4 == 0:
                return httpx.Response(429)
            longitude = float(str(request.url).split("/lon/")[1].split("/")[0])
            served[1 + round((longitude + 150.0) / 30.0)] += 1
            return response

        _install(monkeypatch, handler)
        await _watching(*users)
        await asyncio.sleep(1200.0)

    run_virtually(scenario())
    assert min(served.values()) > 0.8 * max(served.values()), f"good pictures per area in 20 minutes: {served}"


def test_providers_15_opensky_comes_back_on_the_next_day(monkeypatch):
    """Nothing in the running alert loop asks for the key status, which is the only other place that resets it."""
    keys = OpenSkyKeyManager()
    today = datetime.now(timezone.utc).timetuple().tm_yday
    keys._keys = [OpenSkyKey("id", "x", "slot", is_exhausted=True, last_reset_day=today - 1)]
    monkeypatch.setattr(P, "opensky_key_manager", keys)
    assert P.OpenSkyProvider().can_request_now(), "the account used up yesterday still blocks OpenSky today"
