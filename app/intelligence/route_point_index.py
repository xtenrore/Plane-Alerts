"""In-memory index over ``route_history.sqlite3`` for "who has passed near this point?".

The question used to be answered by decoding up to 15,000 JSON tracks (about 100 MB) on every
call. That held the interpreter for seconds and delayed live alerts. Here each track is decoded
once, kept as packed numbers with a bounding box, and only changed rows are read again.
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

from app.worker.geo import haversine

_BATCH = 200
_REFRESH_S = 30.0
_RECONCILE_S = 600.0


@dataclass(slots=True)
class _Track:
    updated_at: float
    aircraft_type: str
    points: array  # t, lat, lon, t, lat, lon, ...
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
        points.extend((t, lat, lon))
        south, north = min(south, lat), max(north, lat)
        west, east = min(west, lon), max(east, lon)
    return (points, south, north, west, east) if points else None


class RoutePointIndex:
    def __init__(self) -> None:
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
                        self._tracks.pop(key, None)
                        continue
                    self._tracks[key] = _Track(updated_at, str(row[1] or "").upper().strip(), *packed)
                time.sleep(0.001)
            if now - self._reconciled >= _RECONCILE_S:
                present = {
                    (str(c).upper().strip(), str(d)) for c, d in conn.execute("SELECT callsign, utc_date FROM route_days")
                }
                for key in [k for k in self._tracks if k not in present]:
                    del self._tracks[key]
                self._reconciled = now
            self._refreshed = now
        finally:
            conn.close()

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
            best: tuple[float, float] | None = None
            points = track.points
            for i in range(0, len(points), 3):
                lat, lon = points[i + 1], points[i + 2]
                if south <= lat <= north and west <= lon <= east:
                    distance = haversine(latitude, longitude, lat, lon)
                    if distance <= radius_km and (best is None or distance < best[0]):
                        best = (distance, points[i])
            if best is not None:
                yield NearestPoint(callsign, utc_date, track.aircraft_type, best[0], best[1])


route_point_index = RoutePointIndex()
