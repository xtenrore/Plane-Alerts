"""In-memory index over ``route_history.sqlite3`` for "who has passed near this point?".

The question used to be answered by decoding up to 15,000 JSON tracks (about 100 MB) on every
call. That held the interpreter for seconds and delayed live alerts. Here each track is decoded
once, kept as packed numbers with a bounding box, and only changed rows are read again.

The same tracks also answer "how did earlier flights continue from here?" (``traffic_flow``). For
that, every stretch between two points is filed under the map cells it crosses, and once more under
cell and direction of flight: whoever looks for traffic going the same way skips all the rest.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from typing import Iterator

from app.intelligence.trajectory import bearing_deg, haversine_km
from app.route_oracle.anomaly_detector import airport_grid
from app.route_oracle.landing import landing_place

_BATCH = 200
_REFRESH_S = 30.0
_RECONCILE_S = 600.0
STRIDE = 4  # t, lat, lon, altitude in metres (NaN when unknown)
CELL_DEG = 0.05
COLUMNS = round(360.0 / CELL_DEG)  # cells once around the world, so the date line is a place like any other
SECTOR_DEG = 15.0
SECTORS = round(360.0 / SECTOR_DEG)
MAX_STRETCH_S = 90.0  # a longer silence says nothing about where the aircraft was in between
_MAX_STRETCHES = 255  # the position inside a track fits in the low byte of a cell entry
_FLIGHT_GAP_S = 900.0
_DAY_S = 86400.0
_OVER_MIDNIGHT_S = 300.0
_MAX_BYTES = 400_000_000  # of memory; the flights seen last are kept
_TRACK_B, _POINT_B, _ENTRY_B, _PILE_B = 700, 33, 9, 300  # measured: a track, a point of it, an entry in a cell, a cell with anything in it
_JSON_PER_POINT = 97  # bytes in the database, on average


@dataclass(slots=True)
class _Track:
    callsign: str
    utc_date: str
    updated_at: float
    aircraft_type: str
    points: array  # t, lat, lon, altitude, t, lat, lon, altitude, ...
    south: float
    north: float
    west: float
    east: float
    filed: int = 0  # entries in the cells
    landings: dict[int, tuple[float, float] | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NearestPoint:
    callsign: str
    utc_date: str
    aircraft_type: str
    distance_km: float
    observed_at: float
    first_seen_at: float  # start of the unbroken stretch of positions that led here


def _pack(payload: str) -> tuple[array, float, float, float, float] | None:
    try:
        raw = json.loads(payload or "[]")
    except (TypeError, ValueError):
        return None
    points = array("d")
    south = west = math.inf
    north = east = -math.inf
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, dict):
            continue
        try:
            t, lat, lon = float(item["t"]), float(item["lat"]), float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            altitude = float(item["altitude_m"])
        except (KeyError, TypeError, ValueError):
            altitude = math.nan
        points.extend((t, lat, lon, altitude))
        south, north = min(south, lat), max(north, lat)
        west, east = min(west, lon), max(east, lon)
    return (points, south, north, west, east) if points else None


@dataclass(slots=True)
class _Flow:
    """Numbered tracks, and their stretches as ``track number << 8 | stretch`` by cell and by cell and direction.

    Read by the alert loop without a lock: all parts only grow, and a rebuild swaps in a new one.
    """

    tracks: list[_Track | None] = field(default_factory=list)
    cells: dict[tuple[int, int], array] = field(default_factory=dict)
    headed: dict[int, array] = field(default_factory=dict)  # by ``_way_key``

    @staticmethod
    def _way_key(row: int, column: int, sector: int) -> int:
        return ((row + 1800) * COLUMNS + column) * SECTORS + sector

    def file(self, number: int, points: array, first: int = 0) -> int:
        """File the stretches of one track under the cells they cross, starting at stretch ``first``."""
        filed = 0
        for i in range(first, min(len(points) // STRIDE - 1, _MAX_STRETCHES)):
            a = i * STRIDE
            t0, lat0, lon0, t1, lat1, lon1 = points[a], points[a + 1], points[a + 2], points[a + 4], points[a + 5], points[a + 6]
            if not 0.0 < t1 - t0 <= MAX_STRETCH_S:
                continue
            d_lon = (lon1 - lon0 + 540.0) % 360.0 - 180.0
            steps = 1 + int(max(abs(lat1 - lat0), abs(d_lon)) / CELL_DEG)
            crossed = {
                (math.floor((lat0 + (lat1 - lat0) * k / steps) / CELL_DEG), math.floor((lon0 + d_lon * k / steps) / CELL_DEG) % COLUMNS)
                for k in range(steps + 1)
            }
            sector = int(math.degrees(math.atan2(d_lon * math.cos(math.radians(lat0)), lat1 - lat0)) % 360.0 // SECTOR_DEG) % SECTORS
            for cell in crossed:
                for shelf, key in ((self.cells, cell), (self.headed, self._way_key(*cell, sector))):
                    entries = shelf.get(key)
                    if entries is None:
                        entries = shelf[key] = array("I")
                    entries.append(number << 8 | i)
            filed += len(crossed)
        return filed


class RoutePointIndex:
    def __init__(self, max_bytes: int = _MAX_BYTES) -> None:
        self._max_bytes, self._points = max_bytes, 0
        self._flow = _Flow()
        self._numbers: dict[tuple[str, str], int] = {}
        self._filed = self._stale = 0
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._tracks: dict[tuple[str, str], _Track] = {}
        self._high_water = 0.0
        self._refreshed = -math.inf
        self._reconciled = -math.inf
        self._conn: tuple[tuple[Path, int], sqlite3.Connection] | None = None

    def _refresh(self, path: Path) -> None:
        now = time.monotonic()
        if path != self._path:
            self._path, self._tracks = path, {}
            self._flow, self._numbers, self._filed, self._stale, self._points = _Flow(), {}, 0, 0, 0
            self._high_water, self._refreshed, self._reconciled = 0.0, -math.inf, -math.inf
        if now - self._refreshed < _REFRESH_S:
            return
        airport_grid()  # read once, here in the worker thread; the forecasts need it to tell landings apart
        try:
            self._read_changes(self._connection(path), now)
        except sqlite3.Error:
            self._close()
            raise

    def _connection(self, path: Path) -> sqlite3.Connection:
        """Stays open between refreshes: a new one needs room on the disk, and then a full disk would stop the forecasts."""
        file = path.stat().st_ino
        if self._conn is None or self._conn[0] != (path, file):
            self._close()
            self._conn = (path, file), sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=3.0, check_same_thread=False
            )
        return self._conn[1]

    def _close(self) -> None:
        if self._conn is not None:
            self._conn[1].close()
            self._conn = None

    def _read_changes(self, conn: sqlite3.Connection, now: float) -> None:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='route_days'").fetchone():
            return
        # Keys first: the rows are wide, so the bodies are fetched in small batches and the
        # interpreter is handed back in between.
        changed = conn.execute(
            "SELECT callsign, utc_date, updated_at, length(points_json) FROM route_days WHERE updated_at >= ? ORDER BY updated_at",
            (self._high_water,),
        ).fetchall()
        room, first = self._max_bytes // _POINT_B * _JSON_PER_POINT, len(changed)
        while first and room > 0:  # what would have to go again at once is not read at all
            first -= 1
            room -= changed[first][3] or 0
        changed = changed[first:]
        for start in range(0, len(changed), _BATCH):
            for callsign, utc_date, updated_at, _ in changed[start : start + _BATCH]:
                key, updated_at = (str(callsign).upper().strip(), str(utc_date)), float(updated_at or 0.0)
                self._high_water = max(self._high_water, updated_at)
                known = self._tracks.get(key)
                if known is not None and known.updated_at == updated_at:
                    continue
                row = conn.execute(
                    "SELECT updated_at, aircraft_type, points_json FROM route_days WHERE callsign = ? AND utc_date = ?",
                    (callsign, utc_date),
                ).fetchone()
                if row is None:
                    continue
                updated_at = float(row[0] or 0.0)
                packed = _pack(str(row[2] or ""))
                if packed is None or not key[0]:
                    self._drop(key)
                    continue
                self._store(key, _Track(*key, updated_at, str(row[1] or "").upper().strip(), *packed))
            time.sleep(0.001)
        if now - self._reconciled >= _RECONCILE_S:
            present = {
                (str(c).upper().strip(), str(d)) for c, d in conn.execute("SELECT callsign, utc_date FROM route_days")
            }
            for key in [k for k in self._tracks if k not in present]:
                self._drop(key)
            self._reconciled = now
        if self._stale > 50_000 and self._stale > self._filed // 3:
            self._refile()
        while self._tracks and self.bytes_used() > self._max_bytes:
            # Room in the cells is only won by filing the rest anew, so enough goes at once to last for a while.
            for key in sorted(self._tracks, key=lambda key: self._tracks[key].updated_at)[: 1 + len(self._tracks) // 6]:
                self._drop(key)
            self._refile()
        self._refreshed = now

    def bytes_used(self) -> int:
        """About how much memory the tracks and their cells take."""
        piles = len(self._flow.cells) + len(self._flow.headed)
        return _TRACK_B * len(self._flow.tracks) + _POINT_B * self._points + _ENTRY_B * self._filed + _PILE_B * piles

    def _drop(self, key: tuple[str, str]) -> None:
        old = self._tracks.pop(key, None)
        number = self._numbers.pop(key, None)
        if old is not None and number is not None:
            self._flow.tracks[number] = None
            self._stale += old.filed
            self._points -= len(old.points) // STRIDE

    def _store(self, key: tuple[str, str], track: _Track) -> None:
        tracks = self._flow.tracks
        old, number = self._tracks.get(key), self._numbers.get(key)
        if old is not None and number is not None and len(track.points) >= len(old.points) and (
            track.points[: len(old.points)] == old.points  # NaN altitudes make this false, which only costs a refile
        ):
            tracks[number] = self._tracks[key] = track
            more = self._flow.file(number, track.points, max(0, len(old.points) // STRIDE - 1))
            track.filed = old.filed + more
            self._filed += more
            self._points += (len(track.points) - len(old.points)) // STRIDE
            return
        # The new version is filed before the old one goes, so that whoever reads along always finds one of them.
        self._tracks[key], self._numbers[key] = track, len(tracks)
        tracks.append(track)
        track.filed = self._flow.file(self._numbers[key], track.points)
        self._filed += track.filed
        self._points += len(track.points) // STRIDE
        if old is not None and number is not None:
            tracks[number] = None
            self._stale += old.filed
            self._points -= len(old.points) // STRIDE

    def _refile(self) -> None:
        flow, filed = _Flow(), 0
        for number, (key, track) in enumerate(self._tracks.items()):
            self._numbers[key] = number
            flow.tracks.append(track)
            filed += flow.file(number, track.points)
            if number % _BATCH == 0:
                time.sleep(0.001)
        self._flow, self._filed, self._stale = flow, filed, 0

    def refresh(self, path: Path) -> None:
        with self._lock:
            self._refresh(path)

    def recorded_flow(self) -> tuple[list[_Track | None], dict[tuple[int, int], array]]:
        """Numbered tracks, and for each map cell the stretches in it as ``track number << 8 | stretch``."""
        return self._flow.tracks, self._flow.cells

    def flying_the_same_way(self, latitude: float, longitude: float, heading_deg: float, reach_km: float) -> tuple[list[_Track | None], set[int]]:
        """Numbered tracks, and the stretches around a place that go within 27 degrees of a heading."""
        flow = self._flow
        row, column = math.floor(latitude / CELL_DEG), math.floor(longitude / CELL_DEG)
        columns = 1 + int(reach_km / (CELL_DEG * max(1.0, 111.32 * math.cos(math.radians(latitude)))))
        first = math.floor((heading_deg - 27.0) / SECTOR_DEG)
        sectors = [sector % SECTORS for sector in range(first, math.floor((heading_deg + 27.0) / SECTOR_DEG) + 1)]
        per_lat, per_lon = 110.57, 111.32 * math.cos(math.radians(latitude))
        found: set[int] = set()
        for r in (row - 1, row, row + 1):
            north_km = max(0.0, r * CELL_DEG - latitude, latitude - (r + 1) * CELL_DEG) * per_lat
            for c in range(column - columns, column + columns + 1):
                east_km = max(0.0, c * CELL_DEG - longitude, longitude - (c + 1) * CELL_DEG) * per_lon
                if math.hypot(north_km, east_km) > reach_km:
                    continue  # a corner cell that is out of reach
                for sector in sectors:
                    entries = flow.headed.get(flow._way_key(r, c % COLUMNS, sector))
                    if entries is not None:
                        found.update(entries)
        return flow.tracks, found

    def next_day(self, track: _Track) -> _Track | None:
        """Tracks are kept per UTC day. This is the rest of a flight that was in the air at midnight."""
        t, lat, lon = track.points[-STRIDE], track.points[-STRIDE + 1], track.points[-STRIDE + 2]
        if t % _DAY_S < _DAY_S - _OVER_MIDNIGHT_S:
            return None
        date = datetime.fromtimestamp(t + _OVER_MIDNIGHT_S, timezone.utc).date().isoformat()
        rest = self._tracks.get((track.callsign, date))
        if rest is None or rest is track:
            return None
        wait_s = rest.points[0] - t
        km = haversine_km(lat, lon, rest.points[1], rest.points[2])
        return rest if 0.0 < wait_s <= _OVER_MIDNIGHT_S and km <= 2.0 + 0.35 * wait_s else None

    @staticmethod
    def landing(track: _Track, end: int) -> tuple[float, float] | None:
        """Where the flight landed whose last recorded point is at ``end``, or None when it ended in the air."""
        if end not in track.landings:
            p = track.points
            t, lat, lon, altitude = p[end : end + STRIDE]
            course = climb = None
            for a in range(end - STRIDE, -1, -STRIDE):  # an unchanged position is often recorded twice
                if t - p[a] > 180.0:
                    break
                if haversine_km(p[a + 1], p[a + 2], lat, lon) >= 0.5:
                    course = bearing_deg(p[a + 1], p[a + 2], lat, lon)
                    climb = (altitude - p[a + 3]) / (t - p[a])
                    break
            known = altitude == altitude  # not NaN
            track.landings[end] = landing_place(
                lat, lon, altitude if known else None, course, climb if climb is not None and climb == climb else None
            )
        return track.landings[end]

    def tracks_of(self, callsign: str) -> list[_Track]:
        """Recorded tracks of one flight number, the latest day first."""
        with self._lock:
            found = [track for (cs, _), track in self._tracks.items() if cs == callsign]
        return sorted(found, key=lambda track: track.utc_date, reverse=True)

    def nearest(
        self, path: Path, latitude: float, longitude: float, radius_km: float, since_date: str
    ) -> Iterator[NearestPoint]:
        """Yield, for each callsign and day, the closest recorded point within ``radius_km``."""
        lat_deg = radius_km / 110.5
        lon_deg = radius_km / max(15.0, 111.32 * math.cos(math.radians(latitude)))
        south, north = latitude - lat_deg, latitude + lat_deg
        west, east = longitude - lon_deg, longitude + lon_deg
        with self._lock:
            self._refresh(path)
            tracks = list(self._tracks.items())
        for (callsign, utc_date), track in tracks:
            if utc_date < since_date or track.north < south or track.south > north or track.east < west or track.west > east:
                continue
            best: tuple[float, int] | None = None
            points = track.points
            for i in range(0, len(points), STRIDE):
                lat, lon = points[i + 1], points[i + 2]
                if south <= lat <= north and west <= lon <= east:
                    distance = haversine_km(latitude, longitude, lat, lon)
                    if distance <= radius_km and (best is None or distance < best[0]):
                        best = (distance, i)
            if best is not None:
                start = best[1]
                while start >= STRIDE and points[start] - points[start - STRIDE] <= _FLIGHT_GAP_S:
                    start -= STRIDE
                yield NearestPoint(callsign, utc_date, track.aircraft_type, best[0], points[best[1]], points[start])


route_point_index = RoutePointIndex()
