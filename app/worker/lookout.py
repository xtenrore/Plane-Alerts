"""Keeps a fresh picture of the sky over every area, with as few questions as possible.

Free flight data is the hard limit: adsb.fi takes one question a second from us, for everything. So the
next question always goes to whatever is most overdue for its need. A question is either a look at one
area, or, when flights in several areas are being confirmed or announced, one that asks for all of those
flights at once by their numbers. The alert round never waits for any of this; it uses what is there.

With an OpenSky account one question every 90 seconds shows the whole world. It says which aircraft could come to
whom, and those are then followed by number. OpenSky misses some of the low ones, so areas are still looked at: at
the usual pace while there are turns enough for everybody, and less often in the calm areas when there are not.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import math
import time
from typing import Any, Iterable

from app.aircraft.providers import ALERTS, LAB, AircraftDataProvider
from app.config import settings
from app.worker import monitor
from app.worker.areas import Area, AreaMap
from app.worker.passes import remember_passes
from app.worker.recorder import recorder
from app.worker.scale_v53 import SpatialIndex, build_user_spatial_index, partition_aircraft_by_user
from app.worker.sky import Sky, flat_km, moved_forward
from app.worker.world import OLDEST_POSITION_S, world

logger = logging.getLogger(__name__)

# How long a picture lasts: something is close, there is a lot of traffic around the people here, there is none.
CLOSE_S, BUSY_S, QUIET_S = 5.0, 15.0, 30.0
BACKUP_FROM = 0.8  # the backups allow few questions, so they are not asked for the last bit of freshness
NEW_AREA_HEAD_START = 3.0  # a new area counts as this many intervals overdue
MAX_FLIGHTS_ASKED = 40
FOLLOW_EVERY_S = 5.0
FLIGHT_RETRY_S = 60.0
MAX_UNDER_WAY = 6
SHARED_PICTURE_MAX_AGE_S = 120.0
LOCAL_RECEIVER_S = 5.0
SCOUT_S, SCOUT_ALONE_S = 90.0, 30.0
SPARSE_LOOK_S = 60.0  # a calm area whose few aircraft are followed by number, while turns are scarce
SPARSE_FLIGHTS = 8  # above this one look at the area is cheaper than following everybody in it
SCOUTED_S = SCOUT_S + 30.0  # what OpenSky showed counts until the next picture, which may be late
SCARCE_FROM = 0.7  # the part of the turns that looks at all areas would need


def _is_address(icao24: str) -> bool:
    """A real 24-bit address. Some sources invent one, with a ~ in front, for aircraft that send none."""
    return len(icao24) == 6 and all(letter in "0123456789abcdef" for letter in icao24)


@dataclass(frozen=True, slots=True)
class Wanted:
    """A flight somebody is waiting for: how fresh its position should be, and how much that matters."""

    icao24: str
    callsign: str
    every_s: float
    weight: float


@dataclass(slots=True)
class Watched:
    """An area and what is known about its need for a new picture."""

    area: Area
    since: float
    looked_at: float | None = None
    asking: bool = False
    need_s: float = BUSY_S
    traffic: float = 3.0
    close: bool = False
    sparse_until: float = 0.0
    wanted: list[Wanted] = field(default_factory=list)
    scouted: list[Wanted] = field(default_factory=list)  # from OpenSky, until the alert round knows them itself

    def age_s(self, now: float) -> float:
        return now - (self.since - NEW_AREA_HEAD_START * self.need_s if self.looked_at is None else self.looked_at)

    def overdue(self, now: float, scarce: bool = False) -> float:
        need = SPARSE_LOOK_S if scarce and now < self.sparse_until else self.need_s
        return self.age_s(now) / need * (2.0 if self.area.incomplete else 1.0)


class Lookout:
    def __init__(self, sky: Sky) -> None:
        self.sky = sky
        self.index: SpatialIndex = build_user_spatial_index([])
        self.users: list[dict[str, Any]] = []
        self.watched: dict[str, Watched] = {}
        self.questions = 0
        self._fresh_areas: set[str] = set()
        self._questions_before = 0
        self._areas = AreaMap()
        self._watching: dict[int, Any] = {}
        self._flights_asked: dict[str, tuple[float, int]] = {}
        self._followed_at = -math.inf
        self._under_way: set[asyncio.Task] = set()
        self._loops: list[asyncio.Task] = []
        self._changed = asyncio.Event()

    # ---- who is being watched -----------------------------------------------------------------
    def watch(self, users: list[dict[str, Any]]) -> list[Area]:
        """Take over the users of this round. Cheap when nothing has changed."""
        now = time.monotonic()
        areas = self._areas.update(users)
        users = [user for user in users if int(user["user_id"]) in self._areas.places]
        if self._areas.places != self._watching:
            self._watching, self.index = self._areas.places, build_user_spatial_index(users)
        self.users = users
        for area in areas:
            if area.key not in self.watched:
                self.watched[area.key] = Watched(area, now)
                self._changed.set()
        for key in self.watched.keys() - self._areas.areas.keys():
            del self.watched[key]
        return areas

    def since_last_round(self) -> tuple[set[str], int]:
        """Areas with a new picture and the number of questions asked, since this was called last."""
        fresh, self._fresh_areas = self._fresh_areas, set()
        asked, self._questions_before = self.questions - self._questions_before, self.questions
        return fresh, asked

    def area_of(self, user_id: int) -> str | None:
        return self._areas.area_of(user_id)

    def set_need(self, key: str, *, close: bool, aircraft: int) -> None:
        """After a new picture: is anything close to somebody here, and how many aircraft could come to them?

        Known flights are followed by number, so a look at an area is mostly there to find new ones. How many
        there will be shows in the traffic of the last pictures. Four times the traffic is worth twice the looks.
        """
        state = self.watched.get(key)
        if state is not None:
            state.close = close
            state.traffic += 0.3 * (aircraft - state.traffic)
            state.need_s = max(BUSY_S, QUIET_S / math.sqrt(1.0 + state.traffic))

    def set_wanted(self, wanted: dict[str, list[Wanted]]) -> None:
        for key, state in self.watched.items():
            state.wanted = wanted.get(key, [])
        self._changed.set()

    def turns_are_scarce(self) -> bool:
        """Would looking at every area as often as it needs take most of the turns?"""
        turn_s = float(monitor.get_provider_manager().adsb_fi._min_interval) or 1.0
        return sum(turn_s / state.need_s for state in self.watched.values()) > SCARCE_FROM

    # ---- what to ask next ---------------------------------------------------------------------
    def _flights_due(self, now: float) -> tuple[list[tuple[float, Wanted]], dict[str, float]]:
        """Flights to ask for by number with how overdue each is, and how urgent a look at a whole area is instead."""
        wall = time.time()
        by_number: dict[str, tuple[float, Wanted]] = {}
        by_area: dict[str, float] = {}
        together = sum(bool(state.wanted or (state.scouted and now < state.sparse_until)) for state in self.watched.values()) > 1
        for key, state in self.watched.items():
            waited_for = {flight.icao24 for flight in state.wanted}
            scouted = [flight for flight in state.scouted if flight.icao24 not in waited_for] if now < state.sparse_until else []
            for flight in (*state.wanted, *scouted):
                known = self.sky.known.get(flight.icao24)
                # Seen by OpenSky only: the first exact position is due at once.
                age_s = wall - known.reported_at if known is not None else flight.every_s if flight in scouted else 0.0
                late = age_s / flight.every_s
                if late < 0.7:
                    continue
                urgency = late * flight.weight if late >= 1.0 else 0.0  # nearly due flights come along for free
                asked_at, missed = self._flights_asked.get(flight.icao24, (-math.inf, 0))
                if together and _is_address(flight.icao24) and not (missed >= 2 and now - asked_at < FLIGHT_RETRY_S):
                    if now - asked_at >= 2.0 and urgency >= by_number.get(flight.icao24, (0.0,))[0]:
                        by_number[flight.icao24] = urgency, flight
                elif flight not in scouted and age_s <= state.age_s(now) + 10.0:  # else the last look did not find it: it has landed or is out of range
                    by_area[key] = max(by_area.get(key, 0.0), urgency)
        return sorted(by_number.values(), key=lambda row: row[0], reverse=True)[:MAX_FLIGHTS_ASKED], by_area

    def _next(self, now: float) -> tuple[float, Watched | list[Wanted]] | None:
        """The most overdue question, with how overdue it is: 1 means just in time."""
        flights, by_area = self._flights_due(now)
        best: tuple[float, Watched] | None = None
        scarce = self.turns_are_scarce()
        for key, state in self.watched.items():
            if state.asking:
                continue
            overdue = max(state.overdue(now, scarce), by_area.get(key, 0.0))
            if overdue < 1.0 and not (state.close and state.age_s(now) >= CLOSE_S - 0.25):
                continue
            if best is None or overdue > best[0]:
                best = overdue, state
        # One question refreshes up to forty flights in all areas, so it goes first, but not more often than every five seconds.
        if flights and flights[0][0] > 0.0 and now - self._followed_at >= FOLLOW_EVERY_S:
            return max(1.0, flights[0][0]), [flight for _, flight in flights]
        return best

    @staticmethod
    def _source(overdue: float) -> AircraftDataProvider | None:
        """The main source, or while that one is out of order whatever else would answer."""
        manager = monitor.get_provider_manager()
        if math.isfinite(manager.adsb_fi.time_until_ready_s()):
            return manager.adsb_fi
        if overdue < BACKUP_FROM:
            return None
        return next((source for source in (manager.adsb_lol, manager.adsb_one, manager.airplanes_live) if source.can_request_now()), None)

    async def step(self) -> None:
        """Ask one question, or wait a moment when there is nothing to ask."""
        job = self._next(time.monotonic())
        source = self._source(job[0]) if job is not None else None
        if source is None or len(self._under_way) >= MAX_UNDER_WAY:
            await self._pause(0.5)
            return
        # What is not overdue yet only takes turns that nobody else wants.
        main = source is monitor.get_provider_manager().adsb_fi
        if not await source.take_turn(LAB if main and job[0] < 1.0 else ALERTS, max_wait_s=3.0):
            await self._pause(0.2)
            return
        job = self._next(time.monotonic()) or job  # the world went on while standing in line
        self.questions += 1
        what = job[1]
        if isinstance(what, Watched):
            what.asking = True
            question = self._look(what, source)
        elif main:
            question = self._follow(what, source)
        else:
            question = self._look(max(self.watched.values(), key=lambda state: state.overdue(time.monotonic())), source)
        task = asyncio.create_task(question, name="flight-data-question")
        self._under_way.add(task)
        task.add_done_callback(self._under_way.discard)

    async def _pause(self, seconds: float) -> None:
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    # ---- asking -------------------------------------------------------------------------------
    async def _look(self, state: Watched, source: AircraftDataProvider) -> None:
        area = state.area
        circle = area.latitude, area.longitude, area.radius_nm
        try:
            rows = await monitor.get_provider_manager().answer(source, source.get_aircraft_in_area(*circle))
        finally:
            state.asking = False
        if rows is None:
            return  # nobody answered: the old picture stays and grows older, it does not become an empty sky
        now = time.time()
        state.looked_at = time.monotonic()
        if circle == (area.latitude, area.longitude, area.radius_nm):
            area.incomplete = False
        self._fresh_areas.add(area.key)
        accepted = self.sky.take(rows, now, self.index)
        logger.debug("area_picture area=%s source=%s aircraft=%d new=%d", area.key, source.name, len(rows), len(accepted))
        await remember_passes(area, accepted, now)
        await recorder.keep(rows, source.name, everywhere=True)

    async def _follow(self, flights: list[Wanted], source: AircraftDataProvider) -> None:
        now = self._followed_at = time.monotonic()
        for flight in flights:
            self._flights_asked[flight.icao24] = now, self._flights_asked.get(flight.icao24, (0.0, 0))[1]
        rows = await monitor.get_provider_manager().answer(source, source.get_flights([flight.icao24 for flight in flights]))
        if rows is None:
            return
        self.sky.take(rows, time.time(), self.index)
        found = {row.icao24 for row in rows}
        for flight in flights:
            missed = 0 if flight.icao24 in found else self._flights_asked.get(flight.icao24, (now, 0))[1] + 1
            self._flights_asked[flight.icao24] = now, missed
        await recorder.keep(rows, source.name, everywhere=True)
        for icao24 in [icao24 for icao24, (at, _) in self._flights_asked.items() if now - at > 600.0]:
            del self._flights_asked[icao24]

    # ---- running ------------------------------------------------------------------------------
    def ensure_running(self) -> None:
        if self._loops and not any(loop.done() for loop in self._loops):
            return
        for loop in self._loops:
            loop.cancel()
        monitor.get_provider_manager().shared_picture = self.picture
        steps = (self.step, self._listen_locally, self._scout)
        self._loops = [asyncio.create_task(self._keep_going(step), name=f"lookout-{step.__name__.strip('_')}") for step in steps]

    @staticmethod
    async def _keep_going(step) -> None:
        while True:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("lookout_step_failed step=%s", step.__name__)
                await asyncio.sleep(1.0)

    async def close(self) -> None:
        tasks = [*self._loops, *self._under_way]
        self._loops = []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _listen_locally(self) -> None:
        """A receiver of our own costs nothing, so it is read all the time, for all areas at once."""
        local = monitor.get_provider_manager().local
        await asyncio.sleep(LOCAL_RECEIVER_S)
        # A profile can say that it does without the receiver, for example while its antenna is being moved.
        wanted = any((user.get("preferences") or {}).get("use_receiver", True) for user in self.users)
        if self.watched and wanted and local.reserve(ALERTS):
            rows = await monitor.get_provider_manager().answer(local, local.get_aircraft_in_area(0.0, 0.0, 20_000))
            self.sky.take(rows or [], time.time(), self.index)

    async def _scout(self) -> None:
        """With an OpenSky account one question covers the whole world and shows which areas have nothing coming."""
        manager = monitor.get_provider_manager()
        source = manager.opensky
        if not self.watched or not await source.take_turn(ALERTS, max_wait_s=1.0):
            await asyncio.sleep(5.0)
            return
        rows = await manager.answer(source, source.get_world())
        if rows is not None:
            world.take(rows, time.time())
            await self._use_scouted(rows)
            await recorder.keep(rows, source.name, everywhere=False)
        await asyncio.sleep(SCOUT_S if math.isfinite(manager.adsb_fi.time_until_ready_s()) else SCOUT_ALONE_S)

    async def _use_scouted(self, rows: list[Any]) -> None:
        """Which aircraft could come to whom, by OpenSky's picture. Its positions decide only whom to follow."""
        from app.worker.v36 import NOT_NOW, how_near

        wall, users = time.time(), self.users
        near = [
            row for row in rows
            if row.has_position and row.on_ground is not True and row.timestamp is not None
            and wall - float(row.timestamp) <= OLDEST_POSITION_S and self.index.watched(row.latitude, row.longitude)
        ]
        by_user, _ = partition_aircraft_by_user(users, near, self.index)
        coming: dict[str, dict[str, Any]] = {key: {} for key in self.watched}
        for number, user in enumerate(users):
            if number % 50 == 49:
                await asyncio.sleep(0)
            place, found = user["location"], coming.get(self.area_of(int(user["user_id"])) or "")
            if found is None:
                continue
            reach = float(place.get("radius_km") or settings.default_radius_km)
            for ac in by_user.get(int(user["user_id"]), ()):
                if ac.icao24 not in found and how_near(ac, wall - float(ac.timestamp), float(place["latitude"]), float(place["longitude"]), reach)[0] != NOT_NOW:
                    found[ac.icao24] = ac
        now = time.monotonic()
        for key, found in coming.items():
            state = self.watched.get(key)
            if state is None:
                continue
            if len(found) > SPARSE_FLIGHTS:
                state.sparse_until, state.scouted = 0.0, []
                continue
            every = max(BUSY_S, QUIET_S / math.sqrt(1.0 + len(found)))
            state.sparse_until = now + SCOUTED_S
            state.scouted = [Wanted(icao24, str(ac.callsign or "").strip().upper(), every, 0.8) for icao24, ac in found.items()]
        self._changed.set()
        if not math.isfinite(monitor.get_provider_manager().adsb_fi.time_until_ready_s()):
            self.sky.take(near, wall, self.index)  # better than nothing

    # ---- for everybody else -------------------------------------------------------------------
    def picture(self, latitude: float, longitude: float, radius_nm: int, *, as_reported: bool = False) -> list[Any] | None:
        """What is known around a place, moved forward to now, or None when no fresh picture covers it."""
        now, reach_km = time.monotonic(), radius_nm * 1.852
        for state in self.watched.values():
            if state.looked_at is None or now - state.looked_at > SHARED_PICTURE_MAX_AGE_S:
                continue
            east, north = flat_km(latitude, longitude, state.area.latitude, state.area.longitude)
            if state.area.radius_nm * 1.852 - math.hypot(east, north) >= min(reach_km, 222.0):
                break
        else:
            return None
        wall, out = time.time(), []
        for known in self.sky.known.values():
            ac = known.aircraft
            if abs(ac.latitude - latitude) * 111.2 <= reach_km and math.hypot(*flat_km(ac.latitude, ac.longitude, latitude, longitude)) <= reach_km:
                out.append(ac.model_copy(update={"position_age_s": wall - known.reported_at}) if as_reported else moved_forward(ac, wall))
        return out

    def fresh_pictures(self, max_age_s: float) -> list[str]:
        """The areas whose picture is not older than this."""
        now = time.monotonic()
        return [key for key, state in self.watched.items() if state.looked_at is not None and now - state.looked_at <= max_age_s]

    def snapshot(self) -> dict[str, Any]:
        """For the health page: how old the pictures are."""
        now = time.monotonic()
        ages = sorted(state.age_s(now) for state in self.watched.values() if state.looked_at is not None)
        return {
            "areas": len(self.watched),
            "without_picture": len(self.watched) - len(ages),
            "picture_age_p50_s": round(ages[len(ages) // 2], 1) if ages else None,
            "picture_age_max_s": round(ages[-1], 1) if ages else None,
            "flights_followed": sum(len(state.wanted) for state in self.watched.values()),
            "questions": self.questions,
        }


def flights_wanted(rows: Iterable[tuple[str, Wanted]]) -> dict[str, list[Wanted]]:
    """The flights to follow, per area; where several people wait for one flight the most urgent need counts."""
    best: dict[str, dict[str, Wanted]] = {}
    for area, flight in rows:
        flights = best.setdefault(area, {})
        other = flights.get(flight.icao24)
        if other is None or flight.weight / flight.every_s > other.weight / other.every_s:
            flights[flight.icao24] = flight
    return {area: list(flights.values()) for area, flights in best.items()}
