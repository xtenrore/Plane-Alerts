"""Shared flight data: many people, few questions."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from app.aircraft import providers
from app.intelligence.trajectory import TrajectoryHistoryStore
from app.worker import lookout as lookout_module
from app.worker import monitor
from app.worker.areas import AreaMap
from app.worker.lookout import Lookout
from app.worker.sky import Sky
from tests.virtual_time import run_virtually


def _user(uid: int, lat: float, lon: float, radius_km: float = 15.0) -> dict:
    return {
        "user_id": uid,
        "location": {
            "latitude": lat,
            "longitude": lon,
            "radius_km": radius_km,
            # Deliberately different legacy geohashes: cell boundaries are not
            # a boundary for provider requests.
            "geohash": f"legacy-{uid}",
        },
        "preferences": {},
    }


def _row(lat: float = 41.02, lon: float = 29.01) -> dict:
    return {"hex": "4bb123", "flight": "THY1017", "lat": lat, "lon": lon, "alt_baro": 11500, "gs": 398, "track": 180, "seen_pos": 1.0, "t": "A321"}


@pytest.fixture
def sources(monkeypatch):
    """Every flight-data source answers what ``answers`` says; ``asked`` lists the questions."""

    class Sources:
        asked: list[tuple[float, str]] = []
        answers: dict[str, list[dict] | int] = {"adsb.fi": [_row()], "adsb.lol": [_row()], "airplanes.live": 403, "adsb.one": 403}

        def names(self) -> list[str]:
            return [name for _, name in self.asked]

    state = Sources()
    state.asked, state.answers = [], dict(Sources.answers)

    async def answer(request: httpx.Request) -> httpx.Response:
        name = next(n for n in state.answers if request.url.host.endswith(n))
        state.asked.append((time.monotonic(), name))
        rows = state.answers[name]
        return httpx.Response(rows) if isinstance(rows, int) else httpx.Response(200, json={"now": time.time(), "ac": rows})

    monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore())
    monkeypatch.setattr(lookout_module, "remember_passes", lambda *_a: asyncio.sleep(0))
    return state


def _watch(monkeypatch, *users: dict, close: bool = False, busy: bool = False) -> Lookout:
    monkeypatch.setattr(monitor, "_provider_manager", providers.ProviderManager())
    lookout = Lookout(Sky())
    lookout.watch(list(users))
    for _ in range(20):  # the traffic of the last pictures counts, not of one alone
        for key in lookout.watched:
            lookout.set_need(key, close=close, aircraft=5 if busy else 0)
    lookout.ensure_running()
    return lookout


def test_nearby_users_share_one_region_even_across_legacy_geohashes():
    users = [_user(i, 41.0 + (i % 10) * 0.002, 29.0 + (i // 10) * 0.002) for i in range(1, 101)]

    areas = AreaMap().update(users)

    assert len(areas) == 1
    assert len(areas[0].users) == 100
    assert areas[0].radius_nm <= 250


def test_distant_users_are_split_into_safe_provider_regions():
    users = [
        _user(1, 41.9028, 12.4964),  # Rome
        _user(2, 51.5074, -0.1278),  # London
    ]

    areas = AreaMap().update(users)

    assert len(areas) == 2
    assert all(area.radius_nm <= 250 for area in areas)


def test_moving_to_another_city_does_not_reuse_the_old_picture(monkeypatch, sources):
    async def scenario():
        lookout = _watch(monkeypatch, _user(1, 41.0, 29.0))
        await asyncio.sleep(1.0)
        (before,) = lookout.watched.values()
        assert before.looked_at is not None
        lookout.watch([_user(1, 51.5, -0.1)])
        (after,) = lookout.watched.values()
        assert after.area.key != before.area.key
        assert after.looked_at is None
        assert lookout.picture(51.5, -0.1, 100) is None

    run_virtually(scenario())


def test_successful_region_poll_uses_one_public_provider_and_cache(monkeypatch, sources):
    async def scenario():
        lookout = _watch(monkeypatch, _user(1, 41.0, 29.0), busy=True)
        await asyncio.sleep(10.0)
        assert sources.names() == ["adsb.fi"]
        assert [ac.icao24 for ac in lookout.picture(41.0, 29.0, 100)] == ["4bb123"]

    run_virtually(scenario())


def test_quiet_region_reuses_snapshot_for_discovery_interval(monkeypatch, sources):
    async def scenario():
        _watch(monkeypatch, _user(1, 41.0, 29.0), busy=True)
        await asyncio.sleep(61.0)

    run_virtually(scenario())
    assert 4 <= len(sources.asked) <= 5, "a quiet region is looked at every fifteen seconds"


def test_hot_region_returns_to_five_second_provider_polling(monkeypatch, sources):
    async def scenario():
        _watch(monkeypatch, _user(1, 41.0, 29.0), close=True, busy=True)
        await asyncio.sleep(61.0)

    run_virtually(scenario())
    assert 11 <= len(sources.asked) <= 14, "with an aircraft close by the picture is renewed every five seconds"


def test_silent_primary_uses_one_backup_instead_of_every_provider(monkeypatch, sources):
    sources.answers["adsb.fi"] = 503

    async def scenario():
        lookout = _watch(monkeypatch, _user(1, 41.0, 29.0), busy=True)
        await asyncio.sleep(12.0)
        return set(lookout.sky.known)

    assert run_virtually(scenario()) == {"4bb123"}
    assert sources.names().count("adsb.lol") == 1
    assert "airplanes.live" not in sources.names() and "adsb.one" not in sources.names()


def test_empty_region_is_cached_instead_of_retrying_each_five_second_tick(monkeypatch, sources):
    sources.answers["adsb.fi"] = []

    async def scenario():
        lookout = _watch(monkeypatch, _user(1, 41.0, 29.0))
        await asyncio.sleep(25.0)
        assert lookout.picture(41.0, 29.0, 100) == []

    run_virtually(scenario())
    assert sources.names() == ["adsb.fi"], "an empty sky is an answer: nobody else is asked, and not again right away"
