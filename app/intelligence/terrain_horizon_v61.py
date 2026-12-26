"""Plane Alerts v6.1 360° Terrain Horizon Mask & 2 km Urban Mobility Advisory.

Computes and caches a persistent 360° (1° azimuth step) terrain horizon profile
once per saved observer location using keyless AWS Terrain Tiles (Terrarium PNGs,
decoded via Pillow), eliminating recurring per-aircraft elevation API calls.

Implements the user's 2 km Local Mobility Rule:
- Within 2.0 km of the user's pin, urban buildings are NOT treated as hard alert
  blockers (spotters can step outside a building or gated community).
- Instead, when an aircraft's maximum pass elevation angle stays below 4.0°,
  emits an inline non-blocking advisory warning that nearby buildings/trees may
  obstruct the view unless the user steps to an open sightline.
"""
from __future__ import annotations

import asyncio
from array import array
from collections import OrderedDict
import io
import json
import logging
import math
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from PIL import Image

from app.aircraft.providers import get_http_client

from .terrain_visibility_v6 import (
    EFFECTIVE_EARTH_RADIUS_M,
    geometric_elevation_angle_deg,
)
from .trajectory import TrajectoryPrediction, bearing_deg

logger = logging.getLogger(__name__)

AWS_TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
TERRARIUM_ZOOM = 11  # ~76m/px at mid-latitudes; ~3-4 tiles cover a 45 km observer ring
MOBILITY_BUFFER_KM = 2.0
MAX_HORIZON_SCAN_KM = 45.0
LOW_HORIZON_BUILDING_DEG = 4.0
HORIZON_SCHEMA_VERSION = "v6.5-terrarium-z11-1deg-profile"

_MASKS_IN_MEMORY = 2000
_TILES_IN_MEMORY = 48  # neighbours need the same ones
_PLACES_AT_ONCE = 3
_FIRST_PAUSE_S, _LONGEST_PAUSE_S = 60.0, 3600.0  # after a failure, doubled each time

_db_lock = threading.Lock()
_inflight_lock = threading.Lock()
_inflight_keys: set[tuple[float, float]] = set()
_mem_cache: dict[tuple[float, float], "HorizonMask"] = {}
_tiles: OrderedDict[tuple[int, int], bytes] = OrderedDict()
_failed: dict[tuple[float, float], tuple[float, int]] = {}  # not before, failures in a row
_gate: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _place_in_line() -> asyncio.Semaphore:
    """When a hundred people sign up at once, their terrain is fetched a few places at a time."""
    global _gate
    loop = asyncio.get_running_loop()
    if _gate is None or _gate[0] is not loop:
        _gate = loop, asyncio.Semaphore(_PLACES_AT_ONCE)
    return _gate[1]


class _Sectors(Sequence):
    """Pairs of (angle, distance) for each degree, packed: as plain tuples one place would take 250 KB."""

    __slots__ = ("_values", "_ends")

    def __init__(self, sectors: Iterable[Iterable[tuple[float, float]]]) -> None:
        self._values, self._ends = array("d"), array("I")
        for steps in sectors:
            for angle, distance in steps:
                self._values.extend((float(angle), float(distance)))
            self._ends.append(len(self._values))

    def __len__(self) -> int:
        return len(self._ends)

    def __getitem__(self, index: int) -> tuple[tuple[float, float], ...]:  # type: ignore[override]
        index = range(len(self._ends))[index]
        part = self._values[self._ends[index - 1] if index else 0 : self._ends[index]]
        return tuple(zip(part[::2], part[1::2]))


def _remember(key: tuple[float, float], mask: "HorizonMask") -> "HorizonMask":
    _mem_cache.pop(key, None)
    _mem_cache[key] = mask
    while len(_mem_cache) > _MASKS_IN_MEMORY:
        _mem_cache.pop(next(iter(_mem_cache)), None)
    return mask


def cached_horizon_mask(lat: float, lon: float) -> "HorizonMask | None":
    """The mask of a place if it is in memory. Never touches the disk, so it is safe in the alert loop."""
    return _mem_cache.get(_loc_key(lat, lon))


@dataclass(frozen=True, slots=True)
class HorizonMask:
    observer_lat: float
    observer_lon: float
    observer_elevation_m: float
    # 360 tuples of (max_horizon_angle_deg, obstacle_distance_km) indexed by int(azimuth) % 360
    sectors: tuple[tuple[float, float], ...]
    source: str = HORIZON_SCHEMA_VERSION
    # Optional per-azimuth cumulative-max ridge steps: ((angle_deg, dist_km), ...) for d >= 2.0 km
    sector_profiles: Sequence[tuple[tuple[float, float], ...]] | None = None

    def horizon_at(self, azimuth_deg: float) -> tuple[float, float]:
        idx = int(round(float(azimuth_deg))) % 360
        return self.sectors[idx]


def _root_path() -> Path:
    raw = os.getenv("PREDICTION_LAB_ROOT", "/data/prediction_lab").strip() or "/data/prediction_lab"
    return Path(raw)


def horizon_db_path() -> Path:
    return _root_path() / "runtime" / "horizon_masks.sqlite3"


def _loc_key(lat: float, lon: float) -> tuple[float, float]:
    return (round(float(lat), 3), round(float(lon), 3))


def _connect() -> sqlite3.Connection:
    path = horizon_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS horizon_masks (
            lat_key REAL NOT NULL,
            lon_key REAL NOT NULL,
            observer_elevation_m REAL NOT NULL,
            sectors_json TEXT NOT NULL,
            source TEXT NOT NULL,
            updated_at REAL NOT NULL,
            profiles_json TEXT,
            PRIMARY KEY (lat_key, lon_key)
        )
        """
    )
    try:
        conn.execute("ALTER TABLE horizon_masks ADD COLUMN profiles_json TEXT")
    except sqlite3.OperationalError:
        pass
    return conn


def load_horizon_mask_sync(lat: float, lon: float) -> HorizonMask | None:
    """The mask of a place, from the database if need be. Blocks, so call it in a worker thread."""
    key = _loc_key(lat, lon)
    cached = _mem_cache.get(key)
    if cached is not None:
        return cached
    try:
        with _db_lock:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT observer_elevation_m, sectors_json, source, profiles_json FROM horizon_masks WHERE lat_key=? AND lon_key=?",
                    key,
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        raw_sectors = json.loads(str(row[1]))
        if not isinstance(raw_sectors, list) or len(raw_sectors) != 360:
            return None
        sectors = tuple((float(pair[0]), float(pair[1])) for pair in raw_sectors)
        sector_profiles: Sequence[tuple[tuple[float, float], ...]] | None = None
        if row[3]:
            raw_profiles = json.loads(str(row[3]))
            if isinstance(raw_profiles, list) and len(raw_profiles) == 360:
                sector_profiles = _Sectors(raw_profiles)
        mask = HorizonMask(
            observer_lat=key[0],
            observer_lon=key[1],
            observer_elevation_m=float(row[0]),
            sectors=sectors,
            source=str(row[2] or HORIZON_SCHEMA_VERSION),
            sector_profiles=sector_profiles,
        )
        return _remember(key, mask)
    except Exception:
        return None


def _save_horizon_mask_sync(mask: HorizonMask) -> None:
    key = _loc_key(mask.observer_lat, mask.observer_lon)
    payload = json.dumps([[round(a, 3), round(d, 2)] for a, d in mask.sectors], separators=(",", ":"))
    profiles_payload = (
        json.dumps(
            [[[round(a, 3), round(d, 2)] for a, d in steps] for steps in mask.sector_profiles],
            separators=(",", ":"),
        )
        if mask.sector_profiles is not None
        else None
    )
    try:
        with _db_lock:
            conn = _connect()
            try:
                conn.execute(
                    """
                    INSERT INTO horizon_masks(lat_key, lon_key, observer_elevation_m, sectors_json, source, updated_at, profiles_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(lat_key, lon_key) DO UPDATE SET
                        observer_elevation_m=excluded.observer_elevation_m,
                        sectors_json=excluded.sectors_json,
                        source=excluded.source,
                        updated_at=excluded.updated_at,
                        profiles_json=excluded.profiles_json
                    """,
                    (key[0], key[1], float(mask.observer_elevation_m), payload, mask.source, time.time(), profiles_payload),
                )
                conn.commit()
            finally:
                conn.close()
    except Exception as exc:
        logger.debug("horizon_mask_save_failed error=%s", type(exc).__name__)
    _remember(key, mask)


def _latlon_to_tile_px(lat: float, lon: float, z: int) -> tuple[int, int, int, int]:
    n = 2 ** z
    x_float = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(max(-85.05, min(85.05, lat)))
    y_float = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
    tx = max(0, min(n - 1, int(x_float)))
    ty = max(0, min(n - 1, int(y_float)))
    px = max(0, min(255, int((x_float - tx) * 256.0)))
    py = max(0, min(255, int((y_float - ty) * 256.0)))
    return tx, ty, px, py


def _decode_terrarium_rgb(r: int, g: int, b: int) -> float:
    return (float(r) * 256.0 + float(g) + float(b) / 256.0) - 32768.0


def _destination_latlon(lat: float, lon: float, azimuth_deg: float, dist_km: float) -> tuple[float, float]:
    ang = dist_km / 6371.0
    brng = math.radians(azimuth_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(brng))
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), ((math.degrees(lon2) + 180.0) % 360.0) - 180.0


async def _fetch_tile(x: int, y: int) -> bytes:
    known = _tiles.get((x, y))
    if known is None:
        client = await get_http_client()
        response = await client.get(AWS_TERRARIUM_URL.format(z=TERRARIUM_ZOOM, x=x, y=y), timeout=6.0)
        response.raise_for_status()
        known = response.content
    _tiles[x, y] = known
    _tiles.move_to_end((x, y))
    while len(_tiles) > _TILES_IN_MEMORY:
        _tiles.popitem(last=False)
    return known


async def compute_and_store_horizon_mask(lat: float, lon: float) -> HorizonMask | None:
    """Fetch the terrain around a place and compute its 360° horizon profile. None when any part of the map is missing."""
    key = _loc_key(lat, lon)
    center_x, center_y, _, _ = _latlon_to_tile_px(key[0], key[1], TERRARIUM_ZOOM)
    around = 2 ** TERRARIUM_ZOOM
    needed = [
        ((center_x + dx) % around, center_y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if 0 <= center_y + dy < around
    ]
    answers = await asyncio.gather(*(_fetch_tile(x, y) for x, y in needed), return_exceptions=True)
    failures = [answer for answer in answers if isinstance(answer, BaseException)]
    if failures:
        # A mask with holes would be kept for good and call every hidden aircraft in those directions visible.
        logger.info("terrain_tiles_missing missing=%d of=%d error=%s", len(failures), len(needed), type(failures[0]).__name__)
        return None
    return await asyncio.to_thread(_compute_and_store, key, dict(zip(needed, answers)))


def _compute_and_store(key: tuple[float, float], tiles: dict[tuple[int, int], bytes]) -> HorizonMask | None:
    """Some 15,000 height samples: a tenth of a second of work, so it runs in a worker thread."""
    images = {place: Image.open(io.BytesIO(content)).convert("RGB") for place, content in tiles.items()}
    pixels = {place: image.load() for place, image in images.items()}

    def _sample_elev(slat: float, slon: float) -> float | None:
        tx, ty, px, py = _latlon_to_tile_px(slat, slon, TERRARIUM_ZOOM)
        tile = pixels.get((tx, ty))
        if tile is None:
            return None
        r, g, b = tile[px, py]
        return max(-450.0, _decode_terrarium_rgb(r, g, b))

    obs_elev = _sample_elev(key[0], key[1])
    if obs_elev is None:
        return None
    eye_elev = obs_elev + 1.7  # standing eye height (consistent with OBSERVER_EYE_HEIGHT_M)

    # Dense <=1.5 km radial rings preserving all original anchor distances (2.0..45.0 km)
    # so steep mountain ridges between 20-45 km are never stepped over (0 extra HTTP calls).
    ring_distances = sorted(
        {
            2.0, 2.8, 3.8, 5.0, 6.5, 8.5, 11.0,
            14.0, 18.0, 23.0, 29.0, 36.0, 45.0,
            *[round(2.0 + i * 1.5, 2) for i in range(29)],
        }
    )
    sectors: list[tuple[float, float]] = []
    sector_profiles: list[list[tuple[float, float]]] = []
    for az in range(360):
        max_angle = -90.0
        best_dist = 0.0
        az_steps: list[tuple[float, float]] = []
        for d_km in ring_distances:
            slat, slon = _destination_latlon(key[0], key[1], float(az), d_km)
            elev = _sample_elev(slat, slon)
            if elev is None:
                continue
            d_m = d_km * 1000.0
            drop = (d_m * d_m) / (2.0 * EFFECTIVE_EARTH_RADIUS_M)
            eff_height = (elev - drop) - eye_elev
            angle = math.degrees(math.atan2(eff_height, d_m))
            if angle > max_angle:
                max_angle = angle
                best_dist = d_km
                az_steps.append((round(angle, 3), round(d_km, 2)))
        if max_angle <= -89.0:
            max_angle = -5.0
        sectors.append((round(max_angle, 3), round(best_dist, 2)))
        sector_profiles.append(az_steps)

    mask = HorizonMask(
        observer_lat=key[0],
        observer_lon=key[1],
        # Store raw ground elevation (NOT +2.0m) so geometric_elevation_angle_deg
        # does not double-count standing eye height!
        observer_elevation_m=round(obs_elev, 2),
        sectors=tuple(sectors),
        sector_profiles=_Sectors(sector_profiles),
    )
    _save_horizon_mask_sync(mask)
    return mask


def schedule_horizon_mask_warmup(lat: float, lon: float) -> None:
    """Load or compute a location's 360° horizon mask in the background. After a failure the next try waits longer each time."""
    key = _loc_key(lat, lon)
    cached = _mem_cache.get(key)
    if cached is not None and cached.sector_profiles is not None:
        return
    if time.monotonic() < _failed.get(key, (-math.inf, 0))[0]:
        return
    with _inflight_lock:
        if key in _inflight_keys:
            return
        _inflight_keys.add(key)

    async def _runner() -> None:
        try:
            mask = await asyncio.to_thread(load_horizon_mask_sync, key[0], key[1])
            if mask is None or mask.sector_profiles is None:
                async with _place_in_line():
                    mask = await compute_and_store_horizon_mask(key[0], key[1])
            if mask is not None:
                _failed.pop(key, None)
                return
            failures = _failed.get(key, (0.0, 0))[1] + 1
            if len(_failed) > _MASKS_IN_MEMORY:
                _failed.clear()
            _failed[key] = time.monotonic() + min(_LONGEST_PAUSE_S, _FIRST_PAUSE_S * 2 ** min(failures - 1, 10)), failures
        finally:
            with _inflight_lock:
                _inflight_keys.discard(key)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_runner(), name=f"horizon-mask-{key[0]}:{key[1]}")
    except RuntimeError:
        with _inflight_lock:
            _inflight_keys.discard(key)


def evaluate_low_horizon_building_advisory(
    *,
    observer_lat: float,
    observer_lon: float,
    observer_elevation_m: float | None,
    prediction: TrajectoryPrediction,
    aircraft_altitude_m: float | None = None,
) -> tuple[float | None, str]:
    """Return `(max_pass_elevation_deg, inline_advisory)`.

    Implements the 2 km Local Mobility Rule: never blocks an alert for nearby
    buildings, and warns inline when peak pass elevation is below 4.0°.
    """
    obs_elev = float(observer_elevation_m or 0.0)
    angles: list[float] = []
    for pt in prediction.path or []:
        alt = pt.altitude_m if pt.altitude_m is not None else aircraft_altitude_m
        if alt is None or pt.horizontal_km <= 0.05:
            continue
        angles.append(geometric_elevation_angle_deg(obs_elev, float(alt), float(pt.horizontal_km)))

    if not angles and aircraft_altitude_m is not None and prediction.current_distance_km > 0.05:
        angles.append(
            geometric_elevation_angle_deg(obs_elev, float(aircraft_altitude_m), float(prediction.current_distance_km))
        )

    if not angles:
        return None, ""
    peak_deg = round(max(angles), 1)
    if peak_deg < LOW_HORIZON_BUILDING_DEG:
        return (
            peak_deg,
            f"🏙 Low on horizon (peak {peak_deg:.1f}°) — nearby buildings/trees may block; step to an open view",
        )
    return peak_deg, ""


def check_horizon_mask_los(
    mask: HorizonMask,
    *,
    observer_lat: float,
    observer_lon: float,
    aircraft_lat: float,
    aircraft_lon: float,
    aircraft_altitude_m: float,
    horizontal_distance_km: float,
    observer_elevation_m: float | None = None,
    altitude_uncertainty_m: float = 75.0,
) -> tuple[bool, float, float]:
    """O(1) horizon check against precomputed 360° mask.

    Returns `(is_blocked, clearance_deg, obstacle_distance_km)`.
    Enforces the 2 km local mobility buffer and distance-scaled altitude uncertainty margin.
    """
    az = bearing_deg(observer_lat, observer_lon, aircraft_lat, aircraft_lon)
    idx = int(round(float(az))) % 360
    eff_obs_elev = float(observer_elevation_m) if observer_elevation_m is not None else float(mask.observer_elevation_m)
    dist_km = max(0.05, float(horizontal_distance_km))
    ac_angle = geometric_elevation_angle_deg(
        eff_obs_elev,
        aircraft_altitude_m,
        dist_km,
    )
    # Distance-scaled angular uncertainty margin (at 2.5 km, 75m QNH uncertainty -> ~0.6 deg)
    unc_m = max(15.0, 0.35 * max(0.0, float(altitude_uncertainty_m)))
    margin_deg = max(0.4, math.degrees(math.atan2(unc_m, dist_km * 1000.0)))
    if mask.sector_profiles is not None:
        profile = mask.sector_profiles[idx]
        intervening = [
            (ang, dist)
            for ang, dist in profile
            if MOBILITY_BUFFER_KM <= dist < dist_km
        ]
        if not intervening:
            return False, round(ac_angle, 2), 0.0
        horizon_deg, obs_dist_km = max(intervening, key=lambda pair: pair[0])
        blocked = (ac_angle + margin_deg) < horizon_deg
        return blocked, round(ac_angle - horizon_deg, 2), obs_dist_km

    horizon_deg, obs_dist_km = mask.sectors[idx]
    if dist_km <= obs_dist_km or obs_dist_km < MOBILITY_BUFFER_KM:
        return False, round(ac_angle - horizon_deg, 2), obs_dist_km
    blocked = (ac_angle + margin_deg) < horizon_deg
    return blocked, round(ac_angle - horizon_deg, 2), obs_dist_km
