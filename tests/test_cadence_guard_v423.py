from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from app.aircraft import providers
from app.intelligence.trajectory import TrajectoryHistoryStore
from app.worker import cadence_guard_v423 as guard
from app.worker import lookout as lookout_module
from tests.virtual_time import run_virtually


class _Cursor:
    def __init__(self, documents):
        self._documents = list(documents)
        self._index = 0

    def __aiter__(self):
        self._index = 0
        return self

    async def __anext__(self):
        if self._index >= len(self._documents):
            raise StopAsyncIteration
        item = self._documents[self._index]
        self._index += 1
        return item


class _Collection:
    def __init__(self, documents):
        self.documents = list(documents)
        self.find_calls = 0
        self.find_one_calls = 0

    def find(self, query):
        self.find_calls += 1
        user_id = query.get("user_id")
        allowed = set(query.get("aircraft_icao24", {}).get("$in", []))
        return _Cursor(
            document
            for document in self.documents
            if document.get("user_id") == user_id
            and document.get("aircraft_icao24") in allowed
        )

    async def find_one(self, query, *args, **kwargs):
        self.find_one_calls += 1
        for document in self.documents:
            if all(document.get(key) == value for key, value in query.items()):
                return document
        return None


class _Db:
    def __init__(self, states):
        self.states = states

    def __getitem__(self, name):
        if name == "approach_states":
            return self.states
        raise KeyError(name)


class _Aircraft:
    def __init__(self, icao24: str, age: float = 0.0):
        self.icao24 = icao24
        self.position_age_s = age
        self.data_quality = "live"

    def model_copy(self, *, update):
        copy = _Aircraft(self.icao24, self.position_age_s)
        copy.data_quality = self.data_quality
        for key, value in update.items():
            setattr(copy, key, value)
        return copy


@pytest.mark.asyncio
async def test_match_prefetches_approach_states_once(monkeypatch):
    states = _Collection(
        [
            {"_id": "one", "user_id": 7, "aircraft_icao24": "abc", "active": True},
            {"_id": "two", "user_id": 7, "aircraft_icao24": "def", "active": False},
        ]
    )
    db = _Db(states)

    monkeypatch.setattr(guard, "_ORIGINAL_GET_DB", lambda: db)
    monkeypatch.setattr(guard.monitor, "get_db", guard._cached_get_db)

    async def fake_original_match(user, aircraft_list, results_by_provider):
        collection = guard.monitor.get_db()["approach_states"]
        first = await collection.find_one({"user_id": 7, "aircraft_icao24": "abc"})
        second = await collection.find_one({"user_id": 7, "aircraft_icao24": "def"})
        missing = await collection.find_one({"user_id": 7, "aircraft_icao24": "ghi"})
        assert first["_id"] == "one"
        assert second["_id"] == "two"
        assert missing is None
        return 3

    monkeypatch.setattr(guard, "_ORIGINAL_MATCH", fake_original_match)

    result = await guard._match_user_aircraft_batched(
        {"user_id": 7},
        [_Aircraft("abc"), _Aircraft("def"), _Aircraft("ghi")],
        {},
    )

    assert result == 3
    assert states.find_calls == 1
    assert states.find_one_calls == 0


def test_slow_source_leaves_the_recent_picture_in_use(monkeypatch):
    """A source that does not answer neither empties the sky nor stops the round from using what is there."""
    from app.worker.lookout import Lookout
    from app.worker.sky import Sky

    delays = iter([0.1])

    async def answer(request):
        await asyncio.sleep(next(delays, 1000.0))
        row = {"hex": "abc", "flight": "THY1", "lat": 41.2, "lon": 29.0, "seen_pos": 2.0, "gs": 250, "track": 90, "alt_baro": 9000, "t": "A321"}
        return httpx.Response(200, json={"now": time.time(), "ac": [row]})

    async def scenario():
        monkeypatch.setattr(providers, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        monkeypatch.setattr(guard.monitor, "_provider_manager", providers.ProviderManager())
        monkeypatch.setattr(guard.monitor, "_history", TrajectoryHistoryStore())
        monkeypatch.setattr(lookout_module, "remember_passes", lambda *_a: asyncio.sleep(0))
        lookout = Lookout(Sky())
        lookout.watch([{"user_id": 7, "location": {"latitude": 41.0, "longitude": 29.0, "radius_km": 15.0}, "preferences": {}}])
        assert lookout.picture(41.0, 29.0, 80) is None, "without any answer there is no picture, not an empty one"
        lookout.ensure_running()
        await asyncio.sleep(30.0)
        return lookout.picture(41.0, 29.0, 80)

    (aircraft,) = run_virtually(scenario())
    assert aircraft.icao24 == "abc"
    assert aircraft.position_age_s >= 29.0, "the age of an old position is not hidden"
    assert aircraft.longitude > 29.02, "but it has flown on since"
