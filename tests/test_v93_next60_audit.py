"""The audit of the list of the next hour writes down each kind of mistake once, and nothing when the list was right. For 9.3.0."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from app.intelligence.next60_audit import FULL_LIST, Audit

T0 = 1_800_000_000.0


class Sim:
    """A place at 0, 0 with a radius of 15 km, and aircraft that fly north past it, 250 m/s."""

    def __init__(self) -> None:
        self.told: list[dict] = []
        self.audit = Audit(self._write)
        self.audit.choose([("u1", {"id": "p", "latitude": 0.0, "longitude": 0.0, "radius_km": 15.0})], T0)
        self.watch = self.audit.watches["u1"]

    async def _write(self, doc: dict) -> None:
        self.told.append(doc)

    def run(self, planes: dict[str, tuple[float, float]], lists, minutes: int = 40, alerts=lambda t: {}) -> list[str]:
        """planes: address to (passes at, kilometres east of the place). lists: seconds since T0 to rows."""

        async def play() -> None:
            for step in range(int(minutes * 4)):
                t = T0 + 15.0 * step
                known = {}
                for icao24, (passes, east) in planes.items():
                    north = (t - T0 - passes) * 0.25
                    if abs(north) < 85.0:
                        ac = SimpleNamespace(latitude=north / 111.2, longitude=east / 111.2, on_ground=False, callsign=f"TST{icao24[-1]}")
                        known[icao24] = SimpleNamespace(aircraft=ac, reported_at=t)
                self.audit.look(known, t)
                if step % 4 == 0:
                    await self.audit.read(self.watch, lists(t - T0), alerts(t), t)
                    await self.audit.judge(self.watch, known, t)

        asyncio.run(play())
        return [doc["mistake"] for doc in self.told]


def _row(icao24: str, eta: float) -> dict:
    return {"callsign": f"TST{icao24[-1]}", "icao_hex": icao24.upper(), "eta_seconds": eta, "closest_km": 5.0, "confidence": "High", "source": "arrival"}


def _right(icao24: str, passes: float):
    return lambda t: [_row(icao24, passes - t)] if t < passes else []


def test_a_list_that_was_right_leaves_no_mistake():
    sim = Sim()
    assert sim.run({"4b0001": (900.0, 5.0)}, _right("4b0001", 900.0)) == []
    assert sim.watch.count["kept"] == sim.watch.count["promises"] == 2 and sim.watch.count["passes"] == 1


def test_a_promise_that_flew_elsewhere_and_one_that_nobody_saw():
    sim = Sim()
    assert set(sim.run({"4b0001": (900.0, 60.0)}, _right("4b0001", 900.0))) == {"flew_elsewhere"}
    assert sim.told[0]["observed_closest_km"] == 60.0
    assert set(Sim().run({}, _right("4b0002", 900.0))) == {"not_seen"}


def test_an_aircraft_that_lands_inside_the_circle_did_come():
    """It goes down 8 km away and is not heard again: the promise was kept, and without one nothing was missing."""
    for lists, kept in ((_right("4b0001", 900.0), 2), (lambda t: [], 0)):
        sim = Sim()
        look = sim.audit.look
        sim.audit.look = lambda known, t, look=look: look(known if t <= T0 + 900.0 - 24.0 else {}, t)
        assert sim.run({"4b0001": (900.0, 5.0)}, lists) == [] and sim.watch.count["kept"] == kept


def test_a_pass_that_was_not_on_the_list():
    sim = Sim()
    assert sim.run({"4b0001": (1200.0, 5.0)}, lambda t: []) == ["missing"]
    assert sim.told[0]["known_before_s"] >= 180 and sim.told[0]["observed_closest_km"] == 5.0


def test_an_aircraft_that_stays_outside_the_radius_is_not_missing():
    assert Sim().run({"4b0001": (1200.0, 16.0)}, lambda t: []) == []


def test_a_time_that_jumps():
    sim = Sim()
    lists = lambda t: [_row("4b0001", (1200.0 if t < 300.0 else 900.0) - t)] if t < 900.0 else []
    assert sim.run({"4b0001": (900.0, 5.0)}, lists) == ["time_jumped"] and sim.told[0]["moved_s"] == -300


def test_a_row_that_vanishes_and_comes_back():
    sim = Sim()
    lists = lambda t: [] if 240.0 <= t < 420.0 or t >= 900.0 else [_row("4b0001", 900.0 - t)]
    assert sim.run({"4b0001": (900.0, 5.0)}, lists) == ["vanished_and_back"] and sim.told[0]["gone_s"] == 180


def test_another_time_than_the_alert_is_told_once():
    sim = Sim()
    alerts = lambda t: {"4b0001": {"passes_at": T0 + 780.0, "announced": True}}
    assert sim.run({"4b0001": (900.0, 5.0)}, _right("4b0001", 900.0), alerts=alerts) == ["other_time_than_alert"]
    assert sim.told[0]["difference_s"] == 120


def test_the_end_of_a_full_list_is_not_a_mistake():
    sim = Sim()
    filler = [_row(f"4c{i:04x}", 1000.0) | {"callsign": f"FIL{i}"} for i in range(FULL_LIST)]
    lists = lambda t: filler + [_row("4b0001", 3000.0 - t)] if t % 120.0 == 0.0 else filler
    assert "vanished_and_back" not in sim.run({}, lists, minutes=12)


def test_the_hourly_record_has_the_totals_and_no_place():
    sim = Sim()
    sim.run({"4b0001": (900.0, 5.0)}, _right("4b0001", 900.0))
    asyncio.run(sim.audit.report(T0 + 2400.0))
    record = sim.told[-1]
    assert record["kind"] == "next60_audit" and record["counts"]["kept"] == 2
    assert "latitude" not in json.dumps(record, default=str) and not sim.watch.count


def test_somebody_who_moved_starts_again():
    sim = Sim()
    sim.audit.choose([("u1", {"id": "p", "latitude": 1.0, "longitude": 0.0, "radius_km": 15.0})], T0 + 60.0)
    assert sim.audit.watches["u1"] is not sim.watch
    sim.audit.choose([], T0 + 120.0)
    assert not sim.audit.watches


async def test_a_late_answer_of_the_archive_does_not_empty_the_list(monkeypatch):
    """On 2026-12-27 both lists were empty for a minute, because the archive had not answered in time."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    from app.intelligence import next60_engine_v61 as engine
    from app.route_oracle.models import Next60CorridorCadence

    now = datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc)
    usual = [Next60CorridorCadence("BAW117", "EGLL", "KJFK", 2.0, 1500.0, 3.0, 9, "30d", "x"), Next60CorridorCadence("BAW1", "EGLL", "KJFK", 2.0, 60.0, 3.0, 9, "30d", "x")]
    answer = AsyncMock(return_value=([], usual))
    monkeypatch.setattr(engine.route_oracle_client, "project_next60", answer)
    ask = lambda seconds, place=engine.Place(51.5, 0.0, 15.0): engine._ask_archive(place, [], now + timedelta(seconds=seconds), usual_too=True)  # noqa: E731
    assert len((await ask(0))[1]) == 2
    for failure in ({"return_value": ([], [])}, {"side_effect": ConnectionError("away")}):
        answer.configure_mock(**failure)
        _, kept = await ask(100)
        assert [(c.callsign, c.expected_eta_s) for c in kept] == [("BAW117", 1400.0)], "same moment as before, and what has passed is gone"
    assert await ask(100, engine.Place(40.0, 0.0, 15.0)) == ([], []), "another place has nothing to fall back to"
    assert await ask(200) == ([], []), "after three minutes it is no longer true"
