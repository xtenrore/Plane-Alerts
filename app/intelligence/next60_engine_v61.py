"""The Next 60 forecast: what will pass one place within the hour. Everything it uses is free.

1. The sky right now: where earlier aircraft went that were once where this one is (``traffic_flow``), a straight line
   where nobody knows, and aircraft that are about to leave a nearby airport.
2. Earlier days: flights that usually pass at this time, each with the chance that it really comes today
   (``next60_passes``, ``next60_likelihood``).
3. The route archive: curved ways to a runway, and the usual flights of a place where little has been recorded.

A forecast is worked out for a place, once for everybody who looks at it. What somebody wants to see is chosen
afterwards, by the same filter their alerts use. For people without an account nothing is used that only exists
because a user lives somewhere: they get the live picture of ``next60_public_sky`` and the archive.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
import logging
import math
import sqlite3
import statistics
import time
from types import SimpleNamespace
from typing import Any

from app.aircraft.filtering import CompiledAircraftFilter, compile_filter
from app.aircraft.operators import operator_from_aircraft
from app.aircraft.providers import PAGES
from app.config import settings
from app.database import get_db
from app.route_oracle.models import Next60AircraftInput
from app.worker.geo import haversine
from .airport_repository import airport_repository
from .flight_positions import flight_positions
from .next60_clock import LocalClock
from .next60_desk import Desk, NotNow
from .next60_likelihood import (
    DAY_S,
    MIN_LINE_PROBABILITY,
    PassHistory,
    confidence_label,
    learned_confidence_label,
    straight_track_probability,
)
from .next60_passes import (
    LATELY_S,
    LOOKBACK_DAYS,
    Pass,
    TrackPasses,
    corridor_km,
    merged,
    pass_db_path,
    passed_lately,
    passes_from_book,
    receivers_worked,
    route_db_path,
    wind_at,
)
from .next60_public_sky import SmallShare, public_picture, tile_of
from .route_history import normalize_flight_key, route_history_service
from .route_oracle_client_v68 import route_oracle_client
from .route_point_index import CELL_DEG, COLUMNS, STRIDE, route_point_index
from .traffic_flow import MIN_EVIDENCE, MIN_TRACKS, SPEED_EXPONENT, Continuation, continuations, weighted_median
from .trajectory import bearing_deg

logger = logging.getLogger(__name__)

HOUR_S = 3600.0
HALF_LIFE_DAYS = 7.0
REGIONAL_ADSB_CACHE_TTL_S = 45.0
MIN_TRAFFIC_PROBABILITY = 0.50  # list a flight when at least half of its forerunners came here
MAX_TRAFFIC_MISS = 0.20  # and drop it from the timetable rows when almost none did
SAME_SERVICE_S = 5400.0  # an earlier pass within this of the usual time was the same service
ROWS = 60

_SOON_S = 180.0  # closer than this the alerts know better
_JUST_PASSED_S = 3600.0  # an aircraft that was here less than this ago is on its way elsewhere
_LANDED_KM = 12.0
_KNOTS_TO_KM_S = 0.000514444
_WAYS_KEPT_S = 60.0
_FLOW_BUDGET_S = 0.4  # processor time one forecast may spend on it; the nearest aircraft go first, the rest next time
_KNOWN_TRAFFIC = 20
_WAYS_FROM_PASSES = 1500
_ABOUT_NOW_S = -5.1 * HOUR_S, 3.5 * HOUR_S  # the rest of the day says nothing about the next hour
_ARCHIVE_AIRCRAFT = 60
_NEW_ROUTES = 6
_ROUTE_WAIT_S = 1.2
_SAID_BEFORE_S, _SAID_BEFORE_PLACES = 180.0, 500  # how long an earlier answer of the archive stands in for a missing one
_ANSWER_WAIT_S = 2.5
_REMEMBERED_S, _REMEMBERED_PLACES = 200.0, 500  # how long the list before this one still counts
_UNSURE_S, _TURNED_BACK_KM = 600.0, 15.0  # and how long when the aircraft is there but does something unusual
_STILL_COMING = 0.35  # a flight that is already listed stays until fewer of its forerunners than this came here
_SETTLES_IN = 0.13  # part of the time left within which a new estimate replaces the old one
EVERYTHING = {"selected_categories": ["All Aircraft"]}

_adsb_cache: dict[tuple[float, float], tuple[float, list[Any]]] = {}
_members = Desk("next60", at_once=2, in_line=40, fresh_s=55.0, usable_s=180.0)
_places = Desk("next60-places", at_once=2, in_line=60, fresh_s=300.0, usable_s=900.0)
_share = SmallShare()
_route_lookups: dict[str, asyncio.Task[Any]] = {}
_said_before: dict[Place, tuple[float, list[Any], list[Any]]] = {}  # the archive's last answer for a place, and when
_listed: dict[tuple[Place, bool], tuple[float, dict[str, _Listed]]] = {}  # the list before this one, and when it was made
_ways_on: dict[str, tuple[float, float, list[Continuation]]] = {}  # by aircraft: when, its heading, and how earlier flights went on from there


@dataclass(frozen=True, slots=True)
class Place:
    latitude: float
    longitude: float
    radius_km: float

    @property
    def outer_km(self) -> float:
        """Flights that come this close are looked at, because an estimate can be a little off."""
        return self.radius_km + max(2.5, self.radius_km * 0.25)

    def distance_km(self, other: Any) -> float:
        return haversine(self.latitude, self.longitude, float(other.latitude), float(other.longitude))

    def off_course_deg(self, other: Any) -> float | None:
        """How far its heading is from pointing here."""
        heading = getattr(other, "heading", None)
        if heading is None:
            return None
        return _angle(float(heading), bearing_deg(float(other.latitude), float(other.longitude), self.latitude, self.longitude))


@dataclass(frozen=True, slots=True)
class Flow:
    """What became of the earlier flights that were once where an aircraft is now."""

    probability: float
    tracks: int
    eta_s: float
    closest_km: float


@dataclass(slots=True)
class Habits:
    """What earlier days say about one place."""

    history: PassHistory
    clock: LocalClock
    tracks: TrackPasses
    usual: list[dict[str, Any]] = field(default_factory=list)
    ways_in: set[tuple[int, int, int]] = field(default_factory=set)


@dataclass(slots=True)
class _Sight:
    """What the live picture says about one place."""

    coming: list[dict[str, Any]] = field(default_factory=list)
    staying_away: set[str] = field(default_factory=set)
    unclear: list[Any] = field(default_factory=list)  # for the archive, the first to arrive first
    leaving: list[tuple[Any, Any, bool]] = field(default_factory=list)  # aircraft, airport, still on the ground


# ---- small helpers ----------------------------------------------------------------------------


def _angle(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _speed_kt(ac: Any) -> float:
    return float(getattr(ac, "ground_speed", None) or getattr(ac, "ground_speed_kts", None) or 0.0)


def _height_m(ac: Any) -> float | None:
    altitude = getattr(ac, "altitude", None)
    return float(altitude) if altitude is not None else None


def _climb_mps(ac: Any) -> float | None:
    rate = getattr(ac, "vertical_rate_mps", None)
    return float(rate) if rate is not None else None


def aircraft_kind(ac: Any) -> str:
    kind = str(getattr(ac, "aircraft_type", "") or "").upper().strip()
    return "" if kind == "UNKNOWN" else kind


def _flight(ac: Any) -> str:
    return normalize_flight_key(getattr(ac, "callsign", ""))


def _season_began(at: float) -> float:
    """When the present timetable season began: they change on the last Sundays of March and October."""

    def last_sunday(year: int, month: int) -> float:
        last = date(year, month, 31)
        day = last - timedelta(days=(last.weekday() + 1) % 7)
        return datetime(day.year, day.month, day.day, 1, 0, tzinfo=timezone.utc).timestamp()

    year = datetime.fromtimestamp(at, timezone.utc).year
    return max(began for y in (year - 1, year) for month in (3, 10) if (began := last_sunday(y, month)) <= at)


def _row(now: datetime, eta_s: float, before_s: float, after_s: float, **fields: Any) -> dict[str, Any]:
    at = now + timedelta(seconds=eta_s)
    return {
        "predicted_cpa_at": at, "window_start": at - timedelta(seconds=before_s), "window_end": at + timedelta(seconds=after_s),
        "prediction_horizon_s": round(eta_s, 1), **fields,
    }


def _moved(doc: dict[str, Any], now: datetime, eta_s: float, half_window_s: float | None = None) -> dict[str, Any]:
    """The same row at another time."""
    before, after = doc["predicted_cpa_at"] - doc["window_start"], doc["window_end"] - doc["predicted_cpa_at"]
    if half_window_s is not None:
        before = after = timedelta(seconds=half_window_s)
    at = now + timedelta(seconds=eta_s)
    return {**doc, "predicted_cpa_at": at, "window_start": at - before, "window_end": at + after, "prediction_horizon_s": round(eta_s, 1)}


# ---- earlier days -----------------------------------------------------------------------------


def usual_flights(history: PassHistory, *, radius_km: float, wind: str = "CALM", horizon_s: float = HOUR_S) -> list[dict[str, Any]]:
    """Flights that usually pass within the horizon and probably come today."""
    now = datetime.fromtimestamp(history.now, timezone.utc)
    season_began = _season_began(history.now)

    def weight(day: int, p: Pass) -> float:
        # Seven days count half, so that new timetables and routes are picked up quickly.
        w = 0.5 ** (day / HALF_LIFE_DAYS) * (1.5 if p.at >= season_began else 0.45) * (1.35 if day % 7 == 0 else 1.0)
        return w if "CALM" in (wind, p.wind) else w * (1.75 if p.wind == wind else 0.55)

    out: list[dict[str, Any]] = []
    for callsign, days in history.of.items():
        seen = [(offset, day, p) for day, rows in days.items() for offset, p in rows if -SAME_SERVICE_S <= offset <= horizon_s + SAME_SERVICE_S]
        if len(seen) < 2:
            continue
        usual_s = weighted_median([(offset, weight(day, p)) for offset, day, p in seen])
        seen = [row for row in seen if abs(row[0] - usual_s) <= SAME_SERVICE_S]
        distinct = len({day for _, day, _ in seen})
        if distinct < 2 or not 0.0 <= usual_s <= horizon_s:
            continue  # one sighting is not a schedule
        usual_km = statistics.median(p.km for _, _, p in seen)
        off = [abs(offset - usual_s) for offset, _, _ in seen]
        spread_s = statistics.median(off) if len(off) >= 3 else max(off)
        if usual_km > radius_km or (spread_s > 2700.0 and distinct < 3):
            continue
        likelihood = history.likelihood(callsign, usual_s)
        if not likelihood.worth_showing:
            continue
        heights = [p.altitude_m for _, _, p in seen if p.altitude_m is not None]
        leads = [p.lead_s for _, _, p in seen if p.lead_s is not None]
        detail = f"Usual time · passed on {likelihood.days_passed} of {likelihood.days_covered} recorded days"
        if wind != "CALM" and any(p.wind == wind for _, _, p in seen):
            detail += f" · {wind}-wind corridor"
        half_window_s = max(600.0, min(1800.0, spread_s + 300.0))
        out.append(_row(
            now, usual_s, half_window_s, half_window_s,
            callsign=callsign, aircraft_type=_usual_kind(p for _, _, p in seen), predicted_closest_km=round(usual_km, 2),
            historical_days=distinct, historical_time_spread_s=round(spread_s, 1),
            confidence=learned_confidence_label(likelihood.probability), pass_probability=round(likelihood.probability, 2),
            source="seasonal_pattern", source_detail=detail, usual_altitude_m=statistics.median(heights) if heights else None,
            usual_lead_s=statistics.median(leads) if leads else 0.0,
            usual_times=[(history.now + offset, weight(day, p)) for offset, day, p in seen],
        ))
    return out


def _usual_kind(passes: Iterable[Pass]) -> str:
    """The type that came last. A flight number keeps its type more often than not, but never its aircraft."""
    latest = max((p for p in passes if p.aircraft_type), key=lambda p: p.at, default=None)
    return latest.aircraft_type if latest is not None else ""


def _state(latitude: float, longitude: float, heading: float) -> tuple[int, int, int]:
    """Roughly where something is and which way it goes: a quarter of a degree and one of eight directions."""
    return math.floor(latitude * 4.0), math.floor(((longitude + 180.0) % 360.0) * 4.0), int(((heading + 22.5) % 360.0) // 45.0)


def _ways_in(found: list[tuple[Pass, Any, int]], radius_km: float) -> set[tuple[int, int, int]]:
    """Where earlier flights were in the hour before they passed here."""
    ways, step = set(), 2 * STRIDE
    latest = sorted((row for row in found if row[0].km <= radius_km), key=lambda row: row[0].at, reverse=True)
    for p, track, a in latest[:_WAYS_FROM_PASSES]:
        q = track.points
        while a >= step and p.at - q[a - step] <= HOUR_S and 0.0 < q[a] - q[a - step] <= 900.0:
            d_lon = ((q[a + 2] - q[a - step + 2] + 540.0) % 360.0 - 180.0) * math.cos(math.radians(q[a + 1]))
            ways.add(_state(q[a + 1], q[a + 2], math.degrees(math.atan2(d_lon, q[a + 1] - q[a - step + 1]))))
            a -= step
    return ways


def _leads_here(ways: set[tuple[int, int, int]], ac: Any) -> bool:
    row, column, sector = _state(float(ac.latitude), float(ac.longitude), float(ac.heading))
    near = (-1, 0, 1)
    return any((row + r, (column + c) % 1440, (sector + s) % 8) in ways for r in near for c in near for s in near)


def _traffic_is_known_at(ac: Any) -> bool:
    cell = math.floor(float(ac.latitude) / CELL_DEG), math.floor(float(ac.longitude) / CELL_DEG) % COLUMNS
    return len(route_point_index.recorded_flow()[1].get(cell, ())) >= _KNOWN_TRAFFIC


def _refresh_tracks() -> None:
    try:
        if route_db_path().is_file():
            route_point_index.refresh(route_db_path())
    except (sqlite3.Error, OSError):  # those in memory still make a forecast
        logger.warning("next60_routes_unreadable", exc_info=True)


def _learn(place: Place, now: datetime, before: Habits | None = None) -> Habits:
    """Work out what is usual at a place. Runs in a worker thread."""
    at, reach_km = now.timestamp(), corridor_km(place.radius_km)
    since = at - LOOKBACK_DAYS * DAY_S
    _refresh_tracks()
    tracks = before.tracks if before is not None else TrackPasses(place.latitude, place.longitude, reach_km)
    tracks.look(since, at)
    try:
        book = passes_from_book(place.latitude, place.longitude, reach_km, at)
        feed = receivers_worked(place.latitude, place.longitude, at)
    except (sqlite3.Error, OSError):
        logger.warning("next60_passes_unreadable", exc_info=True)
        book, feed = [], False
    clock = LocalClock(place.latitude, place.longitude, at, LOOKBACK_DAYS)
    found = tracks.passes(since, at, hours=(_ABOUT_NOW_S[0] - HOUR_S, _ABOUT_NOW_S[1] + HOUR_S))  # the clocks may have changed by an hour

    def about_now(p: Pass) -> bool:
        return _ABOUT_NOW_S[0] <= (p.at + clock.shift(p.at) - at + DAY_S / 2.0) % DAY_S - DAY_S / 2.0 <= _ABOUT_NOW_S[1]

    found = [row for row in found if about_now(row[0])]
    passes = merged((p for p in book if about_now(p)), (p for p, _, _ in found))
    history = PassHistory(passes, now=now, radius_km=place.radius_km, clock=clock, receivers_worked=feed)
    usual = usual_flights(history, radius_km=place.radius_km, wind=wind_at(place.latitude, place.longitude), horizon_s=HOUR_S + _places.fresh_s)
    return Habits(history, clock, tracks, usual, _ways_in(found, place.radius_km))


async def usual_flights_at(latitude: float, longitude: float, radius_km: float, now: datetime) -> list[dict[str, Any]]:
    """Flights that usually pass a place within the hour, for when nothing else is known."""
    place = Place(latitude, longitude, radius_km)
    habits = await _habits_of(place, now)
    gone = await asyncio.to_thread(_passed_lately, place, habits, now)
    return settle_times([doc for doc in habits.usual if doc["callsign"] not in gone], {}, now=now, clock=habits.clock, radar_works=False)


async def _habits_of(place: Place, now: datetime) -> Habits:
    key = (str(pass_db_path()), place)
    before = _places.last(key)
    habits = await _places.get(key, lambda: asyncio.to_thread(_learn, place, now, before))
    if not -60.0 <= now.timestamp() - habits.history.now <= _places.usable_s:  # the clock was set
        habits = await asyncio.to_thread(_learn, place, now)
    return habits


def settle_times(
    docs: list[dict[str, Any]], archive: dict[str, list[dict[str, Any]]], *, now: datetime, clock: LocalClock, radar_works: bool = True
) -> list[dict[str, Any]]:
    """Set the usual time from up to four weeks of earlier passes, given that the flight is not here yet.

    Times that can no longer happen, because the flight would be on the radar by now, do not count.
    Checked on 249 passes: the typical error went from 9.7 to 6.6 minutes. Most of what is left is how
    much these flights vary from day to day (about 6 minutes).
    """
    out: list[dict[str, Any]] = []
    for doc in docs:
        usual_at = doc["predicted_cpa_at"].timestamp()
        earliest = now.timestamp() + (float(doc.get("usual_lead_s") or 0.0) if radar_works else 0.0)
        times = []
        for item in archive.get(str(doc.get("callsign") or ""), []):
            at = float(item["at"]) + clock.shift(float(item["at"]))
            days = max(1, round((usual_at - at) / DAY_S))
            if abs(at + days * DAY_S - usual_at) <= SAME_SERVICE_S:
                times.append((at + days * DAY_S, 0.5 ** (days / HALF_LIFE_DAYS)))
        if len(times) < 3:
            times = doc.get("usual_times") or []
        half_window_s = None
        at = max(usual_at, earliest)
        if len(times) >= 3:
            possible = [(moment, weight) for moment, weight in times if moment >= earliest]
            at = weighted_median(possible) if possible else earliest
            half_window_s = max(300.0, min(1800.0, 2.0 * weighted_median([(abs(moment - at), weight) for moment, weight in possible or times])))
        eta_s = at - now.timestamp()
        if 0.0 < eta_s <= HOUR_S:
            out.append(_moved(doc, now, eta_s, half_window_s))
    return out


# ---- the live picture -------------------------------------------------------------------------


async def _regional_live_aircraft(lat: float, lon: float, radius_km: float) -> list[Any] | None:
    """What is flying around a place now, or None when nobody could tell. The picture of the alert loop costs nothing."""
    del radius_km
    from app.worker.monitor import get_provider_manager
    from app.worker.sky import moved_forward

    cell, tile = (round(lat * 4) / 4, round(lon * 4) / 4), tile_of(lat, lon)
    clock = time.monotonic()
    known = next((entry for key in (cell, tile) if (entry := _adsb_cache.get(key)) and entry[0] > clock), None)
    if known is None:
        manager = get_provider_manager()
        shared = getattr(manager, "shared_picture", None)
        # Somebody at the edge of an area still gets what is known within twelve minutes of flight.
        aircraft = next((found for nm in (180, 90) if (found := shared(lat, lon, nm)) is not None), None) if shared is not None else None
        key = cell
        if aircraft is None:
            # The source only learns which grid cell somebody looks at, and everybody in it shares the answer.
            key = tile
            try:
                priority = await _share.priority(PAGES)
                found, answers = await asyncio.wait_for(
                    manager.query_providers(latitude=tile[0], longitude=tile[1], radius_nm=250, priority=priority), timeout=3.5
                )
            except Exception as exc:
                logger.warning("next60_no_live_picture error=%s", type(exc).__name__)
                return None
            if not found and not answers:
                return None
            aircraft = found
        known = _adsb_cache[key] = (clock + REGIONAL_ADSB_CACHE_TTL_S, list(aircraft))
        for old in [key for key, entry in list(_adsb_cache.items()) if entry[0] < clock + REGIONAL_ADSB_CACHE_TTL_S - 120.0]:
            _adsb_cache.pop(old, None)
    if known[0] - clock > REGIONAL_ADSB_CACHE_TTL_S - 5.0:
        return list(known[1])
    now = time.time()
    return await asyncio.to_thread(lambda: [moved_forward(ac, now) for ac in known[1]])


def recent_live_aircraft(max_age_s: float = 120.0) -> list[Any]:
    """Aircraft from the regional cache no older than ``max_age_s``, newest region first."""
    oldest_expiry = time.monotonic() + REGIONAL_ADSB_CACHE_TTL_S - max_age_s
    out: list[Any] = []
    seen: set[str] = set()
    for expires_at, aircraft in sorted(_adsb_cache.values(), key=lambda entry: entry[0], reverse=True):
        if expires_at < oldest_expiry:
            break
        for ac in aircraft or []:
            icao = str(getattr(ac, "icao24", "") or "").strip().lower()
            if icao and icao not in seen:
                seen.add(icao)
                out.append(ac)
    return out


def aircraft_known_around(latitude: float, longitude: float) -> list[Any]:
    """Aircraft around a place as far as somebody has looked there in the last two minutes. Asks nobody."""
    oldest_expiry = time.monotonic() + REGIONAL_ADSB_CACHE_TTL_S - 120.0
    entries = [_adsb_cache.get(key) for key in ((round(latitude * 4) / 4, round(longitude * 4) / 4), tile_of(latitude, longitude))]
    return max((entry for entry in entries if entry and entry[0] >= oldest_expiry), key=lambda entry: entry[0], default=(0.0, []))[1]


def _ways_from(ac: Any, now: float, until: float) -> list[Continuation]:
    """Earlier flights that were once where this aircraft is. The same for everybody who looks at it, so it is looked up once a minute."""
    name, heading = str(getattr(ac, "icao24", "") or _flight(ac)), float(ac.heading)
    made_at, headed, ways = _ways_on.get(name, (-math.inf, 0.0, []))
    if not 0.0 <= now - made_at <= _WAYS_KEPT_S or _angle(headed, heading) > 10.0:
        if time.thread_time() >= until:
            return []
        ways = continuations(
            latitude=float(ac.latitude), longitude=float(ac.longitude), heading_deg=heading, speed_kts=_speed_kt(ac), altitude_m=_height_m(ac),
            now=now, callsign=_flight(ac),
        )
        for old in [key for key, entry in list(_ways_on.items()) if now - entry[0] > _WAYS_KEPT_S] if len(_ways_on) > 1024 else ():
            _ways_on.pop(old, None)
        _ways_on[name] = now, heading, ways
    return ways


def _flow(place: Place, habits: Habits, ac: Any, now: float, until: float) -> Flow | None:
    """How many of the earlier flights that were here came by, and when."""
    came: list[tuple[float, float, float]] = []  # seconds, distance, weight
    stayed_away, others = 0.0, 0
    ways = _ways_from(ac, now, until)
    looked_at = _ways_on[str(getattr(ac, "icao24", "") or _flight(ac))][0] if ways else now
    for c in ways:
        p, a = c.track.points, c.stretch * STRIDE
        then = p[a] + c.fraction * (p[a + STRIDE] - p[a])
        passed = habits.tracks.first_after(c.track, then)
        if passed is not None and passed[1] <= place.radius_km:
            seconds = (passed[0] - then) * (c.speed_kts / max(_speed_kt(ac), 60.0)) ** SPEED_EXPONENT
            if seconds <= HOUR_S:
                came.append((seconds, passed[1], c.weight))
                continue
        if p[-STRIDE] < now - 240.0 or p[-STRIDE] - then >= HOUR_S:  # otherwise it is still under way
            stayed_away, others = stayed_away + c.weight, others + 1
    evidence = stayed_away + sum(weight for _, _, weight in came)
    if evidence < MIN_EVIDENCE or len(came) + others < MIN_TRACKS:
        return None
    if not came:
        return Flow(0.0, others, math.inf, math.inf)
    return Flow(
        1.0 - stayed_away / evidence, len(came) + others,
        weighted_median([(seconds, weight) for seconds, _, weight in came]) - (now - looked_at), weighted_median([(km, weight) for _, km, weight in came]),
    )


def _airport_below(ac: Any, airports: Iterable[Any]) -> tuple[Any, bool] | None:
    """The airport an aircraft stands on or is just climbing away from. Arrivals on their final approach do not count."""
    speed, height, climb = _speed_kt(ac), _height_m(ac), _climb_mps(ac)
    for airport in airports:
        km = haversine(airport.latitude_deg, airport.longitude_deg, float(ac.latitude), float(ac.longitude))
        ground = float(airport.elevation_m or 0.0)
        if km <= 6.5 and speed <= 60.0 and (climb is None or climb > -1.0) and (height is None or height <= ground + 150.0):
            return airport, True
        if km <= 22.0 and speed >= 110.0 and climb is not None and climb >= 1.5 and height is not None and ground + 150.0 < height <= ground + 3200.0:
            return airport, False
    return None


def _came_out_of(history: PassHistory, callsign: str, airport: Any) -> bool | None:
    """Whether this flight usually passes on its way out of the airport (True) or into it (False)."""
    votes = 0
    for rows in history.of.get(callsign, {}).values():
        for _, p in rows:
            if p.course is not None:
                away = _angle(p.course, bearing_deg(p.latitude, p.longitude, airport.latitude_deg, airport.longitude_deg)) > 90.0
                votes += 1 if away else -1
    return None if votes == 0 else votes > 0


def _departure(place: Place, now: datetime, ac: Any, airport: Any, on_ground: bool, km: float, **fields: Any) -> dict[str, Any] | None:
    speed, distance = _speed_kt(ac), place.distance_km(ac)
    eta_s = (540.0 if speed < 8.0 else 300.0) + distance / 0.19 if on_ground else distance / max(0.16, speed * _KNOTS_TO_KM_S)
    eta_s = max(eta_s, fields.pop("not_before_s", 0.0))
    if not _SOON_S <= eta_s <= HOUR_S:
        return None
    goal = fields.pop("goal", "")
    detail = f"Departing {airport.iata_code or airport.gps_code or airport.ident}" + (f" → {goal}" if goal else "")
    return _row(now, eta_s, 300.0, 360.0, **{
        "callsign": _flight(ac), "aircraft": ac, "predicted_closest_km": round(km, 2), "confidence": "Low", "stage": "departing", "source": "departure",
        "source_detail": detail + (" (taxi/ground)" if on_ground else " (initial climb)"), **fields,
    })


def _known_departure(place: Place, habits: Habits, now: datetime, ac: Any, airport: Any, on_ground: bool) -> dict[str, Any] | None:
    """A flight that has left from here past this place on earlier days."""
    callsign = _flight(ac)
    passes = [(offset, p) for rows in habits.history.of.get(callsign, {}).values() for offset, p in rows]
    km = statistics.median(p.km for _, p in passes)
    usual_s = min((offset for offset, _ in passes if offset > -SAME_SERVICE_S), default=0.0) if len(passes) < 3 else statistics.median(offset for offset, _ in passes)
    # One that stands at the gate is not leaving now but at its usual time.
    doc = _departure(place, now, ac, airport, on_ground, km, not_before_s=usual_s if on_ground and _speed_kt(ac) < 3.0 else 0.0)
    if doc is None or km > place.outer_km:
        return None
    likelihood = habits.history.likelihood(callsign, doc["prediction_horizon_s"])
    doc.update(confidence=learned_confidence_label(likelihood.probability), pass_probability=round(likelihood.probability, 2))
    return doc if likelihood.worth_showing else None


def _straight_ahead(place: Place, habits: Habits | None, now: datetime, ac: Any) -> dict[str, Any] | None:
    """An aircraft that passes here if it keeps its present direction."""
    distance, off_course, speed = place.distance_km(ac), place.off_course_deg(ac), _speed_kt(ac)
    if not 35.0 <= distance <= 380.0 or speed < 160.0 or off_course is None or off_course >= 45.0:
        return None
    aside_km, along_km = distance * math.sin(math.radians(off_course)), distance * math.cos(math.radians(off_course))
    if aside_km > max(place.outer_km, 35.0) or along_km <= 15.0:
        return None
    eta_s = along_km / max(0.12, speed * _KNOTS_TO_KM_S) - max(0.0, float(getattr(ac, "position_age_s", 0.0) or 0.0))
    chance = straight_track_probability(
        cross_track_km=aside_km, along_track_km=along_km, radius_km=place.radius_km, altitude_m=_height_m(ac), vertical_rate_mps=_climb_mps(ac)
    )
    passes = [p.km for rows in habits.history.of.get(_flight(ac), {}).values() for _, p in rows] if habits is not None else []
    if passes:
        learned = habits.history.likelihood(_flight(ac), eta_s)  # type: ignore[union-attr]
        if learned.worth_showing:
            # Earlier passes say how close this flight usually comes once its track agrees.
            aside_km = statistics.median(passes) if learned.probability > chance else aside_km
            chance = 1.0 - (1.0 - chance) * (1.0 - learned.probability)
    if not _SOON_S <= eta_s <= HOUR_S or chance < MIN_LINE_PROBABILITY or aside_km > place.radius_km:
        return None
    return _row(
        now, eta_s, 240.0, 240.0, callsign=_flight(ac) or str(getattr(ac, "icao24", "")).upper(), aircraft=ac, predicted_closest_km=round(aside_km, 2),
        confidence=confidence_label(chance), pass_probability=round(chance, 2), stage="inbound", source="arrival",
        source_detail=f"Inbound regional track ({distance:.0f} km out)",
    )


def _look(
    place: Place, habits: Habits | None, aircraft: list[Any], gone: dict[str, Pass], now: datetime, listed: Iterable[str] = (),
) -> _Sight:
    """Go through the live picture, the first to arrive first. Runs in a worker thread."""
    sight, at, until = _Sight(), now.timestamp(), time.thread_time() + _FLOW_BUDGET_S
    airports = airport_repository.nearby_runway_airports(place.latitude, place.longitude, max_distance_km=95.0, limit=8) if habits is not None else ()
    usual = {doc["callsign"] for doc in habits.usual} if habits is not None else set()

    def arrival_s(ac: Any) -> float:
        return place.distance_km(ac) / (max(110.0, _speed_kt(ac)) * _KNOTS_TO_KM_S)

    for ac in sorted((ac for ac in aircraft if getattr(ac, "has_position", False)), key=arrival_s):
        callsign, distance, off_course = _flight(ac), place.distance_km(ac), place.off_course_deg(ac)
        been_here = gone.get(callsign)
        if been_here is not None and been_here.km <= place.radius_km and at - been_here.at < _JUST_PASSED_S:
            continue
        flying = _speed_kt(ac) >= 110.0 and off_course is not None
        points_here = off_course is not None and off_course < 45.0 and distance * math.sin(math.radians(off_course)) <= place.outer_km
        expected = habits is not None and flying and (points_here or callsign in usual or _leads_here(habits.ways_in, ac))
        if expected and distance > place.radius_km and arrival_s(ac) <= HOUR_S + 600.0:
            flow = _flow(place, habits, ac, at, until)  # type: ignore[arg-type]
            if flow is not None and flow.probability <= MAX_TRAFFIC_MISS:
                sight.staying_away.add(callsign)
                continue
            if flow is not None and flow.probability >= (_STILL_COMING if callsign and callsign in listed else MIN_TRAFFIC_PROBABILITY):
                eta_s = flow.eta_s - max(0.0, float(getattr(ac, "position_age_s", 0.0) or 0.0))
                if _SOON_S <= eta_s <= HOUR_S:
                    margin_s = max(120.0, 0.2 * eta_s)
                    sight.coming.append(_row(
                        now, eta_s, margin_s, margin_s, callsign=callsign or str(getattr(ac, "icao24", "")).upper(), aircraft=ac,
                        predicted_closest_km=round(flow.closest_km, 2), confidence=confidence_label(flow.probability),
                        pass_probability=round(flow.probability, 2), stage="inbound", source="arrival",
                        source_detail=f"In the air, {distance:.0f} km out · on the way {flow.tracks} earlier flights took",
                    ))
                continue
        below = _airport_below(ac, airports) if callsign else None
        if below is not None:
            airport, on_ground = below
            left = _came_out_of(habits.history, callsign, airport)  # type: ignore[union-attr]
            if on_ground and left is False:
                sight.staying_away.add(callsign)  # it usually passes on its way in, and it has landed
                continue
            if not on_ground and off_course is not None and off_course > 90.0:
                continue  # climbing out in the other direction
            doc = _known_departure(place, habits, now, ac, airport, on_ground) if callsign in habits.history.of else None  # type: ignore[union-attr, arg-type]
            if doc is not None:
                sight.coming.append(doc)
            elif callsign not in habits.history.of:  # type: ignore[union-attr]
                sight.leaving.append((ac, airport, on_ground))
            if on_ground:
                continue
        doc = _straight_ahead(place, habits, now, ac)
        if doc is not None and not any(row["callsign"] == doc["callsign"] for row in sight.coming):
            sight.coming.append(doc)
        # An aircraft well under way in another direction is not coming, and neither is one where the traffic is known and never leads here.
        if (
            callsign and 15.0 <= distance <= 420.0 and (off_course is None or distance <= 60.0 or off_course <= 75.0)
            and (habits is None or expected or not flying or not _traffic_is_known_at(ac))
        ):
            sight.unclear.append(ac)
    return sight


# ---- questions to others ----------------------------------------------------------------------


async def _within(question: Any, seconds: float, otherwise: Any) -> Any:
    """An answer that takes longer is not waited for, but it still arrives and is remembered for the next forecast."""
    task = asyncio.ensure_future(question)
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if not done:
        task.add_done_callback(_note_failure)
        return otherwise
    if _note_failure(task):
        return otherwise
    return task.result()


def _note_failure(task: asyncio.Future[Any]) -> bool:
    if task.cancelled():
        return True
    if task.exception() is not None:
        logger.warning("next60_question_failed", exc_info=task.exception())
        return True
    return False


def _ask_for_route(ac: Any) -> asyncio.Task[Any]:
    callsign = _flight(ac)
    task = _route_lookups.get(callsign)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = _route_lookups[callsign] = asyncio.create_task(route_history_service.resolve_route(ac), name="next60-route")
        task.add_done_callback(lambda _: _route_lookups.pop(callsign, None))
    return task


def _passes_by(place: Place, airport: Any, goal: Any) -> float | None:
    """How far from here the direct way from the airport to that destination leads, or None when it leads elsewhere."""
    way_km = haversine(airport.latitude_deg, airport.longitude_deg, goal.latitude, goal.longitude)
    here_km = haversine(airport.latitude_deg, airport.longitude_deg, place.latitude, place.longitude)
    turn = math.radians(
        bearing_deg(airport.latitude_deg, airport.longitude_deg, place.latitude, place.longitude)
        - bearing_deg(airport.latitude_deg, airport.longitude_deg, goal.latitude, goal.longitude)
    )
    aside = math.asin(max(-1.0, min(1.0, math.sin(here_km / 6371.0) * math.sin(turn)))) * 6371.0
    along = math.atan2(math.sin(here_km / 6371.0) * math.cos(turn), math.cos(here_km / 6371.0)) * 6371.0
    return abs(aside) if 2.0 <= along <= way_km and abs(aside) <= place.outer_km else None


async def _departures(place: Place, leaving: list[tuple[Any, Any, bool]], now: datetime) -> list[dict[str, Any]]:
    """Aircraft that are about to leave, or have just left, for a destination on the other side of this place."""
    asked, new = [], 0
    for ac, airport, on_ground in leaving:
        if route_history_service.cached_route(_flight(ac)) is None:
            new += 1
            if new > _NEW_ROUTES:
                continue
        asked.append((_ask_for_route(ac), ac, airport, on_ground))
    if asked:
        await asyncio.wait({task for task, *_ in asked}, timeout=_ROUTE_WAIT_S)
    out = []
    for task, ac, airport, on_ground in asked:
        route = task.result() if task.done() and not _note_failure(task) else None
        goal = route.destination if route is not None else None
        if goal is None or goal.latitude is None or goal.longitude is None:
            continue
        if haversine(airport.latitude_deg, airport.longitude_deg, goal.latitude, goal.longitude) <= _LANDED_KM:
            continue  # it has just arrived
        km = _passes_by(place, airport, goal)
        doc = _departure(place, now, ac, airport, on_ground, km, goal=goal.iata or goal.icao or "") if km is not None else None
        if doc is not None:
            out.append(doc)
    return out


def _archive_input(ac: Any) -> Next60AircraftInput:
    height, climb, speed = _height_m(ac), _climb_mps(ac), _speed_kt(ac)
    return Next60AircraftInput(
        callsign=_flight(ac), icao24=str(getattr(ac, "icao24", "") or "").lower(), aircraft_type=aircraft_kind(ac),
        latitude=float(ac.latitude), longitude=float(ac.longitude), altitude_ft=height * 3.28084 if height is not None else None,
        ground_speed_kt=speed if speed > 0.0 else None, track_deg=getattr(ac, "heading", None),
        vertical_rate_fpm=climb * 196.850394 if climb is not None else None, on_ground=speed <= 45.0,
    )


async def _ask_archive(place: Place, unclear: list[Any], now: datetime, *, usual_too: bool) -> tuple[list[Any], list[Any]]:
    """What the archive says. When it gives no answer in time, what it said just before still holds.

    No answer is not the same as "nothing is coming": without this the whole list was empty for a minute and then back.
    """
    if not unclear and not usual_too:
        return [], []
    answer = await _within(
        route_oracle_client.project_next60(
            user_lat=place.latitude, user_lon=place.longitude, alert_radius_km=place.radius_km, now_utc=now.timestamp(),
            aircraft_list=[_archive_input(ac) for ac in unclear[:_ARCHIVE_AIRCRAFT]], include_corridor_cadence=usual_too, timeout_s=_ANSWER_WAIT_S,
        ),
        _ANSWER_WAIT_S + 0.3, None,
    )
    if answer is not None and (answer[0] or answer[1]):
        _said_before.pop(place, None)
        while len(_said_before) >= _SAID_BEFORE_PLACES:
            _said_before.pop(next(iter(_said_before)))
        _said_before[place] = (now.timestamp(), answer[0], answer[1])
        return answer
    before = _said_before.get(place)
    age_s = now.timestamp() - before[0] if before is not None else math.inf
    if before is None or not 0.0 <= age_s <= _SAID_BEFORE_S:
        return answer or ([], [])
    there = {_flight(ac) for ac in unclear}
    return (
        [replace(p, projected_eta_s=p.projected_eta_s - age_s) for p in before[1] if p.callsign in there],
        [replace(c, expected_eta_s=c.expected_eta_s - age_s) for c in before[2] if c.expected_eta_s > age_s] if usual_too else [],
    )


def _use_projections(sight: _Sight, projections: list[Any], now: datetime) -> None:
    """Add what the archive says about aircraft on a curved way in, and drop those it sees turning off."""
    turning = {p.callsign for p in projections if p.suppressed_by_turn}
    sight.staying_away |= turning
    sight.coming = [doc for doc in sight.coming if doc["callsign"] not in turning]
    coming, aircraft = {doc["callsign"]: doc for doc in sight.coming}, {_flight(ac): ac for ac in sight.unclear}
    for p in projections:
        if not p.will_cross_radius or p.suppressed_by_turn:
            continue
        doc = coming.get(p.callsign)
        if doc is not None:
            doc.update(_moved(doc, now, 0.65 * doc["prediction_horizon_s"] + 0.35 * p.projected_eta_s, 240.0))
            doc["predicted_closest_km"] = round(min(doc["predicted_closest_km"], p.projected_cpa_km), 2)
            doc["confidence"] = "High" if p.hit_probability >= 0.75 else doc["confidence"]
            doc["source_detail"] = f"{doc['source_detail']} · {p.detail}"
        elif _SOON_S <= p.projected_eta_s <= HOUR_S and p.hit_probability >= 0.55:
            sight.coming.append(_row(
                now, p.projected_eta_s, 240.0, 300.0, callsign=p.callsign, aircraft=aircraft.get(p.callsign), aircraft_icao24=p.icao24,
                aircraft_type=p.aircraft_type, predicted_closest_km=round(p.projected_cpa_km, 2), pass_probability=round(p.hit_probability, 2),
                confidence="High" if p.hit_probability >= 0.80 else "Medium", stage="inbound", source="route_oracle", source_detail=p.detail,
            ))


def _archive_usual(cadence: Any, habits: Habits | None, now: datetime) -> dict[str, Any]:
    known = habits.history.of.get(cadence.callsign, {}) if habits is not None else {}
    return _row(
        now, cadence.expected_eta_s, 360.0, 360.0, callsign=cadence.callsign, aircraft_type=_usual_kind(p for rows in known.values() for _, p in rows),
        predicted_closest_km=round(cadence.expected_cpa_km, 2), confidence="Medium" if cadence.sample_count >= 4 else "Low",
        stage="scheduled", source="route_oracle_cadence", source_detail=cadence.detail,
    )


def _where_it_is_now(place: Place, doc: dict[str, Any], ac: Any, now: datetime) -> dict[str, Any] | None:
    """A usual flight that is in the air gets the time it needs from there, and is dropped when it goes elsewhere."""
    speed, off_course = _speed_kt(ac), place.off_course_deg(ac)
    if speed < 110.0:
        eta_s = (doc["predicted_cpa_at"] - now).total_seconds()  # it stands at an airport and leaves at its usual time
        return {**_moved(doc, now, eta_s), "aircraft": ac} if 0.0 < eta_s <= HOUR_S else None
    if off_course is not None and off_course > 90.0:
        return None
    distance = place.distance_km(ac)
    # A little is added because everybody slows down on the way in.
    eta_s = 60.0 + max(0.0, distance - float(doc.get("predicted_closest_km") or 0.0)) / (speed * _KNOTS_TO_KM_S)
    if eta_s > HOUR_S:
        return None
    detail = f"In the air, {distance:.0f} km away · {doc.get('source_detail') or 'usual flight'}"
    return {**_moved(doc, now, eta_s, max(180.0, 0.12 * eta_s)), "aircraft": ac, "source_detail": detail}


@dataclass(frozen=True, slots=True)
class _Listed:
    """A row of the list before this one."""

    doc: dict[str, Any]
    known_at: float  # when this was last said by more than the list before
    away_km: float = 0.0  # how far away the aircraft was then

    @property
    def passes_at(self) -> float:
        return self.doc["predicted_cpa_at"].timestamp()

    @property
    def from_where(self) -> int:
        """0: the usual time. 1: the aircraft is in the air. 2: its present way leads here."""
        return 0 if self.doc.get("aircraft") is None else 2 if self.doc.get("stage") == "inbound" else 1


def _listed_before(place: Place, public: bool, now: datetime) -> dict[str, _Listed]:
    at, rows = _listed.get((place, public), (-math.inf, {}))
    return rows if 0.0 <= now.timestamp() - at <= _REMEMBERED_S else {}


def _steadied(
    place: Place, public: bool, rows: dict[str, dict[str, Any]], now: datetime, *, here: dict[str, Any], not_coming: set[str],
) -> dict[str, dict[str, Any]]:
    """Join this forecast with the one before.

    Earlier flights went on from here on a short and on a long way in. Which of them the middle one took changes with
    every few kilometres, so the time went back and forth by ten minutes although nothing had happened. Every estimate
    is one more measurement of the same moment: far away it counts little, and close by it counts at once.

    In a turn an aircraft is where hardly any other flight was, and sometimes nobody receives it for a minute. Neither
    means that it is not coming any more, so what was known holds until something else is known.
    """
    at = now.timestamp()
    made_at, _ = _listed.get((place, public), (at, {}))
    before, kept = _listed_before(place, public, now), {}
    for name, doc in rows.items():
        ac = doc.get("aircraft")
        was, new = before.get(name), _Listed(doc, at, place.distance_km(ac) if ac is not None else 0.0)
        if was is not None and was.passes_at > at and new.from_where == was.from_where:
            share = 1.0 - math.exp(-(at - made_at) / max(1.0, _SETTLES_IN * float(doc["prediction_horizon_s"])))
            new = replace(new, doc=_moved(doc, now, was.passes_at - at + share * (float(doc["prediction_horizon_s"]) - (was.passes_at - at))))
        kept[name] = new
    for name, was in before.items():
        if was.from_where == 0 or was.passes_at <= at + _SOON_S or name in not_coming or (name in kept and kept[name].from_where >= was.from_where):
            continue
        ac = here.get(name)
        holds_s = _REMEMBERED_S if ac is None else _UNSURE_S
        if at - was.known_at <= holds_s and (ac is None or place.distance_km(ac) <= was.away_km + _TURNED_BACK_KM):
            doc = _moved(was.doc, now, was.passes_at - at)
            kept[name] = _Listed(doc if ac is None else {**doc, "aircraft": ac}, was.known_at, was.away_km)
    _listed.pop((place, public), None)
    while len(_listed) >= _REMEMBERED_PLACES:
        _listed.pop(next(iter(_listed)))
    _listed[place, public] = at, kept
    return {name: row.doc for name, row in kept.items()}


# ---- the forecast -----------------------------------------------------------------------------


async def _forecast(place: Place, now: datetime, *, public: bool) -> list[dict[str, Any]]:
    """Everything that is expected at one place, whatever anybody wants to see."""
    habits: Habits | None = None
    gone: dict[str, Pass] = {}
    if public:
        aircraft = await public_picture(place.latitude, place.longitude, 330.0)
    else:
        aircraft, habits = await asyncio.gather(
            _regional_live_aircraft(place.latitude, place.longitude, place.radius_km), _habits_of(place, now)
        )
        gone = await asyncio.to_thread(_passed_lately, place, habits, now)
    sight = await asyncio.to_thread(_look, place, habits, aircraft or [], gone, now, _listed_before(place, public, now))
    # A flight that has passed is not expected a second time on the same part of the day.
    usual = {doc["callsign"]: doc for doc in habits.usual if doc["callsign"] not in gone} if habits is not None else {}
    (projections, cadences), departing = await asyncio.gather(
        _ask_archive(place, sight.unclear, now, usual_too=len(usual) < 6), _departures(place, sight.leaving, now)
    )
    _use_projections(sight, projections, now)
    sight.coming.extend(departing)
    for cadence in cadences:
        if cadence.callsign not in usual and cadence.callsign not in gone:
            usual[cadence.callsign] = _archive_usual(cadence, habits, now)
    expected = {callsign: doc for callsign, doc in usual.items() if callsign not in sight.staying_away}
    here = {_flight(ac): ac for ac in sorted(aircraft or [], key=_speed_kt) if getattr(ac, "has_position", False)}
    elsewhere = [callsign for callsign in expected if callsign not in here]
    far, archive = await asyncio.gather(
        _within(flight_positions.of(elsewhere), _ANSWER_WAIT_S, {}) if elsewhere and not public else _nowhere(),
        _within(
            route_oracle_client.passes_near(
                elsewhere, user_lat=place.latitude, user_lon=place.longitude, radius_km=corridor_km(place.radius_km), now_utc=now.timestamp()
            ), _ANSWER_WAIT_S, {},
        ) if elsewhere else _nowhere(),
    )
    clock = habits.clock if habits is not None else LocalClock(place.latitude, place.longitude, now.timestamp(), LOOKBACK_DAYS)
    unseen = [expected[callsign] for callsign in elsewhere if callsign not in far]
    rows = {doc["callsign"]: doc for doc in settle_times(unseen, archive, now=now, clock=clock, radar_works=aircraft is not None)}
    for callsign, doc in expected.items():
        ac = here.get(callsign) or far.get(callsign)
        found = _where_it_is_now(place, doc, ac, now) if ac is not None else None
        if found is not None:
            rows[callsign] = found
    rows.update((doc["callsign"], doc) for doc in sight.coming)  # what an aircraft does now says more than what it usually does
    if aircraft is None and not rows:
        raise NotNow("There is no live flight data right now.", 20.0)
    rows = _steadied(place, public, rows, now, here=here, not_coming=sight.staying_away | gone.keys())
    return sorted((_with_aircraft(doc) for doc in rows.values()), key=lambda doc: doc["predicted_cpa_at"])


async def _nowhere() -> dict[str, Any]:
    return {}


def _passed_lately(place: Place, habits: Habits, now: datetime) -> dict[str, Pass]:
    _refresh_tracks()
    habits.tracks.look(now.timestamp() - LOOKBACK_DAYS * DAY_S, now.timestamp())
    try:
        return passed_lately(place.latitude, place.longitude, corridor_km(place.radius_km), habits.tracks, now.timestamp())
    except (sqlite3.Error, OSError):
        logger.warning("next60_passes_unreadable", exc_info=True)
        return {p.callsign: p for p, _, _ in habits.tracks.passes(now.timestamp() - LATELY_S, now.timestamp())}


def _with_aircraft(doc: dict[str, Any]) -> dict[str, Any]:
    """Complete a row with what the aircraft itself reports. Until it is in the air, nobody knows which one it will be."""
    ac = doc.get("aircraft")
    if ac is None:
        return {"aircraft_icao24": "", "aircraft_type": "", **doc}
    return {
        **doc, "aircraft_icao24": str(getattr(ac, "icao24", "") or "").lower() or doc.get("aircraft_icao24", ""),
        "aircraft_type": aircraft_kind(ac) or doc.get("aircraft_type", ""),
    }


async def build_next60_engine_docs_for_location(
    *, ulat: float, ulon: float, radius: float, prefs: dict[str, Any] | None, now: datetime, public: bool = False
) -> list[dict[str, Any]]:
    """The forecast for a place. With ``prefs`` only the rows somebody wants to see, without them all of them."""
    docs = await _forecast(Place(float(ulat), float(ulon), float(radius)), now, public=public)
    return docs if prefs is None else choose(docs, prefs)


# ---- what somebody wants to see ---------------------------------------------------------------

_KNOWN_AT_THE_PASS = ("min_altitude_ft", "max_altitude_ft", "min_speed_kt", "max_speed_kt")


def _known_in_advance(prefs: dict[str, Any]) -> dict[str, Any]:
    """The choice without rules about height and speed at the pass."""
    rules = dict(prefs.get("filter_rules") or {})
    predicates = rules.get("custom_predicates") or prefs.get("custom_predicates") or []
    rules["custom_predicates"] = [
        p for p in predicates if isinstance(p, dict) and all(p.get(name) in (None, "") for name in _KNOWN_AT_THE_PASS)
    ]
    return {**prefs, "filter_rules": rules, "custom_predicates": []}


def _is_wanted(doc: dict[str, Any], wanted: CompiledAircraftFilter) -> bool:
    ac = doc.get("aircraft")
    look = SimpleNamespace(
        aircraft_type=doc.get("aircraft_type"), callsign=doc.get("callsign"), icao24=doc.get("aircraft_icao24"),
        operator=getattr(ac, "operator", ""), registration=getattr(ac, "registration", ""), built_year=getattr(ac, "built_year", None),
        altitude=doc.get("usual_altitude_m"), ground_speed=None,
    )
    decision = wanted.evaluate(look, math.inf)
    if decision.reason == "altitude_missing":  # how high it will be is not known yet, so that is no reason to leave it out
        rule = wanted.resolved_rule(str(look.aircraft_type or "UNKNOWN"), operator_from_aircraft(look))
        look.altitude = (rule.min_altitude_ft + 1.0 if rule.min_altitude_ft is not None else (rule.max_altitude_ft or 0.0) - 1.0) / 3.280839895
        decision = wanted.evaluate(look, math.inf)
    try:
        return decision.matched and float(doc.get("predicted_closest_km") or 0.0) <= decision.radius_km
    except (TypeError, ValueError):
        return decision.matched


def choose(docs: list[dict[str, Any]], prefs: dict[str, Any], *, limit: int = ROWS) -> list[dict[str, Any]]:
    """The rows somebody wants to see, by the same filter their alerts use."""
    wanted = compile_filter(_known_in_advance(prefs or EVERYTHING))
    return [doc for doc in docs if _is_wanted(doc, wanted)][:limit]


async def member_forecast(*, latitude: float, longitude: float, radius_km: float, prefs: dict[str, Any]) -> list[dict[str, Any]]:
    """The forecast for somebody with an account. Raises ``NotNow`` when the server is full or nobody has flight data."""
    place = Place(round(float(latitude), 5), round(float(longitude), 5), float(radius_km))
    docs = await _members.get(place, lambda: build_next60_engine_docs_for_location(
        ulat=place.latitude, ulon=place.longitude, radius=place.radius_km, prefs=None, now=datetime.now(timezone.utc)
    ))
    return await asyncio.to_thread(choose, docs, prefs)


async def build_next60_engine_docs(user_id: int, now: datetime) -> list[dict[str, Any]]:
    """The forecast for somebody who uses the Telegram bot."""
    del now
    db = get_db()
    loc = await db["locations"].find_one({"user_id": int(user_id)}, {"latitude": 1, "longitude": 1, "radius_km": 1, "_id": 0})
    if not loc or loc.get("latitude") is None or loc.get("longitude") is None:
        return []
    return await member_forecast(
        latitude=float(loc["latitude"]), longitude=float(loc["longitude"]), radius_km=float(loc.get("radius_km") or settings.default_radius_km),
        prefs=await db["preferences"].find_one({"user_id": int(user_id)}) or {},
    )
