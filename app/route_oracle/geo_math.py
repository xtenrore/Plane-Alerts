"""Geodesy, aviation turn physics, spatial cells, and timezone helpers for Route Oracle."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import math
from typing import Iterable

EARTH_RADIUS_KM = 6371.0088
KNOTS_TO_MPS = 0.5144444444444445
KNOTS_TO_KM_S = 0.0005144444444444444
FEET_TO_METERS = 0.3048
GRAVITY_MPS2 = 9.80665


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two WGS-84 coordinates in kilometres."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi * 0.5) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam * 0.5) ** 2
    )
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial great-circle bearing from point 1 to point 2 in [0, 360)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    y = math.sin(dlam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def signed_angle_diff_deg(target_deg: float, reference_deg: float) -> float:
    """Signed shortest angular delta (target - reference) in (-180, +180]."""
    diff = (float(target_deg) - float(reference_deg) + 180.0) % 360.0 - 180.0
    if diff <= -180.0:
        diff += 360.0
    return diff


def abs_angle_diff_deg(a_deg: float, b_deg: float) -> float:
    """Unsigned shortest angular separation between two bearings in [0, 180]."""
    return abs(signed_angle_diff_deg(a_deg, b_deg))


def destination_point(lat: float, lon: float, brg_deg: float, dist_km: float) -> tuple[float, float]:
    """Advance (lat, lon) along great-circle bearing by dist_km."""
    if dist_km <= 0.0:
        return (float(lat), float(lon))
    ang = dist_km / EARTH_RADIUS_KM
    brg = math.radians(brg_deg)
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)
    sin_phi2 = math.sin(phi1) * math.cos(ang) + math.cos(phi1) * math.sin(ang) * math.cos(brg)
    phi2 = math.asin(max(-1.0, min(1.0, sin_phi2)))
    lam2 = lam1 + math.atan2(
        math.sin(brg) * math.sin(ang) * math.cos(phi1),
        math.cos(ang) - math.sin(phi1) * math.sin(phi2),
    )
    lon2 = ((math.degrees(lam2) + 540.0) % 360.0) - 180.0
    return (math.degrees(phi2), lon2)


def local_xy_km(origin_lat: float, origin_lon: float, lat: float, lon: float) -> tuple[float, float]:
    """Local tangent-plane East/North coordinates (km) relative to origin."""
    cos_lat = max(0.05, math.cos(math.radians(origin_lat)))
    east = (float(lon) - float(origin_lon)) * 111.31949079327358 * cos_lat
    north = (float(lat) - float(origin_lat)) * 110.5742727
    return (east, north)


def point_to_segment_distance_km(
    p_lat: float,
    p_lon: float,
    a_lat: float,
    a_lon: float,
    b_lat: float,
    b_lon: float,
) -> tuple[float, float]:
    """Return (perpendicular_distance_km, fraction_t in [0,1]) from point P to segment AB."""
    ax, ay = 0.0, 0.0
    bx, by = local_xy_km(a_lat, a_lon, b_lat, b_lon)
    px, py = local_xy_km(a_lat, a_lon, p_lat, p_lon)
    dx = bx - ax
    dy = by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-9:
        return (math.hypot(px, py), 0.0)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    cx = ax + t * dx
    cy = ay + t * dy
    return (math.hypot(px - cx, py - cy), t)


def turn_radius_km(ground_speed_kt: float, bank_angle_deg: float = 22.0) -> float:
    """Coordinated standard-bank turn radius in km: R = v^2 / (g * tan(bank))."""
    v_mps = max(45.0, float(ground_speed_kt) * KNOTS_TO_MPS)
    tan_bank = max(0.15, math.tan(math.radians(max(10.0, min(35.0, bank_angle_deg)))))
    return (v_mps * v_mps) / (GRAVITY_MPS2 * tan_bank) / 1000.0


def turn_commitment_buffer_km(ground_speed_kt: float | None, latency_s: float = 12.0) -> float:
    """Physics-grounded margin past T_last before declaring the aircraft committed past the turn."""
    gs = float(ground_speed_kt) if ground_speed_kt is not None and ground_speed_kt > 40.0 else 240.0
    r_turn = turn_radius_km(gs, bank_angle_deg=22.0)
    latency_dist = gs * KNOTS_TO_KM_S * max(4.0, float(latency_s))
    return max(1.5, min(14.0, 0.35 * r_turn + latency_dist))


def bbox_for_radius(lat: float, lon: float, radius_km: float) -> tuple[float, float, float, float]:
    """Return (min_lat, max_lat, min_lon, max_lon) bounding box for a circle of radius_km."""
    dlat = float(radius_km) / 110.5742727
    cos_lat = max(0.05, math.cos(math.radians(lat)))
    dlon = min(180.0, float(radius_km) / (111.31949079327358 * cos_lat))
    return (
        max(-90.0, float(lat) - dlat),
        min(90.0, float(lat) + dlat),
        float(lon) - dlon,
        float(lon) + dlon,
    )


def bbox_intersects(
    a_min_lat: float,
    a_max_lat: float,
    a_min_lon: float,
    a_max_lon: float,
    b_min_lat: float,
    b_max_lat: float,
    b_min_lon: float,
    b_max_lon: float,
) -> bool:
    """Check whether two geographic bounding boxes intersect (handles antimeridian wrap)."""
    if a_max_lat < b_min_lat or b_max_lat < a_min_lat:
        return False
    if a_max_lon >= b_min_lon and b_max_lon >= a_min_lon:
        return True
    # Check +/- 360 longitude shift for antimeridian-crossing boxes
    if (a_max_lon + 360.0) >= b_min_lon and b_max_lon >= (a_min_lon + 360.0):
        return True
    if (a_max_lon - 360.0) >= b_min_lon and b_max_lon >= (a_min_lon - 360.0):
        return True
    return False


def spatial_cell_id(lat: float, lon: float, resolution_deg: float = 0.5) -> str:
    """Quantise (lat, lon) into a compact grid cell key for fast spatial SQLite lookups."""
    rlat = math.floor(float(lat) / resolution_deg)
    rlon = math.floor(float(lon) / resolution_deg)
    return f"{rlat}:{rlon}"


def cells_covering_radius(lat: float, lon: float, radius_km: float, resolution_deg: float = 0.5) -> list[str]:
    """Return all grid cells intersecting a circle of radius_km around (lat, lon)."""
    min_lat, max_lat, min_lon, max_lon = bbox_for_radius(lat, lon, radius_km)
    lat_lo = math.floor(min_lat / resolution_deg)
    lat_hi = math.floor(max_lat / resolution_deg)
    lon_lo = math.floor(min_lon / resolution_deg)
    lon_hi = math.floor(max_lon / resolution_deg)
    out: list[str] = []
    for rlat in range(lat_lo, lat_hi + 1):
        for rlon in range(lon_lo, lon_hi + 1):
            wrapped_lon = ((rlon * resolution_deg + 180.0) % 360.0) - 180.0
            norm_rlon = math.floor(wrapped_lon / resolution_deg)
            out.append(f"{rlat}:{norm_rlon}")
    return list(dict.fromkeys(out))


def cells_for_points(points: Iterable[tuple[float, float]], resolution_deg: float = 0.5) -> list[str]:
    """Collect unique spatial grid cells touched by a polyline."""
    seen: set[str] = set()
    for lat, lon in points:
        seen.add(spatial_cell_id(lat, lon, resolution_deg=resolution_deg))
    return sorted(seen)


def heading_sector(track_deg: float | None) -> str:
    """Bucket a heading into 8 compass sectors (N, NE, E, SE, S, SW, W, NW)."""
    if track_deg is None:
        return "UNK"
    sectors = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    idx = int(((float(track_deg) % 360.0) + 22.5) // 45.0) % 8
    return sectors[idx]


def wind_regime_bucket(wind_dir_deg: float | None, wind_speed_kmh: float | None) -> str:
    """Bucket wind into CALM/N/E/S/W matching Plane Alerts' next60 runway regime convention."""
    if wind_dir_deg is None or wind_speed_kmh is None or float(wind_speed_kmh) < 9.0:
        return "CALM"
    d = float(wind_dir_deg) % 360.0
    if d >= 315.0 or d < 45.0:
        return "N"
    if d < 135.0:
        return "E"
    if d < 225.0:
        return "S"
    return "W"


def _last_sunday(year: int, month: int) -> date:
    if month == 12:
        last_day = date(year, 12, 31)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last_day.weekday() + 1) % 7
    return last_day - timedelta(days=offset)


def iata_season_for_ts(utc_ts: float) -> str:
    """Return 'summer' or 'winter' according to IATA schedule switch dates."""
    dt = datetime.fromtimestamp(float(utc_ts), tz=timezone.utc)
    y = dt.year
    summer_start = datetime(y, 3, _last_sunday(y, 3).day, 1, 0, tzinfo=timezone.utc)
    winter_start = datetime(y, 10, _last_sunday(y, 10).day, 1, 0, tzinfo=timezone.utc)
    return "summer" if summer_start <= dt < winter_start else "winter"


def solar_timezone_offset_hours(longitude: float) -> float:
    """Approximate local solar/operational timezone offset in hours from longitude [-12, +14]."""
    raw = round(float(longitude) / 15.0)
    return float(max(-12, min(14, raw)))


def local_operational_hour(utc_ts: float, longitude: float) -> float:
    """Return fractional local hour-of-day in [0, 24) adjusted for longitude timezone."""
    offset_s = solar_timezone_offset_hours(longitude) * 3600.0
    local_ts = float(utc_ts) + offset_s
    return (local_ts % 86400.0) / 3600.0


def circular_hour_diff(hour_a: float, hour_b: float) -> float:
    """Shortest angular difference between two hours-of-day in [0, 12]."""
    d = abs((float(hour_a) - float(hour_b)) % 24.0)
    return min(d, 24.0 - d)
