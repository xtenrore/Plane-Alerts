"""Who flew past which place, and when: the memory behind the usual times of Next 60.

There are two books. The alert loop keeps the tracks of everything in its pictures (``route_history.sqlite3``). They
are bulky and are the first to go when space runs out. So for every place that is watched the passes themselves are
written down as well, one short line for each, and kept for four weeks (``place_passes``).

These lines are filed under the exact spot they were seen from and are read for that same spot only. Anything
coarser would tell somebody who puts a pin nearby that another person lives there, and where.
"""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, NamedTuple

from app.storage_protocol_v61 import STANDARD_PASS_RETENTION_DAYS
from .route_history import normalize_flight_key
from .route_point_index import CELL_DEG, COLUMNS, STRIDE, route_point_index

logger = logging.getLogger(__name__)

DEFAULT_ROOT = "/data/prediction_lab"
LOOKBACK_DAYS = min(28, STANDARD_PASS_RETENTION_DAYS)
REACH_KM = 40.0
SAME_PASS_S = 1800.0  # an aircraft that was here less than this ago is still on the same visit
LATELY_S = 8 * 3600.0
FEED_S = 3 * 3600.0
FEED_FLIGHTS = 3

_LEAVING_KM = 3.0  # this much farther away than at its closest, it is on its way out
_OUT_OF_SIGHT_S = 120.0
_BETWEEN_PICTURES_S = 30.0  # between two pictures an aircraft is taken to fly straight on for this long at most
_KNOTS_TO_KM_S = 0.000514444
_KM_PER_LAT, _KM_PER_LON = 110.57, 111.32
_FAR_KEPT_DAYS = 2.0  # passes too far away to be listed only show that the receivers worked
_GAP_S = 900.0
_DAY_S = 86400.0


class Pass(NamedTuple):
    """The closest approach of one flight to one place."""

    callsign: str
    at: float  # seconds since 1970
    km: float
    latitude: float
    longitude: float
    course: float | None = None
    altitude_m: float | None = None
    aircraft_type: str = ""
    wind: str = "CALM"
    lead_s: float | None = None  # how long before that it was already being received


def _root_path() -> Path:
    return Path(os.getenv("PREDICTION_LAB_ROOT", DEFAULT_ROOT).strip() or DEFAULT_ROOT)


def pass_db_path() -> Path:
    return _root_path() / "runtime" / "next60_passes.sqlite3"


def route_db_path() -> Path:
    return _root_path() / "runtime" / "route_history.sqlite3"


def spot_key(latitude: float, longitude: float) -> str:
    return f"{latitude:.4f}:{longitude:.4f}"


def wind_runway_regime(wind_dir_deg: float | None, wind_speed_kmh: float | None) -> str:
    """Bucket surface wind into runway-flow quadrants (`CALM`, `N`, `E`, `S`, `W`)."""
    if wind_dir_deg is None or wind_speed_kmh is None or float(wind_speed_kmh) < 9.0:
        return "CALM"
    return "NESW"[int(((float(wind_dir_deg) + 45.0) % 360.0) // 90.0)]


def wind_at(latitude: float, longitude: float) -> str:
    """The wind the weather service last reported for this place, if it was asked about it."""
    from .weather_visibility_v61 import _CELL_CACHE

    cell = _CELL_CACHE.get((round(latitude, 1), round(longitude, 1)))
    return wind_runway_regime(cell[1].wind_direction_deg, cell[1].wind_speed_kmh) if cell and cell[1] else "CALM"


def _east_deg(longitude: float, origin: float) -> float:
    return (longitude - origin + 540.0) % 360.0 - 180.0


# ---- writing ----------------------------------------------------------------------------------


def _open_book() -> sqlite3.Connection:
    path = pass_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS place_passes (
            place TEXT NOT NULL,
            passed_at REAL NOT NULL,
            callsign TEXT NOT NULL,
            km REAL NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            course REAL,
            altitude_m REAL,
            aircraft_type TEXT NOT NULL,
            wind TEXT NOT NULL,
            PRIMARY KEY (place, passed_at, callsign)
        ) WITHOUT ROWID
        """
    )
    return conn


def save_passes(passes: Iterable[tuple[str, Pass]], *, instead_of: Iterable[tuple[str, float, str]] = ()) -> None:
    """Write passes with the spot they were seen from, all in one transaction."""
    with closing(_open_book()) as conn, conn:
        conn.executemany("DELETE FROM place_passes WHERE place = ? AND passed_at = ? AND callsign = ?", list(instead_of))
        conn.executemany(
            "INSERT OR REPLACE INTO place_passes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (spot, p.at, p.callsign, round(p.km, 3), round(p.latitude, 4), round(p.longitude, 4), p.course, p.altitude_m, p.aircraft_type, p.wind)
                for spot, p in passes
            ],
        )


@dataclass(slots=True)
class _Visit:
    """An aircraft going by one place."""

    closest: Pass
    seen_at: float
    leaving: bool = False
    saved: Pass | None = None


class PassRecorder:
    """Watches the pictures go by and writes each pass down once, when the aircraft is on its way out."""

    def __init__(self) -> None:
        self._visits: dict[tuple[str, str], _Visit] = {}
        self._lock = threading.Lock()
        self._swept_at = 0.0
        self._tidied_at = -math.inf

    def observe(self, places: Iterable[tuple[float, float, float]], aircraft: Iterable[Any], observed_at: float) -> None:
        """Take in one picture: watched places as latitude, longitude and radius. Call it from a worker thread."""
        spots = {spot_key(latitude, longitude): (latitude, longitude, radius) for latitude, longitude, radius in places}
        flying = [(cs, ac) for ac in aircraft if (cs := normalize_flight_key(getattr(ac, "callsign", ""))) and _in_flight(ac)]
        with self._lock:
            for spot, (latitude, longitude, _) in spots.items():
                self._look_from(spot, latitude, longitude, flying, observed_at)
            self._save_finished(observed_at)
            if time.monotonic() - self._tidied_at >= _DAY_S / 24.0:
                self._tidied_at = time.monotonic()
                _tidy({spot: radius for spot, (_, _, radius) in spots.items()}, observed_at)

    def _look_from(self, spot: str, latitude: float, longitude: float, flying: list[tuple[str, Any]], observed_at: float) -> None:
        per_lon, wind = _KM_PER_LON * math.cos(math.radians(latitude)), None
        for callsign, ac in flying:
            north = (ac.latitude - latitude) * _KM_PER_LAT
            if not -REACH_KM <= north <= REACH_KM:
                continue
            east = _east_deg(ac.longitude, longitude) * per_lon
            if not -REACH_KM <= east <= REACH_KM or math.hypot(east, north) > REACH_KM:
                continue
            seen_at = float(getattr(ac, "timestamp", None) or observed_at)
            wind = wind_at(latitude, longitude) if wind is None else wind
            nearest = _nearest(callsign, ac, east, north, seen_at, latitude, longitude, per_lon, wind)
            visit = self._visits.get((spot, callsign))
            if visit is None or seen_at - visit.seen_at > SAME_PASS_S:
                self._visits[spot, callsign] = _Visit(nearest, seen_at)
                continue
            if nearest.km < visit.closest.km:
                visit.closest = nearest
            visit.seen_at = max(visit.seen_at, seen_at)
            visit.leaving = visit.closest.at < seen_at and math.hypot(east, north) >= visit.closest.km + _LEAVING_KM

    def _save_finished(self, now: float) -> None:
        finished = [
            (key, visit) for key, visit in self._visits.items()
            if visit.saved != visit.closest and (visit.leaving or now - visit.seen_at > _OUT_OF_SIGHT_S)
        ]
        if finished:
            try:
                save_passes(
                    [(spot, visit.closest) for (spot, _), visit in finished],
                    instead_of=[(spot, visit.saved.at, visit.saved.callsign) for (spot, _), visit in finished if visit.saved is not None],
                )
            except (sqlite3.Error, OSError) as exc:  # they stay here and are tried again with the next picture
                logger.warning("next60_passes_waiting count=%d error=%s", len(finished), exc)
            else:
                for _, visit in finished:
                    visit.saved = visit.closest
        if now - self._swept_at >= 60.0:
            self._swept_at = now
            for key, visit in list(self._visits.items()):
                if now - visit.seen_at > (SAME_PASS_S if visit.saved == visit.closest else _DAY_S):
                    del self._visits[key]


def _in_flight(ac: Any) -> bool:
    if getattr(ac, "latitude", None) is None or getattr(ac, "longitude", None) is None or getattr(ac, "on_ground", None) is True:
        return False
    speed = getattr(ac, "ground_speed", None)
    return speed is None or float(speed) >= 40.0


def _nearest(
    callsign: str, ac: Any, east: float, north: float, seen_at: float, latitude: float, longitude: float, per_lon: float, wind: str
) -> Pass:
    """How close it comes between this picture and its neighbours, in a straight line."""
    heading, speed = getattr(ac, "heading", None), float(getattr(ac, "ground_speed", None) or 0.0) * _KNOTS_TO_KM_S
    seconds = 0.0
    if heading is not None and speed > 0.0:
        v_east, v_north = speed * math.sin(math.radians(heading)), speed * math.cos(math.radians(heading))
        seconds = max(-_BETWEEN_PICTURES_S, min(_BETWEEN_PICTURES_S, -(east * v_east + north * v_north) / (speed * speed)))
        east, north = east + v_east * seconds, north + v_north * seconds
    altitude = getattr(ac, "altitude", None)
    kind = str(getattr(ac, "aircraft_type", "") or "").upper().strip()
    return Pass(
        callsign, round(seen_at + seconds, 1), math.hypot(east, north), latitude + north / _KM_PER_LAT, longitude + east / max(1e-6, per_lon),
        round(float(heading), 1) if heading is not None else None, round(float(altitude)) if altitude is not None else None,
        "" if kind == "UNKNOWN" else kind, wind,
    )


def _tidy(radius_of: dict[str, float], now: float) -> None:
    try:
        with closing(_open_book()) as conn, conn:
            conn.execute("DELETE FROM place_passes WHERE passed_at < ?", (now - STANDARD_PASS_RETENTION_DAYS * _DAY_S,))
            conn.executemany(
                "DELETE FROM place_passes WHERE place = ? AND passed_at < ? AND km > ?",
                [(spot, now - _FAR_KEPT_DAYS * _DAY_S, corridor_km(radius)) for spot, radius in radius_of.items()],
            )
    except (sqlite3.Error, OSError) as exc:
        logger.warning("next60_passes_not_tidied error=%s", exc)


pass_recorder = PassRecorder()


# ---- reading ----------------------------------------------------------------------------------


def corridor_km(radius_km: float) -> float:
    """Passes a little outside the circle still say something about a flight."""
    return radius_km + max(2.5, 0.2 * radius_km)


def passes_from_book(latitude: float, longitude: float, reach_km: float, now: float, *, since: float | None = None) -> list[Pass]:
    """What was written down at this very spot. Of the last hours also the passes farther away."""
    path = pass_db_path()
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=3.0)) as conn:
            return [
                Pass(*row) for row in conn.execute(
                    "SELECT callsign, passed_at, km, latitude, longitude, course, altitude_m, aircraft_type, wind FROM place_passes "
                    "WHERE place = ? AND passed_at BETWEEN ? AND ? AND (km <= ? OR passed_at >= ?)",
                    (spot_key(latitude, longitude), now - LOOKBACK_DAYS * _DAY_S if since is None else since, now, reach_km, now - LATELY_S),
                )
            ]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):  # written by an earlier version only
            return []
        raise


def _first_seen(points: Any, a: int) -> float:
    while a >= STRIDE and points[a] - points[a - STRIDE] <= _GAP_S:
        a -= STRIDE
    return points[a]


class TrackPasses:
    """The passes of one place in the recorded tracks. Every look reads only what was recorded since the one before."""

    def __init__(self, latitude: float, longitude: float, reach_km: float) -> None:
        self._latitude, self._longitude, self._reach_km = latitude, longitude, reach_km
        self._per_lon = max(1e-6, _KM_PER_LON * math.cos(math.radians(latitude)))
        d_lat, d_lon = reach_km / _KM_PER_LAT, min(180.0, reach_km / self._per_lon)
        west, east = math.floor((longitude - d_lon) / CELL_DEG), math.floor((longitude + d_lon) / CELL_DEG)
        columns = {column % COLUMNS for column in range(west, min(east, west + COLUMNS - 1) + 1)}
        rows = range(math.floor((latitude - d_lat) / CELL_DEG), math.floor((latitude + d_lat) / CELL_DEG) + 1)
        self._cells = [(row, column) for row in rows for column in columns]
        self._tracks: Any = None
        self._read: dict[tuple[int, int], int] = {}
        self._lock = threading.Lock()
        # Flight number and UTC day: for every visit its closest moment, the distance, where that is in the track and the
        # number of that track. A track that is recorded anew gets a new number, and positions in the old one mean nothing in it.
        self.visits: dict[tuple[str, str], tuple[tuple[float, float, int, int], ...]] = {}

    def look(self, since: float, now: float) -> None:
        """Take in what is new in the map cells around the place."""
        with self._lock:
            tracks, cells = route_point_index.recorded_flow()
            if tracks is not self._tracks:  # the index was built anew and has other numbers
                self._tracks, self._read, self.visits = tracks, {}, {}
            for cell in self._cells:
                pile, done = cells.get(cell), self._read.get(cell, 0)
                if pile is None or len(pile) == done:
                    continue
                new = pile[done:]
                self._read[cell] = done + len(new)
                for entry in new:
                    track, a = tracks[entry >> 8], (entry & 0xFF) * STRIDE
                    if track is not None and since <= track.points[a + STRIDE] <= now:
                        self._take(track, a, entry >> 8)

    def _take(self, track: Any, a: int, number: int) -> None:
        p = track.points
        east, north = _east_deg(p[a + 2], self._longitude) * self._per_lon, (p[a + 1] - self._latitude) * _KM_PER_LAT
        d_east, d_north = _east_deg(p[a + 6], p[a + 2]) * self._per_lon, (p[a + 5] - p[a + 1]) * _KM_PER_LAT
        square = d_east * d_east + d_north * d_north
        f = max(0.0, min(1.0, -(east * d_east + north * d_north) / square)) if square > 1e-9 else 0.0
        km = math.hypot(east + f * d_east, north + f * d_north)
        if km > self._reach_km:
            return
        key, at = (track.callsign, track.utc_date), p[a] + f * (p[a + STRIDE] - p[a])
        visits = self.visits.get(key, ())
        for i, visit in enumerate(visits):
            if abs(visit[0] - at) <= SAME_PASS_S:
                if number > visit[3] or (number == visit[3] and km < visit[1]):
                    self.visits[key] = (*visits[:i], (at, km, a, number), *visits[i + 1:])
                return
        self.visits[key] = (*visits, (at, km, a, number))

    def first_after(self, track: Any, at: float) -> tuple[float, float] | None:
        """When, and how close, that flight came by after this moment."""
        following = route_point_index.next_day(track)  # one that was in the air at midnight goes on in the next day's track
        dates = (track.utc_date,) if following is None else (track.utc_date, following.utc_date)
        found = [visit[:2] for date in dates for visit in self.visits.get((track.callsign, date), ()) if visit[0] > at]
        return min(found, default=None)

    def passes(self, since: float, now: float, *, hours: tuple[float, float] = (-_DAY_S, _DAY_S)) -> list[tuple[Pass, Any, int]]:
        """The passes with their track and the position in it. With ``hours`` only those so many seconds before or after this time of day."""
        with self._lock:  # not halfway through a look
            tracks, seen = self._tracks, [visit for visits in self.visits.values() for visit in visits]
        if any(tracks[number] is None for *_, number in seen):  # recorded anew since the last look
            self.look(since, now)
            with self._lock:
                tracks, seen = self._tracks, [visit for visits in self.visits.values() for visit in visits]
        out = []
        for at, km, a, number in seen:
            track = tracks[number]
            if track is not None:
                if since <= at <= now and hours[0] <= (at - now + _DAY_S / 2.0) % _DAY_S - _DAY_S / 2.0 <= hours[1]:
                    last_seen = track.points[-STRIDE]
                    if at < last_seen - 1.0 or now - at >= 300.0:  # otherwise it is still coming closer
                        out.append((_pass_on(track, at, km, a), track, a))
        return out


def _pass_on(track: Any, at: float, km: float, a: int) -> Pass:
    p = track.points
    f = (at - p[a]) / (p[a + STRIDE] - p[a])
    d_lon, middle = _east_deg(p[a + 6], p[a + 2]), math.cos(math.radians(p[a + 1]))
    altitude = p[a + 3] + f * (p[a + 7] - p[a + 3])
    return Pass(
        track.callsign, at, km, p[a + 1] + f * (p[a + 5] - p[a + 1]), (p[a + 2] + f * d_lon + 540.0) % 360.0 - 180.0,
        math.degrees(math.atan2(d_lon * middle, p[a + 5] - p[a + 1])) % 360.0, altitude if altitude == altitude else None,
        track.aircraft_type, "CALM", round(at - _first_seen(p, a), 1),
    )


def merged(*books: Iterable[Pass]) -> list[Pass]:
    """One line per pass. Where both books have it, the closer look counts and each fills in what the other does not know."""
    out: list[Pass] = []
    last: dict[str, int] = {}
    for p in sorted((p for book in books for p in book), key=lambda p: p.at):
        i = last.get(p.callsign)
        if i is not None and p.at - out[i].at < SAME_PASS_S:
            near, other = (p, out[i]) if p.km < out[i].km else (out[i], p)
            out[i] = near._replace(
                aircraft_type=near.aircraft_type or other.aircraft_type, wind=near.wind if near.wind != "CALM" else other.wind,
                lead_s=near.lead_s if near.lead_s is not None else other.lead_s,
            )
        else:
            last[p.callsign] = len(out)
            out.append(p)
    return out


def receivers_worked(latitude: float, longitude: float, now: float) -> bool:
    """Whether flights were recorded around this place in the last hours, so that one that did not come really did not."""
    seen: set[str] = set()
    seen.update(p.callsign for p in passes_from_book(latitude, longitude, REACH_KM, now, since=now - FEED_S))
    if len(seen) >= FEED_FLIGHTS:
        return True
    d_lat = REACH_KM / _KM_PER_LAT
    d_lon = REACH_KM / max(1.0, _KM_PER_LON * math.cos(math.radians(latitude)))
    for track in reversed(route_point_index.recorded_flow()[0]):  # the latest ones are at the end
        if track is None or track.points[0] > now:
            continue
        if now - track.points[0] > FEED_S:
            break
        if track.south <= latitude + d_lat and track.north >= latitude - d_lat and any(
            abs(track.points[a + 1] - latitude) <= d_lat and abs(_east_deg(track.points[a + 2], longitude)) <= d_lon
            for a in range(0, len(track.points), STRIDE)
        ):
            seen.add(track.callsign)
            if len(seen) >= FEED_FLIGHTS:
                return True
    return False


def passed_lately(latitude: float, longitude: float, reach_km: float, tracks: TrackPasses, now: float) -> dict[str, Pass]:
    """Flights that have been here in the last hours, near or a little farther off."""
    since = now - LATELY_S
    book = (p for p in passes_from_book(latitude, longitude, reach_km, now, since=since))
    return {p.callsign: p for p in merged(book, (p for p, _, _ in tracks.passes(since, now)))}
