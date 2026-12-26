"""The alert round: every five seconds, with the newest reports that are there.

The round never waits for the network. ``lookout`` keeps asking the sources in the background; the round
hands each new report to the people it may concern, and matches those people, each one guarded by itself
and nobody waiting for anybody else. Work is only done for people with news, and only for aircraft that
could reach them in time, so many users stay cheap.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import math
import time
from typing import Any

from app.aircraft.filtering import CompiledAircraftFilter, filter_of
from app.config import settings
from app.database import system_status_col, users_col
from app.observability_v50 import _provider_status_safe
from app.operational_volume_v561 import route_db_path
from app.storage_metrics_v48 import storage_metrics
from app.storage_runtime_v48 import storage_runtime
from app.version import COMMIT, VERSION
from app.worker import monitor, timing
from app.worker.lookout import Lookout, Wanted, flights_wanted
from app.worker.notification_telemetry import snapshot as notification_telemetry_snapshot
from app.worker.optional_work import enrichment
from app.worker.scale_v53 import build_user_spatial_index, partition_aircraft_by_user
from app.worker.sky import Sky, flat_km, moved_forward

logger = logging.getLogger(__name__)

# The first alert goes out five minutes before the pass. An aircraft that needs longer than this just to
# reach the alert radius cannot be announced yet, so it is not worth a calculation.
IN_TIME_S = 360.0
CLOSE_KM = 50.0
JITTER_S = 0.25  # a round that starts a few milliseconds early must not cost anybody five seconds
SERVE_BUDGET_S = 3.0  # what is left after this waits for the next round, longest waiting first
GIVE_UP_S = 120.0  # matching that still hangs after this is ended, or this person would never be looked at again
PATIENCE_S = 0.5  # how long one round waits in total for people whose matching hangs on something
CALM_LOAD = 0.3  # below this share of processor time nothing is spread out
AT_ONCE = 8
HANDED_OUT_AT_ONCE = 1000

NOT_NOW, MAY_COME, COMING, HERE = range(4)
Needs = dict[str, tuple[set[str], set[str]]]  # per area the aircraft that are close to somebody, and those that could come

sky = Sky()
lookout = Lookout(sky)
timing.report("pictures", lambda: lookout.snapshot())


@dataclass(slots=True)
class Stake:
    """An aircraft that is being confirmed for somebody, or already announced to them."""

    announced: bool
    radius_km: float
    passes_at: float
    seen_at: float


@dataclass(slots=True)
class Person:
    """What the round remembers about one user between rounds."""

    new: bool = True
    pending: set[str] = field(default_factory=set)
    waiting_since: float | None = None
    stakes: dict[str, Stake] = field(default_factory=dict)
    looked_at: dict[str, float] = field(default_factory=dict)
    coming: dict[str, tuple[float, float]] = field(default_factory=dict)  # seen at, inside the radius at
    scoped: dict[float, dict[str, Any]] = field(default_factory=dict)
    scoped_for: tuple[Any, Any] = (None, None)
    task: asyncio.Task | None = None
    task_since: float = 0.0


_people: dict[int, Person] = {}
_last_user_processed_mono: dict[int, float] = {}
_load = 0.0


# ---- settings the administrator can give a user -----------------------------------------------------
def _control(user: dict[str, Any]) -> dict[str, Any]:
    raw = user.get("admin_control") or {}
    try:
        delay_s = float(raw.get("delay_seconds", settings.poll_interval_seconds))
    except (TypeError, ValueError):
        delay_s = float(settings.poll_interval_seconds)
    return {
        "priority_enabled": bool(raw.get("priority_enabled", False)),
        "delay_seconds": max(5.0, min(120.0, delay_s)),
        "notifications_enabled": bool(raw.get("notifications_enabled", True)),
    }


def _is_due(user: dict[str, Any], now_mono: float) -> bool:
    previous = _last_user_processed_mono.get(int(user["user_id"]))
    if previous is None:
        return True
    delay_s = float(_control(user)["delay_seconds"])
    return now_mono - previous >= delay_s - min(JITTER_S, delay_s * 0.05)


async def _attach_admin_controls(users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not users:
        return users
    controls: dict[int, dict[str, Any]] = {}
    cursor = users_col().find({"user_id": {"$in": [int(user["user_id"]) for user in users]}}, {"user_id": 1, "admin_controls": 1})
    async for doc in cursor:
        controls[int(doc["user_id"])] = doc.get("admin_controls") or {}
    for user in users:
        user["admin_control"] = controls.get(int(user["user_id"]), {})
    return users


# ---- which aircraft matter to whom ------------------------------------------------------------------
def how_near(ac: Any, age_s: float, latitude: float, longitude: float, radius_km: float) -> tuple[int, float, bool]:
    """A quick look before the real prediction: can this aircraft matter to this place by now?

    Returns how much, in how many seconds it can be inside the radius at the earliest, and whether it is on its way there.
    """
    east, north = flat_km(ac.latitude, ac.longitude, latitude, longitude)
    speed = (ac.velocity or 0.0) / 1000.0
    to_go = math.hypot(east, north) - radius_km - speed * age_s
    if speed < 0.02 or ac.heading is None:
        return (HERE if to_go <= 3.0 else MAY_COME if to_go <= 20.0 else NOT_NOW), max(0.0, to_go / 0.1), False
    soon = max(0.0, to_go / speed)
    course = math.radians(ac.heading)
    along = -(east * math.sin(course) + north * math.cos(course))
    aside = abs(east * math.cos(course) - north * math.sin(course))
    # High up aircraft fly straight on. Lower down they still turn, towards a runway or on course after take-off.
    steady = ac.altitude is not None and ac.altitude > 6000.0 and abs(ac.turn_rate or 0.0) < 0.5
    on_its_way = along > 0.0 and aside <= radius_km + (3.0 + 0.06 * along if steady else 5.0 + 0.1 * along)
    if to_go <= 3.0:
        return HERE, soon, on_its_way
    if soon > IN_TIME_S:
        return NOT_NOW, soon, on_its_way
    if on_its_way:
        return COMING, soon, True
    if steady:
        return NOT_NOW, soon, False
    return (MAY_COME if along > -10.0 or to_go < 25.0 else NOT_NOW), soon, False


def _worth_it(person: Person, icao24: str, nearness: int, soon_s: float, for_telegram: bool, now: float) -> bool:
    """On a busy server far aircraft are looked at less often than there are reports. What counts right now never waits."""
    stake = person.stakes.get(icao24)
    if _load < CALM_LOAD or (stake is not None and not stake.announced) or (stake is None and nearness == HERE):
        return True
    if stake is not None:
        gap = 0.0 if for_telegram or stake.passes_at - time.time() < 45.0 else 14.0
    else:
        gap = 14.0 if nearness == MAY_COME else 9.0 if soon_s > 60.0 else 0.0
    gap *= 1.0 + 3.0 * (_load - CALM_LOAD)
    return now - person.looked_at.get(icao24, -math.inf) >= gap - JITTER_S


async def _hand_out(users: list[dict[str, Any]], now: float) -> None:
    """Give every new report to the people it may concern."""
    here = {int(user["user_id"]) for user in users}
    for uid in _people.keys() - here:
        person = _people.pop(uid)
        _last_user_processed_mono.pop(uid, None)
        if person.task is not None:
            person.task.cancel()
    new = [user for user in users if int(user["user_id"]) not in _people]
    rounds = [(users, sky.take_news(), lookout.index)]
    if new:
        _people.update((int(user["user_id"]), Person()) for user in new)
        rounds.append((new, [known.aircraft for known in sky.known.values()], build_user_spatial_index(new)))
    for some, aircraft, index in rounds:
        for first in range(0, len(aircraft), HANDED_OUT_AT_ONCE):
            by_user, _ = partition_aircraft_by_user(some, aircraft[first:first + HANDED_OUT_AT_ONCE], index)
            if some is new:
                sky.start_tracks({ac.icao24 for near in by_user.values() for ac in near})
            for uid, near in by_user.items():
                if near:
                    person = _people[uid]
                    person.pending.update(ac.icao24 for ac in near)
                    person.waiting_since = person.waiting_since or now
            await asyncio.sleep(0)


def _choose(
    user: dict[str, Any], person: Person, compiled: CompiledAircraftFilter, needs: Needs, now: float
) -> dict[float, list[Any]]:
    """The aircraft worth a prediction for this user, grouped by the radius their rules give them."""
    uid, location, wall = int(user["user_id"]), user["location"], time.time()
    latitude, longitude = float(location["latitude"]), float(location["longitude"])
    base = float(location.get("radius_km", settings.default_radius_km))
    widest = compiled.widest_radius_km(base)
    close, could_come = needs.setdefault(lookout.area_of(uid) or "", (set(), set()))
    chosen: dict[float, list[Any]] = {}
    for icao24 in person.pending:
        known = sky.known.get(icao24)
        if known is None:
            continue
        age_s, stake = wall - known.reported_at, person.stakes.get(icao24)
        nearness, soon_s, on_its_way = how_near(known.aircraft, age_s, latitude, longitude, widest)
        person.coming.pop(icao24, None)
        if nearness == NOT_NOW and stake is None:
            continue
        ac = moved_forward(known.aircraft, wall)
        decision = compiled.evaluate(ac, base)
        if not decision.matched and (stake is None or not stake.announced):
            continue  # but an alert that is out is followed to its end, whatever the filter says by now
        radius = decision.radius_km if decision.matched else stake.radius_km
        if nearness != NOT_NOW:
            could_come.add(icao24)
            if soon_s * (ac.velocity or 0.0) <= CLOSE_KM * 1000.0:
                close.add(icao24)
        if on_its_way:
            person.coming[icao24] = wall, wall + soon_s
        if _worth_it(person, icao24, nearness, soon_s, uid > 0, now):
            person.looked_at[icao24] = now
            chosen.setdefault(round(float(radius), 4), []).append(ac)
    return chosen


def _scoped(user: dict[str, Any], person: Person, compiled: CompiledAircraftFilter, radius_km: float) -> dict[str, Any]:
    """The user as the matcher should see them: the selection is made, so everything handed over is wanted."""
    if person.scoped_for[0] is not compiled or person.scoped_for[1] != user["location"]:
        person.scoped, person.scoped_for = {}, (compiled, dict(user["location"]))
    scoped = person.scoped.get(radius_km)
    if scoped is None:
        preferences = {**(user.get("preferences") or {}), "selected_categories": ["All Aircraft"], "disabled_types": [], "custom_aircraft": []}
        scoped = person.scoped[radius_km] = {**user, "location": {**user["location"], "radius_km": radius_km}, "preferences": preferences}
    return scoped


# ---- matching, side by side -------------------------------------------------------------------------
async def _match(user: dict[str, Any], person: Person, needs: Needs, now: float) -> int:
    uid, compiled = int(user["user_id"]), filter_of(user)
    if compiled.empty_selection:
        person.pending.clear()
        return 0
    if person.new:
        person.new = False  # after a restart the alerts that went out before it are still running
        for icao24, doc in storage_runtime.approach_states(uid, person.pending).items():
            _note_state(person, icao24, doc, float(user["location"].get("radius_km", settings.default_radius_km)))
    chosen = _choose(user, person, compiled, needs, now)
    person.pending.clear()
    person.waiting_since = None
    alerts = 0
    for radius_km, aircraft in chosen.items():
        by_source: dict[str, list[Any]] = {}
        for ac in aircraft:
            by_source.setdefault(ac.source or "unknown", []).append(ac)
        for first in range(0, len(aircraft), AT_ONCE):
            if first:
                await asyncio.sleep(0)  # under a busy sky one user can need longer than anybody else may wait
            alerts += await monitor._match_user_aircraft(_scoped(user, person, compiled, radius_km), aircraft[first:first + AT_ONCE], by_source)
        states = storage_runtime.approach_states(uid, {ac.icao24 for ac in aircraft})
        for ac in aircraft:
            _note_state(person, ac.icao24, states.get(ac.icao24), radius_km)
    return alerts


def _note_state(person: Person, icao24: str, state: dict[str, Any] | None, radius_km: float) -> None:
    announced = bool(state and state.get("active"))
    if not announced and not (state and int(state.get("initial_confirmation_count") or 0) > 0):
        person.stakes.pop(icao24, None)
        return
    wall = time.time()
    person.stakes[icao24] = Stake(announced, radius_km, wall + float(state.get("time_to_cpa_s") or 0.0), wall)


async def _serve(users: list[dict[str, Any]], needs: Needs) -> tuple[int, int]:
    """Match everybody who has news. Returns how many were served and how many alerts that made."""
    ends, patience, served, alerts = time.monotonic() + SERVE_BUDGET_S, PATIENCE_S, 0, 0
    for user in users:
        if time.monotonic() >= ends:
            break  # the rest has been waiting longest next time and comes first then
        uid = int(user["user_id"])
        person = _people[uid]
        now = time.monotonic()
        _last_user_processed_mono[uid] = person.task_since = now
        # A task of their own, so that one who hangs is left behind and is not started twice.
        person.task = asyncio.create_task(_match(user, person, needs, now), name=f"match-{uid}")
        done, _ = await asyncio.wait({person.task}, timeout=max(0.0, patience))
        served += 1
        if not done:
            patience -= time.monotonic() - now
            person.task.add_done_callback(lambda task, uid=uid: _finished(task, uid))
            continue
        alerts += _finished(person.task, uid)
    return served, alerts


def _finished(task: asyncio.Task, uid: int) -> int:
    person = _people.get(uid)
    if person is not None and person.task is task:
        person.task = None
    if task.cancelled():
        return 0
    if task.exception() is not None:
        logger.error("match_failed user=%s", uid, exc_info=task.exception())
        return 0
    return task.result()


def _rank(user: dict[str, Any]) -> tuple[int, float]:
    """Who goes first: priority users, then whoever is about to get an alert, then whoever has waited longest."""
    person = _people[int(user["user_id"])]
    confirming = any(not stake.announced for stake in person.stakes.values())
    return (0 if _control(user)["priority_enabled"] else 1 if confirming else 2), person.waiting_since or 0.0


def _wanted_flights(wall: float) -> dict[str, list[Wanted]]:
    """The flights whose position people are waiting for, and how badly."""
    rows = []
    for uid, person in _people.items():
        area = lookout.area_of(uid)
        for icao24, stake in list(person.stakes.items()):
            if wall - stake.seen_at > 120.0:
                del person.stakes[icao24]
                continue
            left = stake.passes_at - wall
            if not stake.announced:
                every, weight = (5.0, 2.5) if left <= 340.0 else (min(30.0, left - 332.0), 1.0)
            elif uid > 0:  # a Telegram message counts down in place
                every, weight = 10.0, 0.8
            else:
                every, weight = (12.0 if left < 60.0 else 25.0), 0.5
            rows.append((area, icao24, every, weight))
        for icao24, (seen_at, inside_at) in list(person.coming.items()):
            if wall - seen_at > 120.0:
                del person.coming[icao24]
            elif icao24 not in person.stakes:
                # Inside the radius it is announced at once, so a report from just then is worth most.
                inside_in = inside_at - wall
                rows.append((area, icao24, max(5.0, min(15.0, inside_in)), 0.8 if inside_in > 5.0 else 2.0))
    wanted = []
    for area, icao24, every, weight in rows:
        known = sky.known.get(icao24)
        if area is not None and known is not None:
            wanted.append((area, Wanted(icao24, str(known.aircraft.callsign or "").strip().upper(), every, weight)))
    return flights_wanted(wanted)


def _learn_from_traffic() -> None:
    """Forecasts follow the tracks of earlier traffic, so those have to be loaded. Without them the alerts still work."""
    try:
        monitor.live_flow.keep_fresh(route_db_path())
    except Exception:
        logger.exception("recorded_traffic_unavailable")


# ---- the round --------------------------------------------------------------------------------------
async def _monitor_cycle_v36() -> None:
    global _load
    start, clock = time.time(), time.monotonic()
    users = await _attach_admin_controls(await monitor._get_active_users())
    areas = lookout.watch(users)
    users = lookout.users
    lookout.ensure_running()
    fresh_areas, questions = lookout.since_last_round()
    alerts = served = 0
    if users:
        _learn_from_traffic()
        await _hand_out(users, clock)
        listening = [user for user in users if _control(user)["notifications_enabled"]]
        due = [user for user in listening if (p := _people[int(user["user_id"])]).pending and p.task is None and _is_due(user, clock)]
        stuck = sum(person.task is not None for person in _people.values())
        for person in _people.values():
            if person.task is not None and clock - person.task_since > GIVE_UP_S:
                person.task.cancel()
        if stuck:
            logger.warning("round_goes_on_without users=%d reason=their_last_matching_still_runs", stuck)
        needs: Needs = {}
        busy = time.thread_time()
        served, alerts = await _serve(sorted(due, key=_rank), needs)
        _load = 0.7 * _load + 0.3 * min(1.0, (time.thread_time() - busy) / float(settings.poll_interval_seconds))
        unserved = {lookout.area_of(uid) for uid, person in _people.items() if person.pending}
        for key in fresh_areas - unserved:
            close, could_come = needs.get(key, (set(), set()))
            lookout.set_need(key, close=bool(close), aircraft=len(could_come))
        lookout.set_wanted(_wanted_flights(start))

    sky.prune(start)
    monitor._history.prune()
    monitor._last_cycle_time = time.time()
    monitor._last_cycle_duration = time.time() - start
    monitor._total_cycles += 1
    await monitor._record_worker_heartbeat(len(users), alerts)
    await _record_v36_metrics(
        region_count=len(areas),
        provider_queries=questions,
        cache_hits=len(areas) - len(fresh_areas),
        priority_users=sum(_control(user)["priority_enabled"] for user in users),
        deferred_users=sum(bool(person.pending) for person in _people.values()),
        notifications_paused=sum(not _control(user)["notifications_enabled"] for user in users),
    )
    logger.info(
        "v4_cycle users=%d processed=%d regions=%d fresh=%d provider_queries=%d notifications=%d load=%.2f duration_ms=%.1f",
        len(users), served, len(areas), len(fresh_areas), questions, alerts, _load, monitor._last_cycle_duration * 1000.0,
    )


async def run_monitor_cycle_v36() -> None:
    try:
        await _monitor_cycle_v36()
    except Exception:
        timing.cycle_broke_down()
        logger.exception("Plane Alerts monitor cycle failed unexpectedly")


async def close() -> None:
    """Stop asking and matching. Alerts already handed over are delivered by their own queue."""
    await lookout.close()
    tasks = [person.task for person in _people.values() if person.task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ---- what the admin pages show ----------------------------------------------------------------------
def _runtime_diagnostics_v50() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build a cheap, secret-safe in-memory payload for the existing heartbeat."""
    provider_health = [_provider_status_safe(status) for status in monitor.get_provider_manager().get_all_provider_status()]
    runtime_storage = storage_runtime.snapshot()
    storage_diag = storage_metrics.snapshot(
        write_queue_depth=int(runtime_storage["critical_write_queue_depth"]) + int(runtime_storage["status_write_queue_depth"]),
        optional_queue_depth=int(runtime_storage["optional_write_queue_depth"]),
    )
    return provider_health, {
        "timing": timing.snapshot(),
        "storage_runtime": runtime_storage,
        "storage_diagnostics": storage_diag,
        "notification_telemetry": notification_telemetry_snapshot(),
        "optional_work": {"pending": len(enrichment.pending), "dropped": enrichment.dropped, "failures": enrichment.failures},
    }


async def _record_v36_metrics(
    *,
    region_count: int,
    provider_queries: int,
    cache_hits: int,
    priority_users: int,
    deferred_users: int,
    notifications_paused: int,
) -> None:
    try:
        provider_health, runtime_metrics = _runtime_diagnostics_v50()
        await system_status_col().update_one(
            {"_id": "monitor_worker"},
            {"$set": {
                "plane_version": VERSION,
                "plane_commit": COMMIT,
                "shared_regions_last_cycle": region_count,
                "provider_queries_last_cycle": provider_queries,
                "shared_snapshot_cache_hits_last_cycle": cache_hits,
                "priority_users_last_cycle": priority_users,
                "deferred_users_last_cycle": deferred_users,
                "notifications_paused_last_cycle": notifications_paused,
                "polling_mode": "adaptive-shared-regions-priority-storage-isolated",
                "provider_health_v50": provider_health,
                "runtime_metrics_v50": runtime_metrics,
            }},
            upsert=True,
        )
    except Exception:
        logger.debug("Unable to persist v5.0 polling diagnostics", exc_info=True)
