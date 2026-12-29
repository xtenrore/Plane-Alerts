"""Watches the lists of the next hour and tells Prediction Lab where they were wrong.

Once a minute the list of a few people is read exactly as they see it, and what really flies past is followed. Five
kinds of mistakes are written down, each with the numbers needed to find out why (kind ``next60_mistake``):

* ``flew_elsewhere``: it was promised and was in the air at that time, but somewhere else,
* ``not_seen``: it was promised and nobody saw it. It may not have flown today, or nobody received it,
* ``missing``: it came, was known for three minutes and was not on the list,
* ``time_jumped``: from one list to the next its time moved by more than two minutes,
* ``vanished_and_back``: it left the list and came back before it passed,
* ``other_time_than_alert``: the alert engine expected it more than a minute earlier or later.

Every hour one ``next60_audit`` record says how many promises, passes and steps there were, so that the mistakes can be
read as shares. The audit changes no list and asks no source.
"""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import math
import time
from typing import Any, Awaitable, Callable

from app.prediction_lab_files_v55 import append_evidence
from app.storage_pressure import extras_paused
from app.version import VERSION
from app.worker.sky import flat_km

logger = logging.getLogger(__name__)

LIST_EVERY_S, LOOK_EVERY_S, REPORT_EVERY_S = 60.0, 15.0, 3600.0
MOST_PLACES = 6  # one list costs up to half a second of computing
JUMP_S, OTHER_S = 120.0, 60.0
CAME_WITHIN_S = 600.0  # a promise counts as kept when the aircraft passes this close to its time, or within half of the time to go
KNOWN_BEFORE_S = 180.0
WATCHED_KM = 90.0
LEFT_KM = 5.0  # farther than its closest point by this much: the pass is over
LANDED_AFTER_S = 300.0  # not heard for this long inside the circle: it landed there or went too low to be received
FORGET_S = 2 * 3600.0
MOST_MISTAKES_AN_HOUR = 400
FULL_LIST = 60  # next60_engine_v61.ROWS

Write = Callable[[dict[str, Any]], Awaitable[Any]]


@dataclass(slots=True)
class Row:
    """One flight on one list, from its first appearance."""

    icao24: str
    first_at: float
    seen_at: float
    passes_at: float
    source: str
    promises: list[tuple[float, float, str, str, float | None]] = field(default_factory=list)  # said at, passes at, confidence, source, km
    gone_since: float | None = None
    told: set[str] = field(default_factory=set)


@dataclass(slots=True)
class Visitor:
    """An aircraft within reach and its closest point so far."""

    callsign: str
    known_since: float
    at: float
    east: float
    north: float
    closest_km: float
    closest_at: float
    over: bool = False


@dataclass(slots=True)
class Watch:
    """One place with its list and its sky."""

    user_id: str
    profile: dict[str, Any]
    since: float
    lists: deque[float] = field(default_factory=lambda: deque(maxlen=180))
    rows: dict[str, Row] = field(default_factory=dict)
    visitors: dict[str, Visitor] = field(default_factory=dict)
    passes: deque[tuple[str, str, float, float]] = field(default_factory=lambda: deque(maxlen=2000))  # icao24, callsign, at, km
    judged: set[tuple[str, float]] = field(default_factory=set)
    count: Counter = field(default_factory=Counter)

    @property
    def reach_km(self) -> float:
        return max(WATCHED_KM, self.radius_km + 40.0)

    @property
    def radius_km(self) -> float:
        return float(self.profile.get("radius_km") or 15.0)


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")


def _ahead(seconds: float) -> str:
    return "0-10m" if seconds <= 600.0 else "10-30m" if seconds <= 1800.0 else "30-60m"


class Audit:
    def __init__(self, write: Write = append_evidence) -> None:
        self.write = write
        self.watches: dict[str, Watch] = {}
        self._told, self._told_since = 0, 0.0

    async def _tell(self, watch: Watch, mistake: str, now: float, **what: Any) -> None:
        watch.count[mistake] += 1
        if now - self._told_since > 3600.0:
            self._told, self._told_since = 0, now
        if self._told < MOST_MISTAKES_AN_HOUR:  # the hourly record still counts all of them
            self._told += 1
            await self.write({
                "kind": "next60_mistake", "mistake": mistake, "captured_at": datetime.fromtimestamp(now, timezone.utc), "release_version": VERSION,
                "user_id": watch.user_id, "alert_radius_km": watch.radius_km, **what,
            })

    # ---- the sky ------------------------------------------------------------------------------
    def look(self, known: dict[str, Any], now: float) -> None:
        """Follow everything near the places. Between two looks an aircraft flew straight on."""
        for watch in self.watches.values():
            latitude, longitude = float(watch.profile["latitude"]), float(watch.profile["longitude"])
            for icao24, state in known.items():
                ac = state.aircraft
                if abs(ac.latitude - latitude) * 111.2 > watch.reach_km or ac.on_ground is True:
                    continue
                east, north = flat_km(ac.latitude, ac.longitude, latitude, longitude)
                km = math.hypot(east, north)
                old = watch.visitors.get(icao24)
                if km > watch.reach_km or (old is not None and state.reported_at <= old.at):
                    continue
                callsign = str(ac.callsign or "").strip().upper()
                if old is None or state.reported_at - old.at > 180.0:
                    watch.visitors[icao24] = Visitor(callsign, state.reported_at, state.reported_at, east, north, km, state.reported_at)
                    continue
                dx, dy = east - old.east, north - old.north
                size = dx * dx + dy * dy
                part = max(0.0, min(1.0, -(old.east * dx + old.north * dy) / size)) if size > 1e-9 else 1.0
                nearest = math.hypot(old.east + part * dx, old.north + part * dy)
                if old.over and km < old.closest_km + 1.0:
                    old.over, old.closest_km = False, km  # it comes back
                if nearest < old.closest_km:
                    old.closest_km, old.closest_at = nearest, old.at + part * (state.reported_at - old.at)
                old.callsign, old.at, old.east, old.north = callsign or old.callsign, state.reported_at, east, north
                if not old.over and km > old.closest_km + LEFT_KM and old.closest_at > watch.since:
                    old.over = True
                    watch.passes.append((icao24, old.callsign, old.closest_at, old.closest_km))
                    old.closest_km = km  # a second pass counts by itself
            for icao24, old in watch.visitors.items():
                if not old.over and now - old.at > LANDED_AFTER_S and old.closest_km <= watch.radius_km and old.closest_at > watch.since:
                    # It came and never flew away again. That keeps a promise, but it is no pass the list had to know.
                    old.over = True
                    watch.passes.append((icao24, old.callsign, old.closest_at, old.closest_km))
                    watch.judged.add((icao24, old.closest_at))
            for icao24 in [key for key, visitor in watch.visitors.items() if now - visitor.at > FORGET_S]:
                del watch.visitors[icao24]

    # ---- the list -----------------------------------------------------------------------------
    async def read(self, watch: Watch, rows: list[dict[str, Any]], alerts: dict[str, dict[str, Any]], now: float) -> None:
        """Compare a new list with the one before it and with the alert engine."""
        before = watch.lists[-1] if watch.lists else None
        steady = before is not None and now - before <= 1.7 * LIST_EVERY_S
        listed = set()
        for row in rows:
            key = str(row.get("callsign") or row.get("icao_hex") or "").upper()
            if not key or key in listed:
                continue
            listed.add(key)
            icao24, passes_at = str(row.get("icao_hex") or "").lower(), now + float(row["eta_seconds"])
            source, confidence, km = str(row.get("source") or ""), str(row.get("confidence") or ""), row.get("closest_km")
            known = watch.rows.get(key)
            if known is None or now - known.seen_at > 3600.0 or known.passes_at < now - 1200.0:
                known = watch.rows[key] = Row(icao24, now, now, passes_at, source)
            else:
                left, moved = known.passes_at - now, passes_at - known.passes_at
                if steady and known.gone_since is None and known.seen_at == before and left > 60.0:
                    watch.count["steps"] += 1
                    if abs(moved) > JUMP_S:
                        await self._tell(watch, "time_jumped", now, callsign=key, aircraft_icao24=icao24, moved_s=round(moved), minutes_before=round(left / 60.0, 1),
                                         source=source, previous_source=known.source, confidence=confidence, predicted_closest_km=km)
                if known.gone_since is not None and left > 60.0:
                    await self._tell(watch, "vanished_and_back", now, callsign=key, aircraft_icao24=icao24, gone_s=round(now - known.gone_since),
                                     minutes_before=round(left / 60.0, 1), source=source, previous_source=known.source, moved_s=round(moved))
                known.icao24, known.seen_at, known.passes_at, known.source, known.gone_since = icao24 or known.icao24, now, passes_at, source, None
            if _ahead(passes_at - now) not in {_ahead(at - said) for said, at, *_ in known.promises}:
                known.promises.append((now, passes_at, confidence, source, km))
            state = alerts.get(icao24)
            if state is not None and state["passes_at"] > now + 30.0:
                watch.count["compared_with_alert"] += 1
                other = passes_at - state["passes_at"]
                if abs(other) > OTHER_S and "other" not in known.told:
                    known.told.add("other")
                    await self._tell(watch, "other_time_than_alert", now, callsign=key, aircraft_icao24=icao24, next60_eta_s=round(passes_at - now),
                                     alert_eta_s=round(state["passes_at"] - now), difference_s=round(other), source=source, announced=state["announced"])
        # A full list ends early. What would come after its last row has not vanished.
        ends = now + max((float(row["eta_seconds"]) for row in rows), default=0.0) - 300.0 if len(rows) >= FULL_LIST else math.inf
        for key, known in watch.rows.items():
            if key not in listed and known.gone_since is None:
                if known.passes_at < ends:
                    known.gone_since = now
                else:
                    known.seen_at = now
        watch.lists.append(now)

    # ---- what came true -----------------------------------------------------------------------
    async def judge(self, watch: Watch, known: dict[str, Any], now: float) -> None:
        for key, row in list(watch.rows.items()):
            left = []
            for said, passes_at, confidence, source, km in row.promises:
                room = max(CAME_WITHIN_S, 0.5 * (passes_at - said))
                mine = [p for p in watch.passes if (p[1] == key or (row.icao24 and p[0] == row.icao24)) and abs(p[2] - passes_at) <= room and p[3] <= 1.5 * watch.radius_km + 5.0]
                if not mine and now < passes_at + room + 60.0:
                    left.append((said, passes_at, confidence, source, km))
                    continue
                watch.count["promises"] += 1
                if mine:
                    watch.count["kept"] += 1
                    continue
                flying = next((v for i, v in watch.visitors.items() if (v.callsign == key or i == row.icao24) and v.known_since <= passes_at + 300.0 and v.at >= passes_at - 300.0), None)
                state = known.get(row.icao24) if row.icao24 else None
                elsewhere = flying is not None or state is not None
                await self._tell(watch, "flew_elsewhere" if elsewhere else "not_seen", now, callsign=key, aircraft_icao24=row.icao24, promised_at=_stamp(said),
                                 predicted_cpa_at=_stamp(passes_at), horizon_bucket=_ahead(passes_at - said), confidence=confidence, source=source, predicted_closest_km=km,
                                 observed_closest_km=round(min([flying.closest_km, *(p[3] for p in watch.passes if p[1] == key)]), 1) if flying is not None else None, left_the_list_at=_stamp(row.gone_since) if row.gone_since else None)
            row.promises = left
            if not left and now - row.seen_at > 3600.0:
                del watch.rows[key]
        for icao24, callsign, at, km in watch.passes:
            if now - at < 60.0 or (icao24, at) in watch.judged:
                continue
            watch.judged.add((icao24, at))
            before = [t for t in watch.lists if at - 600.0 <= t <= at - 60.0]
            visitor = watch.visitors.get(icao24)
            if km > watch.radius_km or len(before) < 3 or not callsign:
                continue
            watch.count["passes"] += 1
            row = watch.rows.get(callsign) or next((r for r in watch.rows.values() if r.icao24 == icao24), None)
            if row is not None and row.first_at <= at - 60.0 and row.seen_at >= at - 660.0:
                continue
            known_for = at - visitor.known_since if visitor is not None else 0.0
            if known_for >= KNOWN_BEFORE_S:
                await self._tell(watch, "missing", now, callsign=callsign, aircraft_icao24=icao24, passed_at=_stamp(at), observed_closest_km=round(km, 1),
                                 known_before_s=round(known_for), last_on_list_at=_stamp(row.seen_at) if row is not None else None)
            else:
                watch.count["passes_known_too_late"] += 1
        while watch.passes and now - watch.passes[0][2] > FORGET_S:
            watch.judged.discard((watch.passes[0][0], watch.passes[0][2]))
            watch.passes.popleft()

    async def report(self, now: float) -> None:
        for watch in self.watches.values():
            if watch.count:
                await self.write({"kind": "next60_audit", "captured_at": datetime.fromtimestamp(now, timezone.utc), "release_version": VERSION, "user_id": watch.user_id,
                                  "alert_radius_km": watch.radius_km, "lists": sum(t > now - REPORT_EVERY_S for t in watch.lists), "counts": dict(watch.count)})
                watch.count.clear()

    def choose(self, people: list[tuple[str, dict[str, Any]]], now: float) -> None:
        """Keep the places that are watched, and fill up. A place that moved starts again."""
        spot = lambda p: (p["id"], p["latitude"], p["longitude"], p["radius_km"])
        wanted = {user_id: profile for user_id, profile in people}
        for user_id in [u for u, watch in self.watches.items() if u not in wanted or spot(wanted[u]) != spot(watch.profile)]:
            del self.watches[user_id]
        for user_id, profile in people:
            if user_id in self.watches:
                self.watches[user_id].profile = profile
            elif len(self.watches) < MOST_PLACES:
                self.watches[user_id] = Watch(user_id, profile, now)


# ---- in the running server ----------------------------------------------------------------------
async def _people() -> list[tuple[str, dict[str, Any]]]:
    from app.v7.db import v7_db

    rows = await v7_db.afetch_all(
        "SELECT p.* FROM user_profiles p JOIN users u ON u.id = p.user_id WHERE p.is_active = 1 AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL ORDER BY u.created_at LIMIT ?",
        (MOST_PLACES,),
    )
    # Every aircraft, whatever the person chose: what a filter hides is not missing.
    everything = {"filter_json": '{"selected_categories":["All Aircraft"]}', "min_alt_ft": None, "max_alt_ft": None, "min_elevation_deg": None}
    return [(str(row["user_id"]), {**row, **everything}) for row in rows]


def _alerts_of(user_id: str, now: float) -> dict[str, dict[str, Any]]:
    from app.v7.live_bridge import v7_synthetic_user_id
    from app.worker import v36

    person = v36._people.get(v7_synthetic_user_id(user_id))
    return {} if person is None else {
        icao24: {"passes_at": stake.passes_at, "announced": stake.announced} for icao24, stake in list(person.stakes.items()) if now - stake.seen_at <= 20.0
    }


async def run(audit: Audit | None = None) -> None:
    from app.v7.user_routes import upcoming_for
    from app.worker.v36 import sky

    audit = audit or Audit()
    await asyncio.sleep(90.0)  # after a start the picture is not complete yet
    list_at = report_at = time.monotonic()
    report_at += REPORT_EVERY_S
    while True:
        await asyncio.sleep(LOOK_EVERY_S)
        if extras_paused():
            audit.watches.clear()  # with holes in it the comparison would find mistakes that are none
            continue
        now = time.time()
        audit.look(sky.known, now)
        if time.monotonic() >= list_at:
            list_at = time.monotonic() + LIST_EVERY_S - LOOK_EVERY_S / 2.0
            audit.choose(await _people(), now)
            for watch in list(audit.watches.values()):
                answer = None
                try:
                    answer = await upcoming_for(watch.user_id, watch.profile, datetime.now(timezone.utc))
                except Exception as error:  # the page would say that there is no list right now
                    watch.count["no_list"] += 1
                    logger.info("next60_audit_no_list error=%s", type(error).__name__)
                if answer is not None and not answer["incomplete"]:
                    at = time.time()
                    await audit.read(watch, answer["rows"], _alerts_of(watch.user_id, at), at)
                await audit.judge(watch, sky.known, time.time())
        if time.monotonic() >= report_at:
            report_at += REPORT_EVERY_S
            await audit.report(time.time())
