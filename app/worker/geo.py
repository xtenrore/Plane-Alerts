"""Geospatial utility functions.

Provides Haversine distance, bounding-box calculation, and geohash helpers
for clustering users into spatial regions.
"""

from __future__ import annotations

import math

import geohash2  # type: ignore[import-untyped]

# Earth's mean radius in kilometres
_EARTH_RADIUS_KM = 6371.0


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the great-circle distance in **kilometres** between two points.

    Uses the Haversine formula.
    """
    lat1_r, lon1_r = math.radians(lat1), math.radians(lon1)
    lat2_r, lon2_r = math.radians(lat2), math.radians(lon2)

    dlat = lat2_r - lat1_r
    dlon = lon2_r - lon1_r

    a = math.sin(dlat / 2) ** 2 + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(max(0.0, a)), math.sqrt(max(0.0, 1.0 - a)))

    return _EARTH_RADIUS_KM * c


def is_within_square_and_circle(
    user_lat: float, user_lon: float, ac_lat: float, ac_lon: float, radius_km: float
) -> tuple[bool, float]:
    """Check if point is inside a square bounding box (±radius_km on each axis).

    Returns (is_inside, distance_km) where distance is haversine for display.
    The boundary is a pure square — no circular rejection at corners.
    """
    # Latitude difference in km (1° lat ≈ 111.32 km)
    lat_diff_km = abs(ac_lat - user_lat) * 111.32
    if lat_diff_km > radius_km:
        return False, lat_diff_km  # fast reject without expensive haversine

    # Longitude difference in km (antimeridian-safe ±180° wrap, varies with latitude)
    cos_lat = max(0.0, math.cos(math.radians(user_lat)))
    dlon = abs(((ac_lon - user_lon + 180.0) % 360.0) - 180.0)
    lon_diff_km = dlon * (111.32 * cos_lat) if cos_lat > 0 else 0.0
    if lon_diff_km > radius_km:
        return False, lon_diff_km  # fast reject

    # Inside the square — compute actual distance for the notification message
    distance = haversine(user_lat, user_lon, ac_lat, ac_lon)
    return True, distance


def bounding_box(
    lat: float, lon: float, radius_km: float
) -> tuple[float, float, float, float]:
    """Return a rectangular bounding box enclosing a circle.

    Returns ``(min_lat, max_lat, min_lon, max_lon)`` in degrees.
    Clamped safely near the poles so cos(lat) never divides by zero.
    """
    lat_offset = radius_km / 111.32
    min_lat = max(-90.0, lat - lat_offset)
    max_lat = min(90.0, lat + lat_offset)

    # Use poleward latitude edge so high-latitude circles are never clipped,
    # while clamping cos(lat) away from zero near ±90°.
    poleward_lat = min(89.5, max(abs(min_lat), abs(max_lat)))
    cos_edge = max(0.01, math.cos(math.radians(poleward_lat)))
    lon_offset = min(180.0, radius_km / (111.32 * cos_edge))

    return (
        min_lat,
        max_lat,
        lon - lon_offset,
        lon + lon_offset,
    )


def enclosing_region_center_radius(
    points_with_radii: list[tuple[float, float, float]],
) -> tuple[float, float, float]:
    """Return singularity-free spherical (center_lat, center_lon, radius_km) via 3D ECEF.

    Works identically across the ±180° antimeridian and near the ±90° poles where
    naive min/max longitude averaging collapses to the opposite hemisphere.
    """
    if not points_with_radii:
        raise ValueError("Cannot enclose an empty list of points.")
    xs = ys = zs = 0.0
    for lat, lon, _ in points_with_radii:
        p = math.radians(lat)
        l = math.radians(lon)
        xs += math.cos(p) * math.cos(l)
        ys += math.cos(p) * math.sin(l)
        zs += math.sin(p)
    norm = math.sqrt(xs * xs + ys * ys + zs * zs)
    if norm < 1e-12:
        clat, clon = float(points_with_radii[0][0]), float(points_with_radii[0][1])
    else:
        clat = math.degrees(math.asin(max(-1.0, min(1.0, zs / norm))))
        clon = math.degrees(math.atan2(ys, xs))
    radius_km = max(
        haversine(clat, clon, float(lat), float(lon)) + max(0.0, float(r))
        for lat, lon, r in points_with_radii
    )
    return clat, clon, radius_km


def merge_bounding_boxes(
    boxes: list[tuple[float, float, float, float]],
) -> tuple[float, float, float, float]:
    """Merge multiple bounding boxes into a single enclosing box.

    Each box is ``(min_lat, max_lat, min_lon, max_lon)``.
    Antimeridian-aware: if boxes straddle ±180°, unwrap longitudes continuously
    around the circular mean so ``(min_lon + max_lon) / 2`` never collapses to 0°.
    """
    if not boxes:
        raise ValueError("Cannot merge an empty list of bounding boxes.")

    min_lat = max(-90.0, min(b[0] for b in boxes))
    max_lat = min(90.0, max(b[1] for b in boxes))

    # Detect antimeridian straddling via unit-circle mean of box center longitudes
    centers = [0.5 * (b[2] + b[3]) for b in boxes]
    cx = sum(math.cos(math.radians(c)) for c in centers)
    cy = sum(math.sin(math.radians(c)) for c in centers)
    ref_lon = math.degrees(math.atan2(cy, cx)) if (cx * cx + cy * cy) > 1e-12 else centers[0]

    unwrapped_mins: list[float] = []
    unwrapped_maxs: list[float] = []
    for b in boxes:
        span = max(0.0, b[3] - b[2])
        c = 0.5 * (b[2] + b[3])
        delta = ((c - ref_lon + 180.0) % 360.0) - 180.0
        uc = ref_lon + delta
        unwrapped_mins.append(uc - 0.5 * span)
        unwrapped_maxs.append(uc + 0.5 * span)

    min_lon = min(unwrapped_mins)
    max_lon = max(unwrapped_maxs)
    return (min_lat, max_lat, min_lon, max_lon)


def compute_geohash(lat: float, lon: float, precision: int = 4) -> str:
    """Compute a geohash string for the given coordinates.

    Precision 4 gives ~20 km × 20 km cells – good for grouping nearby users
    so a single API call can serve many users in the same region.
    """
    return geohash2.encode(lat, lon, precision=precision)


def km_to_nautical_miles(km: float) -> float:
    """Convert kilometres to nautical miles."""
    return km / 1.852


def metres_to_feet(metres: float) -> int:
    """Convert metres to feet (rounded to nearest integer)."""
    return round(metres / 0.3048)


def ms_to_knots(ms: float) -> int:
    """Convert m/s to knots (rounded to nearest integer)."""
    return round(ms / 0.514444)


def heading_to_cardinal(heading: float | None) -> str:
    """Convert a heading in degrees to a cardinal/intercardinal direction."""
    if heading is None:
        return "N/A"
    directions = [
        "N", "NNE", "NE", "ENE",
        "E", "ESE", "SE", "SSE",
        "S", "SSW", "SW", "WSW",
        "W", "WNW", "NW", "NNW",
    ]
    idx = round(heading / 22.5) % 16
    return directions[idx]
