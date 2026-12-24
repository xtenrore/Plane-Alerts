"""Failing proofs for the flight data / provider area. Each test asserts the correct behaviour."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time as real_time
from types import MethodType, SimpleNamespace

import httpx
import pytest

from app.aircraft import providers as P
from app.aircraft.api_keys import OpenSkyKey, OpenSkyKeyManager
from app.intelligence import next60_engine_v61 as next60
from app.intelligence import route_guard, route_history
from app.intelligence.flight_positions import FlightPositions
from app.worker import cadence_guard_v423, monitor, runtime_recovery_hotfix, v35, v36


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
    for module in (P, v35, route_guard):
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


def _install(monkeypatch, feeds: Feeds) -> P.ProviderManager:
    """A manager as it is at runtime: with the guard that holds a change of source."""
    monkeypatch.setattr(P, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(feeds)))
    manager = P.ProviderManager()
    merge = P.ProviderManager._merge_results
    if not getattr(P.ProviderManager, "_plane_source_guard_v589", False):
        manager._merge_results = MethodType(
            lambda self, rows: runtime_recovery_hotfix._guard_source_switches(self, merge(self, rows), now=P.time.time()), manager
        )
    monkeypatch.setattr(monitor, "_provider_manager", manager)
    return manager


async def test_providers_1_long_outage_of_one_source_does_not_break_polling(monkeypatch, clock):
    """adsb.lol refusing for a day and a half must not take adsb.fi down with it."""
    feeds = Feeds(clock)
    feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
    manager = _install(monkeypatch, feeds)
    lol = manager.adsb_lol
    lol.consecutive_failures = 1026  # reached after about 34 hours of refusals at 120 s each
    lol.circuit_state, lol._cooldown_until_mono = "open", clock.t - 1.0
    region = v35.build_shared_regions([_user(1, 41.0, 29.0)])[0]
    poller = v35.SharedRegionPoller()
    poller._provider_cursor[region.key] = v35.PUBLIC_PROVIDERS.index("adsb.lol")
    try:
        poll = await poller.poll(region, cycle_number=0, stagger_new_regions=False)
    except OverflowError as exc:
        pytest.fail(f"the poll of the area crashed: {exc}")
    assert [ac.icao24 for ac in poll.aircraft] == ["4bb001"]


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
    # The alert loop asked adsb.fi 1.9 s ago; it may be asked again in 0.1 s.
    manager.adsb_fi._last_request_mono = real_time.monotonic() - 1.9
    await next60._regional_live_aircraft(41.0, 29.0, 30.0)
    await asyncio.sleep(0.2)
    aircraft = await next60._regional_live_aircraft(41.0, 29.0, 30.0)
    assert [ac.icao24 for ac in aircraft] == ["4bb001"], "the only working source was busy for 0.1 s, yet the empty answer is kept for 45 s"


async def test_providers_6_area_nobody_was_asked_about_is_not_an_empty_sky(monkeypatch, clock):
    feeds = Feeds(clock)
    feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
    manager = _install(monkeypatch, feeds)
    for provider in manager._public_providers:
        provider.circuit_state, provider._cooldown_until_mono = "open", clock.t + 1000.0
    manager.adsb_fi._cooldown_until_mono = clock.t + 3.0
    region = v35.build_shared_regions([_user(1, 41.0, 29.0)])[0]
    poller = v35.SharedRegionPoller()
    await poller.poll(region, cycle_number=0, stagger_new_regions=False)
    assert not feeds.requests
    clock.t += 5.0  # adsb.fi may be asked again
    poll = await poller.poll(region, cycle_number=1, stagger_new_regions=False)
    assert [ac.icao24 for ac in poll.aircraft] == ["4bb001"], "the area stays blind for 15 s although nobody was asked"


async def test_providers_7_overlapping_areas_with_different_sources_both_see_the_aircraft(monkeypatch, clock):
    """Amsterdam is too far from Paris to share its area, but lies inside the circle asked for there."""
    feeds = Feeds(clock)
    feeds.answers["adsb.fi"] = feeds.answers["adsb.lol"] = [
        _plane("4bb001", 52.2, 4.5),  # 35 km from Amsterdam
        _plane("4bb002", 50.8, 4.3),  # next to Brussels, which keeps that area on the five-second cadence
    ]
    _install(monkeypatch, feeds)
    regions = v35.build_shared_regions([_user(1, 48.9, 2.4), _user(2, 50.9, 4.4), _user(3, 51.5, -0.1), _user(4, 52.4, 4.9)])
    assert [sorted(u["user_id"] for u in r.users) for r in regions] == [[1, 2, 3], [4]]
    paris, amsterdam = regions
    assert v35.haversine(paris.latitude, paris.longitude, 52.2, 4.5) < paris.radius_nm * 1.852
    poller = v35.SharedRegionPoller()
    poller._provider_cursor.update({paris.key: v35.PUBLIC_PROVIDERS.index("adsb.fi"), amsterdam.key: v35.PUBLIC_PROVIDERS.index("adsb.lol")})
    seen = 0
    for cycle in range(60):  # five minutes
        await poller.poll(paris, cycle_number=cycle, stagger_new_regions=False)
        poll = await poller.poll(amsterdam, cycle_number=cycle, stagger_new_regions=False)
        seen += "4bb001" in {ac.icao24 for ac in poll.aircraft}
        clock.t += 5.0
    assert feeds.count("adsb.lol") > 10
    assert seen > 0, "Amsterdam never gets the aircraft: every poll for Paris starts the confirmation again"


async def test_providers_8_new_neighbour_does_not_interrupt_an_area(monkeypatch, clock):
    feeds = Feeds(clock)
    feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
    _install(monkeypatch, feeds)
    before = v35.build_shared_regions([_user(1, 41.0, 29.0)])[0]
    after = v35.build_shared_regions([_user(1, 41.0, 29.0), _user(2, 41.01, 29.01)])[0]
    for cycle in range(3):
        poller = v35.SharedRegionPoller()
        first = await poller.poll(before, cycle_number=0, stagger_new_regions=False)
        assert first.aircraft
        clock.t += 5.0
        poller.prune({after.key})
        poll = await poller.poll(after, cycle_number=cycle, stagger_new_regions=True)
        assert poll.aircraft, f"user 1 lost the picture ({poll.provider_name}) because user 2 joined the area"
        clock.t += 5.0


async def test_providers_9_allowed_wait_and_answer_fit_into_the_poll_budget(monkeypatch):
    """The poll may wait up to 2.1 s for adsb.fi and the answer may take 1.7 s, but all is cut at 2.75 s."""
    feeds = Feeds()
    feeds.answers["adsb.fi"] = [_plane("4bb001", 41.1, 29.0)]
    feeds.delay_s = 1.0
    manager = _install(monkeypatch, feeds)
    for provider in manager._public_providers:
        if provider is not manager.adsb_fi:
            provider.circuit_state, provider._cooldown_until_mono = "open", real_time.monotonic() + 1000.0
    manager.adsb_fi._last_request_mono = real_time.monotonic()
    region = v35.build_shared_regions([_user(1, 41.0, 29.0)])[0]
    poll = await cadence_guard_v423._poll_bounded(v35.SharedRegionPoller(), region, cycle_number=0, stagger_new_regions=False)
    assert feeds.count("adsb.fi") == 1
    assert poll.aircraft, f"adsb.fi was asked and its healthy answer thrown away ({poll.provider_name})"


async def test_providers_10_busy_area_stays_on_the_fast_cadence_during_a_change_of_source(monkeypatch, clock):
    feeds = Feeds(clock)
    near, far = _plane("4bb001", 41.1, 29.0), _plane("4bb002", 42.2, 29.0)
    feeds.answers["adsb.fi"] = [near]
    _install(monkeypatch, feeds)
    region = v35.build_shared_regions([_user(1, 41.0, 29.0)])[0]
    poller = v35.SharedRegionPoller()
    poller._provider_cursor[region.key] = v35.PUBLIC_PROVIDERS.index("adsb.fi")
    assert (await poller.poll(region, cycle_number=0, stagger_new_regions=False)).aircraft
    feeds.answers.update({"adsb.fi": 429, "adsb.lol": [near, far]})
    back_after = None
    for step in range(1, 13):
        clock.t += 5.0
        poll = await poller.poll(region, cycle_number=step, stagger_new_regions=False)
        if poll.fresh and "4bb001" in {ac.icao24 for ac in poll.aircraft}:
            back_after = step * 5
            break
    # Three confirmations at the five-second cadence of an area with an aircraft near the user.
    assert back_after is not None and back_after <= 15, f"the aircraft near the user is missing until {back_after} s"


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
    region = v35.build_shared_regions([_user(1, -17.0, -179.9), _user(2, -16.5, 179.9)])[0]
    assert len(region.users) == 2
    assert -180.0 <= region.longitude <= 180.0, f"asked for longitude {region.longitude}"


async def test_providers_13_expected_time_does_not_slip_while_a_position_is_reused(monkeypatch):
    """A flight on its way must not be expected later only because its position is an old one."""
    from app.intelligence import flight_positions as fp

    clock = Clock()
    monkeypatch.setattr(fp, "time", clock)
    monkeypatch.setattr(fp, "_take_turn", lambda: asyncio.sleep(0, result=True))
    row = {**_plane("4bb001", 46.0, 29.0), "flight": "THY1AB", "seen_pos": 1.0}
    positions = FlightPositions(httpx.MockTransport(lambda _r: httpx.Response(200, json={"ac": [row]})))

    async def expected_at(now: datetime) -> datetime:
        far = await positions.of(["THY1AB"])
        at = now + timedelta(minutes=20)
        doc = {"callsign": "THY1AB", "predicted_closest_km": 5.0, "prediction_horizon_s": 1200.0,
               "predicted_cpa_at": at, "window_start": at, "window_end": at}
        out = next60.reconcile_schedule_with_live([doc], list(far.values()), observer_lat=41.0, observer_lon=29.0, turned_away=set())
        return out[0]["predicted_cpa_at"]

    now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    first = await expected_at(now)
    clock.t += 80.0
    second = await expected_at(now + timedelta(seconds=80))
    assert abs((second - first).total_seconds()) < 20.0, f"expected {(second - first).total_seconds():.0f} s later than before"


async def test_providers_14_refusals_do_not_starve_the_same_areas(monkeypatch, clock):
    """adsb.fi refuses one request in four. Every area must still get its share."""
    monkeypatch.setattr(v36, "time", clock)

    async def sleep(seconds: float) -> None:
        clock.t += seconds

    class Asyncio:
        def __getattr__(self, name):
            return sleep if name == "sleep" else getattr(asyncio, name)

    monkeypatch.setattr(v35, "asyncio", Asyncio())
    feeds = Feeds(clock)
    feeds.answers["adsb.fi"] = [_plane("4bb001", 0.0, 0.0)]

    async def handler(request: httpx.Request) -> httpx.Response:
        response = await feeds(request)
        clock.t += 0.25
        return httpx.Response(429) if request.url.host.endswith("adsb.fi") and feeds.count("adsb.fi") % 4 == 0 else response

    _install(monkeypatch, handler)
    users = [_user(i + 1, 40.0, -150.0 + 30.0 * i) for i in range(10)]
    served = {f"area {i + 1}": 0 for i in range(10)}

    async def get_users():
        return users

    async def nothing(*_args, **_kwargs):
        return None

    async def same(value):
        return value

    async def process(region, *, cycle_number, stagger):
        poll = await v35._shared_poller.poll(region, cycle_number=cycle_number, stagger_new_regions=stagger)
        if poll.fresh and poll.aircraft:
            served[f"area {region.users[0]['user_id']}"] += 1
        return 0, poll

    monkeypatch.setattr(v35, "_shared_poller", v35.SharedRegionPoller())
    monkeypatch.setattr(v35, "_process_shared_region", process)
    monkeypatch.setattr(v36, "_attach_admin_controls", same)
    monkeypatch.setattr(v36, "_record_v36_metrics", nothing)
    monkeypatch.setattr(v36, "_last_user_processed_mono", {})
    for name, value in (("_get_active_users", get_users), ("_record_worker_heartbeat", nothing), ("_total_cycles", 0),
                        ("_last_cycle_time", 0.0), ("_last_cycle_duration", 0.0)):
        monkeypatch.setattr(monitor, name, value)
    end = clock.t + 1200.0
    while clock.t < end:
        started = clock.t
        await v36._monitor_cycle_v36()
        clock.t += max(0.25, 5.0 - (clock.t - started))
    assert min(served.values()) > 0, f"good polls per area in 20 minutes: {served}"


def test_providers_15_opensky_comes_back_on_the_next_day(monkeypatch):
    """Nothing in the running alert loop asks for the key status, which is the only other place that resets it."""
    keys = OpenSkyKeyManager()
    today = datetime.now(timezone.utc).timetuple().tm_yday
    keys._keys = [OpenSkyKey("id", "x", "slot", is_exhausted=True, last_reset_day=today - 1)]
    monkeypatch.setattr(P, "opensky_key_manager", keys)
    assert P.OpenSkyProvider().can_request_now(), "the account used up yesterday still blocks OpenSky today"
