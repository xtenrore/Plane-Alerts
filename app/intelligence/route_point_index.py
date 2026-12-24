"""In-memory index over ``route_history.sqlite3`` for "who has passed near this point?".

The question used to be answered by decoding up to 15,000 JSON tracks (about 100 MB) on every
call. That held the interpreter for seconds and delayed live alerts. Here each track is decoded
once, kept as packed numbers with a bounding box, and only changed rows are read again.

The same tracks also answer "how did earlier flights continue from here?" (``traffic_flow``). For
that, every stretch between two points is filed under the map cells it crosses.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from typing import Iterator

from app.intelligence.trajectory import haversine_km

_BATCH = 200
_REFRESH_S = 30.0
_RECONCILE_S = 600.0
STRIDE = 4  # t, lat, lon, altitude in metres (NaN when unknown)
CELL_DEG = 0.05
MAX_STRETCH_S = 90.0  # a longer silence says nothing about where the aircraft was in between
_MAX_STRETCHES = 255  # the position inside a track fits in the low byte of a cell entry
_FLIGHT_GAP_S = 900.0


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


def _file_stretches(cells: dict[tuple[int, int], array], number: int, points: array, first: int = 0) -> int:
    """File the stretches of one track under the cells they cross, starting at stretch ``first``."""
    filed = 0
    for i in range(first, min(len(points) // STRIDE - 1, _MAX_STRETCHES)):
        a = i * STRIDE
        t0, lat0, lon0, t1, lat1, lon1 = points[a], points[a + 1], points[a + 2], points[a + 4], points[a + 5], points[a + 6]
        if not 0.0 < t1 - t0 <= MAX_STRETCH_S:
            continue
        steps = 1 + int(max(abs(lat1 - lat0), abs(lon1 - lon0)) / CELL_DEG)
        crossed = {
            (math.floor((lat0 + (lat1 - lat0) * k / steps) / CELL_DEG), math.floor((lon0 + (lon1 - lon0) * k / steps) / CELL_DEG))
            for k in range(steps + 1)
        }
        for cell in crossed:
            entries = cells.get(cell)
            if entries is None:
                entries = cells[cell] = array("I")
            entries.append(number << 8 | i)
        filed += len(crossed)
    return filed


class RoutePointIndex:
    def __init__(self) -> None:
        # Read by the alert loop without the lock. Both parts only grow, and a rebuild swaps in a new pair.
        self._flow: tuple[list[_Track | None], dict[tuple[int, int], array]] = ([], {})
        self._numbers: dict[tuple[str, str], int] = {}
        self._filed = self._stale = 0
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._tracks: dict[tuple[str, str], _Track] = {}
        self._high_water = 0.0
        self._refreshed = -math.inf
        self._reconciled = -math.inf

    def _refresh(self, path: Path) -> None:
        now = time.monotonic()
        if path != self._path:
            self._path, self._tracks = path, {}
            self._flow, self._numbers, self._filed, self._stale = ([], {}), {}, 0, 0
            self._high_water, self._refreshed, self._reconciled = 0.0, -math.inf, -math.inf
        if now - self._refreshed < _REFRESH_S:
            return
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=3.0)
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='route_days'").fetchone():
                return
            # Keys first: the rows are wide, so the bodies are fetched in small batches and the
            # interpreter is handed back in between.
            changed = conn.execute(
                "SELECT callsign, utc_date FROM route_days WHERE updated_at >= ? ORDER BY updated_at", (self._high_water,)
            ).fetchall()
            for start in range(0, len(changed), _BATCH):
                for callsign, utc_date in changed[start : start + _BATCH]:
                    row = conn.execute(
                        "SELECT updated_at, aircraft_type, points_json FROM route_days WHERE callsign = ? AND utc_date = ?",
                        (callsign, utc_date),
                    ).fetchone()
                    if row is None:
                        continue
                    key, updated_at = (str(callsign).upper().strip(), str(utc_date)), float(row[0] or 0.0)
                    self._high_water = max(self._high_water, updated_at)
                    known = self._tracks.get(key)
                    if known is not None and known.updated_at == updated_at:
                        continue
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
            self._refreshed = now
        finally:
            conn.close()

    def _drop(self, key: tuple[str, str]) -> None:
        old = self._tracks.pop(key, None)
        number = self._numbers.pop(key, None)
        if old is not None and number is not None:
            self._flow[0][number] = None
            self._stale += len(old.points) // STRIDE

    def _store(self, key: tuple[str, str], track: _Track) -> None:
        tracks, cells = self._flow
        old, number = self._tracks.get(key), self._numbers.get(key)
        if old is not None and number is not None and len(track.points) >= len(old.points) and (
            track.points[: len(old.points)] == old.points  # NaN altitudes make this false, which only costs a refile
        ):
            tracks[number] = self._tracks[key] = track
            self._filed += _file_stretches(cells, number, track.points, max(0, len(old.points) // STRIDE - 1))
            return
        self._drop(key)
        self._tracks[key], self._numbers[key] = track, len(tracks)
        tracks.append(track)
        self._filed += _file_stretches(cells, self._numbers[key], track.points)

    def _refile(self) -> None:
        tracks: list[_Track | None] = []
        cells: dict[tuple[int, int], array] = {}
        filed = 0
        for number, (key, track) in enumerate(self._tracks.items()):
            self._numbers[key] = number
            tracks.append(track)
            filed += _file_stretches(cells, number, track.points)
            if number % _BATCH == 0:
                time.sleep(0.001)
        self._flow, self._filed, self._stale = (tracks, cells), filed, 0

    def refresh(self, path: Path) -> None:
        with self._lock:
            self._refresh(path)

    def recorded_flow(self) -> tuple[list[_Track | None], dict[tuple[int, int], array]]:
        """Numbered tracks, and for each map cell the stretches in it as ``track number << 8 | stretch``."""
        return self._flow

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
