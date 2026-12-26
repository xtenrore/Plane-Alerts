"""Plane Alerts v6.0 deterministic geometric terrain line-of-sight (LOS) engine.

Calculates geometric line of sight from observer elevation to aircraft altitude
using a terrain-elevation profile and Earth-curvature handling.

Rules:
- Return 'blocked' ONLY when verified, adequate-resolution terrain data supports
  that conclusion beyond vertical uncertainty.
- Return 'unknown' for missing, coarse, sparse, or unreliable elevation data, or
  when observer or aircraft altitude is unavailable.
- Keep terrain obstruction strictly distinct from clouds, haze, buildings, and
  other visual conditions. Never promise visual sighting from terrain geometry.
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
import math
import time
from typing import Any, Iterable, Sequence

from app.intelligence.proximity3d_v51 import (
    AIRCRAFT_ALTITUDE_MAX_M,
    AIRCRAFT_ALTITUDE_MIN_M,
    OBSERVER_ELEVATION_MAX_M,
    OBSERVER_ELEVATION_MIN_M,
)
from app.intelligence.trajectory import haversine_km

TERRAIN_ENGINE_VERSION = "6.0-terrain-los-curvature-v1"
EARTH_RADIUS_M = 6_371_008.8
STANDARD_REFRACTION_K = 4.0 / 3.0
EFFECTIVE_EARTH_RADIUS_M = EARTH_RADIUS_M * STANDARD_REFRACTION_K
OBSERVER_EYE_HEIGHT_M = 1.7
MAX_VERIFIED_RESOLUTION_M = 180.0
MAX_PROFILE_SAMPLE_GAP_KM = 2.5
MIN_BLOCK_CONFIDENCE_MARGIN_M = 15.0


@dataclass(slots=True, frozen=True)
class TerrainProfilePoint:
    """Single elevation sample along the great-circle path from observer to aircraft."""

    distance_km: float
    elevation_m: float | None
    latitude: float | None = None
    longitude: float | None = None
    resolution_m: float | None = None


@dataclass(slots=True, frozen=True)
class TerrainProfileData:
    """Terrain profile container with explicit data version and quality metadata."""

    points: tuple[TerrainProfilePoint, ...]
    data_version: str = "unknown"
    quality: str = "missing"  # "verified", "coarse", "unreliable", "missing"
    resolution_m: float | None = None
    source: str = "none"


@dataclass(slots=True, frozen=True)
class TerrainLineOfSightResult:
    """Explainable geometric terrain line-of-sight decision."""

    status: str  # "clear", "blocked", "unknown"
    reason_code: str
    explanation: str
    terrain_data_version: str
    terrain_quality: str
    horizontal_distance_km: float | None
    observer_elevation_m: float | None
    aircraft_altitude_m: float | None
    min_clearance_m: float | None = None
    max_obstruction_m: float | None = None
    blocking_distance_km: float | None = None
    blocking_terrain_elevation_m: float | None = None
    blocking_ray_height_m: float | None = None
    earth_curvature_drop_at_target_m: float | None = None
    elevation_angle_deg: float | None = None
    sample_count: int = 0
    max_gap_km: float | None = None
    visual_conditions_included: bool = False
    scope: str = "geometric_terrain_and_earth_curvature_only"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "explanation": self.explanation,
            "terrain_data_version": self.terrain_data_version,
            "terrain_quality": self.terrain_quality,
            "horizontal_distance_km": self.horizontal_distance_km,
            "observer_elevation_m": self.observer_elevation_m,
            "aircraft_altitude_m": self.aircraft_altitude_m,
            "min_clearance_m": self.min_clearance_m,
            "max_obstruction_m": self.max_obstruction_m,
            "blocking_distance_km": self.blocking_distance_km,
            "blocking_terrain_elevation_m": self.blocking_terrain_elevation_m,
            "blocking_ray_height_m": self.blocking_ray_height_m,
            "earth_curvature_drop_at_target_m": self.earth_curvature_drop_at_target_m,
            "elevation_angle_deg": self.elevation_angle_deg,
            "sample_count": self.sample_count,
            "max_gap_km": self.max_gap_km,
            "visual_conditions_included": self.visual_conditions_included,
            "scope": self.scope,
        }


def _finite(value: Any) -> float | None:
    try:
        if value is None:
            return None
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def earth_curvature_drop_m(distance_km: float, *, use_refraction: bool = True) -> float:
    """Return apparent vertical drop in meters due to Earth curvature over distance_km."""
    d_m = max(0.0, float(distance_km)) * 1000.0
    radius_m = EFFECTIVE_EARTH_RADIUS_M if use_refraction else EARTH_RADIUS_M
    return (d_m * d_m) / (2.0 * radius_m)


def geometric_elevation_angle_deg(
    observer_elevation_m: float,
    aircraft_altitude_m: float,
    horizontal_distance_km: float,
    *,
    use_refraction: bool = True,
) -> float:
    """Compute geometric elevation angle from observer eye height to aircraft."""
    d_m = max(1.0, float(horizontal_distance_km) * 1000.0)
    obs_m = float(observer_elevation_m) + OBSERVER_EYE_HEIGHT_M
    drop_m = earth_curvature_drop_m(horizontal_distance_km, use_refraction=use_refraction)
    apparent_delta_m = (float(aircraft_altitude_m) - drop_m) - obs_m
    return math.degrees(math.atan2(apparent_delta_m, d_m))


def evaluate_terrain_line_of_sight(
    *,
    observer_elevation_m: float | None,
    aircraft_altitude_m: float | None,
    horizontal_distance_km: float | None = None,
    observer_lat: float | None = None,
    observer_lon: float | None = None,
    aircraft_lat: float | None = None,
    aircraft_lon: float | None = None,
    profile: TerrainProfileData | Sequence[TerrainProfilePoint | dict[str, Any]] | None = None,
    altitude_uncertainty_m: float = 75.0,
    use_refraction: bool = True,
) -> TerrainLineOfSightResult:
    """Evaluate geometric terrain line of sight between observer and aircraft.

    Never returns 'blocked' unless terrain data is verified, sufficiently dense,
    and the obstruction exceeds the line-of-sight ray by at least the combined
    vertical uncertainty margin.
    """
    obs_elev = _finite(observer_elevation_m)
    ac_alt = _finite(aircraft_altitude_m)
    dist_km = _finite(horizontal_distance_km)
    if dist_km is None and None not in (observer_lat, observer_lon, aircraft_lat, aircraft_lon):
        lat1, lon1 = _finite(observer_lat), _finite(observer_lon)
        lat2, lon2 = _finite(aircraft_lat), _finite(aircraft_lon)
        if None not in (lat1, lon1, lat2, lon2):
            dist_km = haversine_km(float(lat1), float(lon1), float(lat2), float(lon2))

    if isinstance(profile, TerrainProfileData):
        data_version = str(profile.data_version or "unknown")
        quality = str(profile.quality or "missing").lower().strip()
        profile_res_m = _finite(profile.resolution_m)
        raw_points: Iterable[Any] = profile.points
    elif profile is not None:
        data_version = "inline-profile-v1"
        quality = "verified"
        profile_res_m = None
        raw_points = profile
    else:
        data_version = "none"
        quality = "missing"
        profile_res_m = None
        raw_points = ()

    if obs_elev is None or not (OBSERVER_ELEVATION_MIN_M <= obs_elev <= OBSERVER_ELEVATION_MAX_M):
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_OBSERVER_ELEVATION",
            explanation="Observer terrain elevation is missing or outside valid terrestrial bounds.",
            terrain_data_version=data_version,
            terrain_quality=quality if quality != "verified" else "missing_observer_elevation",
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
        )

    if ac_alt is None or not (AIRCRAFT_ALTITUDE_MIN_M <= ac_alt <= AIRCRAFT_ALTITUDE_MAX_M):
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_AIRCRAFT_ALTITUDE",
            explanation="Aircraft altitude is missing or outside physical bounds; terrain LOS cannot be determined.",
            terrain_data_version=data_version,
            terrain_quality=quality,
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
        )

    if dist_km is None or dist_km < 0.0:
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_DISTANCE",
            explanation="Horizontal distance between observer and aircraft is unavailable.",
            terrain_data_version=data_version,
            terrain_quality=quality,
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
        )

    target_drop_m = earth_curvature_drop_m(dist_km, use_refraction=use_refraction)
    elev_angle_deg = geometric_elevation_angle_deg(
        obs_elev,
        ac_alt,
        dist_km,
        use_refraction=use_refraction,
    )

    if quality in {"missing", "none", "unavailable"}:
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_MISSING_DEM",
            explanation="Terrain elevation profile is unavailable; line of sight is recorded as unknown.",
            terrain_data_version=data_version,
            terrain_quality="missing",
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
        )

    if quality in {"coarse", "unreliable", "degraded"}:
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code=f"TERRAIN_UNKNOWN_{quality.upper()}_DATA",
            explanation=f"Terrain data quality is '{quality}'; refusing to claim blocked or clear line of sight.",
            terrain_data_version=data_version,
            terrain_quality=quality,
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
        )

    if profile_res_m is not None and profile_res_m > MAX_VERIFIED_RESOLUTION_M:
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_COARSE_RESOLUTION",
            explanation=(
                f"Terrain DEM resolution {profile_res_m:.0f}m exceeds {MAX_VERIFIED_RESOLUTION_M:.0f}m "
                "verified line-of-sight threshold."
            ),
            terrain_data_version=data_version,
            terrain_quality="coarse",
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
        )

    parsed_points: list[TerrainProfilePoint] = []
    for item in raw_points:
        if isinstance(item, TerrainProfilePoint):
            pt = item
        elif isinstance(item, dict):
            pt = TerrainProfilePoint(
                distance_km=_finite(item.get("distance_km")) or 0.0,
                elevation_m=_finite(item.get("elevation_m")),
                latitude=_finite(item.get("latitude")),
                longitude=_finite(item.get("longitude")),
                resolution_m=_finite(item.get("resolution_m")),
            )
        else:
            continue
        if pt.elevation_m is None or not (OBSERVER_ELEVATION_MIN_M <= pt.elevation_m <= OBSERVER_ELEVATION_MAX_M):
            return TerrainLineOfSightResult(
                status="unknown",
                reason_code="TERRAIN_UNKNOWN_INCOMPLETE_PROFILE",
                explanation="Terrain profile contains missing or out-of-bounds sample elevations.",
                terrain_data_version=data_version,
                terrain_quality="unreliable",
                horizontal_distance_km=dist_km,
                observer_elevation_m=obs_elev,
                aircraft_altitude_m=ac_alt,
                earth_curvature_drop_at_target_m=round(target_drop_m, 2),
                elevation_angle_deg=round(elev_angle_deg, 3),
            )
        if pt.resolution_m is not None and pt.resolution_m > MAX_VERIFIED_RESOLUTION_M:
            return TerrainLineOfSightResult(
                status="unknown",
                reason_code="TERRAIN_UNKNOWN_COARSE_SAMPLE",
                explanation=(
                    f"Terrain profile sample resolution {pt.resolution_m:.0f}m is too coarse "
                    f"(>{MAX_VERIFIED_RESOLUTION_M:.0f}m) for authoritative obstruction checks."
                ),
                terrain_data_version=data_version,
                terrain_quality="coarse",
                horizontal_distance_km=dist_km,
                observer_elevation_m=obs_elev,
                aircraft_altitude_m=ac_alt,
                earth_curvature_drop_at_target_m=round(target_drop_m, 2),
                elevation_angle_deg=round(elev_angle_deg, 3),
            )
        parsed_points.append(pt)

    parsed_points.sort(key=lambda p: p.distance_km)
    if dist_km <= 0.35:
        # Immediate overhead/local vicinity (<350 m horizontal)
        if ac_alt + altitude_uncertainty_m >= obs_elev:
            return TerrainLineOfSightResult(
                status="clear",
                reason_code="TERRAIN_CLEAR_IMMEDIATE_VICINITY",
                explanation="Aircraft is within immediate horizontal range above observer elevation.",
                terrain_data_version=data_version,
                terrain_quality=quality,
                horizontal_distance_km=dist_km,
                observer_elevation_m=obs_elev,
                aircraft_altitude_m=ac_alt,
                min_clearance_m=round(ac_alt - obs_elev, 2),
                max_obstruction_m=0.0,
                earth_curvature_drop_at_target_m=round(target_drop_m, 2),
                elevation_angle_deg=round(elev_angle_deg, 3),
                sample_count=len(parsed_points),
                max_gap_km=0.0,
            )

    if len(parsed_points) < 2:
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_SPARSE_PROFILE",
            explanation="Fewer than two terrain profile samples are available along the sight line.",
            terrain_data_version=data_version,
            terrain_quality="coarse",
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
            sample_count=len(parsed_points),
        )

    distances = [0.0] + [max(0.0, min(dist_km, p.distance_km)) for p in parsed_points] + [dist_km]
    max_gap_km = max(b - a for a, b in zip(distances, distances[1:]))
    if max_gap_km > MAX_PROFILE_SAMPLE_GAP_KM:
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_PROFILE_GAP",
            explanation=(
                f"Maximum terrain sample spacing {max_gap_km:.2f} km exceeds "
                f"{MAX_PROFILE_SAMPLE_GAP_KM:.2f} km verified profile density threshold."
            ),
            terrain_data_version=data_version,
            terrain_quality="coarse",
            horizontal_distance_km=dist_km,
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
            sample_count=len(parsed_points),
            max_gap_km=round(max_gap_km, 3),
        )

    obs_eye_m = obs_elev + OBSERVER_EYE_HEIGHT_M
    effective_target_m = ac_alt - target_drop_m
    uncertainty_margin_m = max(MIN_BLOCK_CONFIDENCE_MARGIN_M, float(altitude_uncertainty_m or 0.0) * 0.35)

    # Check if aircraft itself is below the Earth curvature horizon relative to sea/observer plane
    min_clearance_m = math.inf
    max_obstruction_m = 0.0
    blocking_dist_km: float | None = None
    blocking_terrain_m: float | None = None
    blocking_ray_m: float | None = None

    for pt in parsed_points:
        d_i = max(0.0, min(dist_km, float(pt.distance_km)))
        if d_i <= 0.05 or abs(dist_km - d_i) <= 0.05:
            continue
        fraction = d_i / max(dist_km, 1e-6)
        # In the tangent-plane frame at the observer, the straight LOS ray has height:
        ray_tangent_m = obs_eye_m + fraction * (effective_target_m - obs_eye_m)
        # Convert ray height back to local MSL at distance d_i by adding the curvature drop at d_i:
        drop_i_m = earth_curvature_drop_m(d_i, use_refraction=use_refraction)
        ray_local_msl_m = ray_tangent_m + drop_i_m
        terrain_msl_m = float(pt.elevation_m)
        clearance_m = ray_local_msl_m - terrain_msl_m
        if clearance_m < min_clearance_m:
            min_clearance_m = clearance_m
            if clearance_m < 0.0:
                max_obstruction_m = -clearance_m
                blocking_dist_km = d_i
                blocking_terrain_m = terrain_msl_m
                blocking_ray_m = ray_local_msl_m

    if min_clearance_m is math.inf:
        min_clearance_m = (effective_target_m - obs_eye_m)

    # Check if blocked beyond uncertainty margin
    if min_clearance_m < -uncertainty_margin_m:
        return TerrainLineOfSightResult(
            status="blocked",
            reason_code="TERRAIN_BLOCKED_RIDGE_OBSTRUCTION",
            explanation=(
                f"Terrain ridge ({blocking_terrain_m:.0f}m MSL at {blocking_dist_km:.2f} km) "
                f"exceeds geometric line-of-sight ray ({blocking_ray_m:.0f}m MSL including Earth curvature) "
                f"by {max_obstruction_m:.1f}m."
            ),
            terrain_data_version=data_version,
            terrain_quality="verified",
            horizontal_distance_km=round(dist_km, 3),
            observer_elevation_m=round(obs_elev, 2),
            aircraft_altitude_m=round(ac_alt, 2),
            min_clearance_m=round(min_clearance_m, 2),
            max_obstruction_m=round(max_obstruction_m, 2),
            blocking_distance_km=round(blocking_dist_km or 0.0, 3),
            blocking_terrain_elevation_m=round(blocking_terrain_m or 0.0, 2),
            blocking_ray_height_m=round(blocking_ray_m or 0.0, 2),
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
            sample_count=len(parsed_points),
            max_gap_km=round(max_gap_km, 3),
        )

    if min_clearance_m < 0.0:
        # Inside the vertical uncertainty band: do not falsely claim blocked or clear
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_WITHIN_UNCERTAINTY_MARGIN",
            explanation=(
                f"Geometric ray grazes terrain within uncertainty margin "
                f"(obstruction {max_obstruction_m:.1f}m <= {uncertainty_margin_m:.1f}m margin)."
            ),
            terrain_data_version=data_version,
            terrain_quality="verified",
            horizontal_distance_km=round(dist_km, 3),
            observer_elevation_m=round(obs_elev, 2),
            aircraft_altitude_m=round(ac_alt, 2),
            min_clearance_m=round(min_clearance_m, 2),
            max_obstruction_m=round(max_obstruction_m, 2),
            blocking_distance_km=round(blocking_dist_km or 0.0, 3),
            blocking_terrain_elevation_m=round(blocking_terrain_m or 0.0, 2),
            blocking_ray_height_m=round(blocking_ray_m or 0.0, 2),
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
            sample_count=len(parsed_points),
            max_gap_km=round(max_gap_km, 3),
        )

    if effective_target_m < obs_eye_m - uncertainty_margin_m and min_clearance_m <= 0.0:
        return TerrainLineOfSightResult(
            status="blocked",
            reason_code="TERRAIN_BLOCKED_EARTH_CURVATURE_HORIZON",
            explanation=(
                f"Aircraft altitude ({ac_alt:.0f}m) lies below the geometric Earth-curvature "
                f"horizon drop ({target_drop_m:.0f}m) at {dist_km:.1f} km."
            ),
            terrain_data_version=data_version,
            terrain_quality="verified",
            horizontal_distance_km=round(dist_km, 3),
            observer_elevation_m=round(obs_elev, 2),
            aircraft_altitude_m=round(ac_alt, 2),
            min_clearance_m=round(min_clearance_m, 2),
            max_obstruction_m=round(max(0.0, -min_clearance_m), 2),
            earth_curvature_drop_at_target_m=round(target_drop_m, 2),
            elevation_angle_deg=round(elev_angle_deg, 3),
            sample_count=len(parsed_points),
            max_gap_km=round(max_gap_km, 3),
        )

    return TerrainLineOfSightResult(
        status="clear",
        reason_code="TERRAIN_CLEAR_VERIFIED_PROFILE",
        explanation=(
            f"Geometric line of sight is clear across {len(parsed_points)} terrain profile samples "
            f"(minimum vertical clearance {min_clearance_m:.1f}m including Earth curvature; "
            "clouds, haze, buildings and visual conditions are evaluated separately)."
        ),
        terrain_data_version=data_version,
        terrain_quality="verified",
        horizontal_distance_km=round(dist_km, 3),
        observer_elevation_m=round(obs_elev, 2),
        aircraft_altitude_m=round(ac_alt, 2),
        min_clearance_m=round(min_clearance_m, 2),
        max_obstruction_m=0.0,
        earth_curvature_drop_at_target_m=round(target_drop_m, 2),
        elevation_angle_deg=round(elev_angle_deg, 3),
        sample_count=len(parsed_points),
        max_gap_km=round(max_gap_km, 3),
    )


OPEN_METEO_DEM_VERSION = "open-meteo-copernicus-dem-glo90-90m"
OPEN_METEO_DEM_RESOLUTION_M = 90.0
MAX_OPEN_METEO_PROFILE_DISTANCE_KM = 60.0
TERRAIN_CACHE_TTL_S = 600.0


def great_circle_sample_points(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    *,
    step_km: float = 1.2,
    min_points: int = 5,
    max_points: int = 49,
) -> list[tuple[float, float, float]]:
    """Return spherical great-circle `(distance_km, lat_deg, lon_deg)` samples."""
    total_km = haversine_km(float(lat1), float(lon1), float(lat2), float(lon2))
    if total_km <= 1e-6:
        return [(0.0, float(lat1), float(lon1))]

    segments = max(max(1, int(min_points) - 1), min(int(max_points) - 1, math.ceil(total_km / max(0.25, float(step_km)))))
    phi1 = math.radians(float(lat1))
    lam1 = math.radians(float(lon1))
    phi2 = math.radians(float(lat2))
    lam2 = math.radians(float(lon2))

    x1 = math.cos(phi1) * math.cos(lam1)
    y1 = math.cos(phi1) * math.sin(lam1)
    z1 = math.sin(phi1)
    x2 = math.cos(phi2) * math.cos(lam2)
    y2 = math.cos(phi2) * math.sin(lam2)
    z2 = math.sin(phi2)

    dot = max(-1.0, min(1.0, x1 * x2 + y1 * y2 + z1 * z2))
    omega = math.acos(dot)
    sin_omega = math.sin(omega)

    samples: list[tuple[float, float, float]] = []
    for i in range(segments + 1):
        frac = i / segments
        if sin_omega < 1e-9:
            lat_i = float(lat1) + frac * (float(lat2) - float(lat1))
            lon_i = float(lon1) + frac * (float(lon2) - float(lon1))
        else:
            a = math.sin((1.0 - frac) * omega) / sin_omega
            b = math.sin(frac * omega) / sin_omega
            x = a * x1 + b * x2
            y = a * y1 + b * y2
            z = a * z1 + b * z2
            lat_i = math.degrees(math.atan2(z, math.hypot(x, y)))
            lon_i = math.degrees(math.atan2(y, x))
        samples.append((round(total_km * frac, 4), lat_i, lon_i))
    return samples


async def fetch_open_meteo_terrain_profile(
    observer_lat: float,
    observer_lon: float,
    target_lat: float,
    target_lon: float,
    *,
    elevation_url: str | None = None,
    timeout_s: float | None = None,
    client: Any | None = None,
) -> TerrainProfileData:
    """Fetch a distance-only elevation profile from Open-Meteo (Copernicus DEM GLO-90).

    Intended strictly for bounded optional background enrichment; never awaited on
    the five-second alert-critical path. Raw observer/target coordinates are NOT
    stored in the returned TerrainProfilePoint objects.
    """
    from app.aircraft.providers import get_http_client
    from app.config import settings
    from app.intelligence.open_meteo_guard_v62 import (
        is_open_meteo_rate_limited,
        record_open_meteo_429,
        record_open_meteo_ok,
    )

    if is_open_meteo_rate_limited(extra=True):
        return TerrainProfileData(
            points=(),
            data_version=OPEN_METEO_DEM_VERSION,
            quality="unreliable",
            resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
            source="open-meteo-elevation",
        )

    total_km = haversine_km(float(observer_lat), float(observer_lon), float(target_lat), float(target_lon))
    if total_km > MAX_OPEN_METEO_PROFILE_DISTANCE_KM:
        return TerrainProfileData(
            points=(),
            data_version=OPEN_METEO_DEM_VERSION,
            quality="missing",
            resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
            source="open-meteo-elevation",
        )

    samples = great_circle_sample_points(observer_lat, observer_lon, target_lat, target_lon)
    url = (elevation_url or settings.open_meteo_elevation_url).strip()
    eff_timeout = max(0.5, min(3.5, float(timeout_s if timeout_s is not None else settings.photography_http_timeout_seconds)))
    params = {
        "latitude": ",".join(f"{lat:.5f}" for _, lat, _ in samples),
        "longitude": ",".join(f"{lon:.5f}" for _, _, lon in samples),
    }

    try:
        if client is not None:
            response = await client.get(url, params=params)
        else:
            response = await (await get_http_client()).get(url, params=params, timeout=eff_timeout)
        if response.status_code == 429:
            record_open_meteo_429(response.headers.get("Retry-After"))
            raise RuntimeError("open_meteo_elevation_rate_limited_429")
        if response.status_code != 200:
            raise RuntimeError(f"open_meteo_elevation_http_{response.status_code}")
        record_open_meteo_ok()
        payload = response.json() or {}
        elevations = payload.get("elevation")
        if not isinstance(elevations, list) or len(elevations) != len(samples):
            return TerrainProfileData(
                points=(),
                data_version=OPEN_METEO_DEM_VERSION,
                quality="unreliable",
                resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
                source="open-meteo-elevation",
            )
        points: list[TerrainProfilePoint] = []
        for (dist_km, _, _), raw_elev in zip(samples, elevations):
            elev_m = _finite(raw_elev)
            if elev_m is None or not (OBSERVER_ELEVATION_MIN_M <= elev_m <= OBSERVER_ELEVATION_MAX_M):
                return TerrainProfileData(
                    points=(),
                    data_version=OPEN_METEO_DEM_VERSION,
                    quality="unreliable",
                    resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
                    source="open-meteo-elevation",
                )
            points.append(
                TerrainProfilePoint(
                    distance_km=dist_km,
                    elevation_m=round(elev_m, 2),
                    latitude=None,
                    longitude=None,
                    resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
                )
            )
        return TerrainProfileData(
            points=tuple(points),
            data_version=OPEN_METEO_DEM_VERSION,
            quality="verified",
            resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
            source="open-meteo-elevation",
        )
    except Exception:
        return TerrainProfileData(
            points=(),
            data_version=OPEN_METEO_DEM_VERSION,
            quality="unreliable",
            resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
            source="open-meteo-elevation",
        )


def _terrain_cache_key(
    observer_lat: float,
    observer_lon: float,
    target_lat: float,
    target_lon: float,
) -> tuple[str, float, float, float, float]:
    return (
        "terrain_los_v6",
        round(float(observer_lat), 3),
        round(float(observer_lon), 3),
        round(float(target_lat), 2),
        round(float(target_lon), 2),
    )


def _default_terrain_cache() -> Any:
    from app.worker.optional_work import terrain_dem_cache

    return terrain_dem_cache


def evaluate_cached_terrain_los(
    *,
    observer_lat: float | None,
    observer_lon: float | None,
    observer_elevation_m: float | None,
    aircraft_lat: float | None,
    aircraft_lon: float | None,
    aircraft_altitude_m: float | None,
    cache: Any | None = None,
    trigger_fetch: bool = True,
    altitude_uncertainty_m: float = 75.0,
) -> TerrainLineOfSightResult:
    """Non-blocking terrain LOS lookup backed by bounded `terrain_dem_cache`.

    Never awaits network I/O. Returns `unknown` until a verified DEM profile is
    present in cache (or immediately evaluates local overhead vicinity <= 0.35 km).
    """
    obs_lat = _finite(observer_lat)
    obs_lon = _finite(observer_lon)
    ac_lat = _finite(aircraft_lat)
    ac_lon = _finite(aircraft_lon)
    obs_elev = _finite(observer_elevation_m)
    ac_alt = _finite(aircraft_altitude_m)

    if None in (obs_lat, obs_lon, ac_lat, ac_lon) or obs_elev is None or ac_alt is None:
        return evaluate_terrain_line_of_sight(
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            aircraft_lat=ac_lat,
            aircraft_lon=ac_lon,
            profile=None,
            altitude_uncertainty_m=altitude_uncertainty_m,
        )

    dist_km = haversine_km(float(obs_lat), float(obs_lon), float(ac_lat), float(ac_lon))
    if dist_km <= 0.35:
        local_profile = TerrainProfileData(
            points=(
                TerrainProfilePoint(distance_km=0.0, elevation_m=obs_elev, resolution_m=OPEN_METEO_DEM_RESOLUTION_M),
                TerrainProfilePoint(distance_km=round(dist_km, 3), elevation_m=obs_elev, resolution_m=OPEN_METEO_DEM_RESOLUTION_M),
            ),
            data_version=OPEN_METEO_DEM_VERSION,
            quality="verified",
            resolution_m=OPEN_METEO_DEM_RESOLUTION_M,
            source="observer-immediate-vicinity",
        )
        return evaluate_terrain_line_of_sight(
            observer_elevation_m=obs_elev,
            aircraft_altitude_m=ac_alt,
            horizontal_distance_km=dist_km,
            profile=local_profile,
            altitude_uncertainty_m=altitude_uncertainty_m,
        )

    if dist_km > MAX_OPEN_METEO_PROFILE_DISTANCE_KM:
        drop_m = earth_curvature_drop_m(dist_km)
        angle_deg = geometric_elevation_angle_deg(obs_elev, ac_alt, dist_km)
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_OUTSIDE_DEM_RANGE",
            explanation=(
                f"Aircraft distance {dist_km:.1f} km exceeds {MAX_OPEN_METEO_PROFILE_DISTANCE_KM:.0f} km "
                "high-density DEM profile range; line of sight is recorded as unknown."
            ),
            terrain_data_version=OPEN_METEO_DEM_VERSION,
            terrain_quality="missing",
            horizontal_distance_km=round(dist_km, 3),
            observer_elevation_m=round(obs_elev, 2),
            aircraft_altitude_m=round(ac_alt, 2),
            earth_curvature_drop_at_target_m=round(drop_m, 2),
            elevation_angle_deg=round(angle_deg, 3),
        )

    eff_cache = _default_terrain_cache() if cache is None else cache
    if cache is None or eff_cache is _default_terrain_cache():
        from .terrain_horizon_v61 import (
            MOBILITY_BUFFER_KM,
            cached_horizon_mask,
            check_horizon_mask_los,
            schedule_horizon_mask_warmup,
        )

        mask = cached_horizon_mask(float(obs_lat), float(obs_lon))
        if mask is not None and dist_km <= 45.0:
            blocked, clearance_deg, obs_dist = check_horizon_mask_los(
                mask,
                observer_lat=float(obs_lat),
                observer_lon=float(obs_lon),
                aircraft_lat=float(ac_lat),
                aircraft_lon=float(ac_lon),
                aircraft_altitude_m=float(ac_alt),
                horizontal_distance_km=dist_km,
                observer_elevation_m=obs_elev,
                altitude_uncertainty_m=float(altitude_uncertainty_m),
            )
            # Only treat a clear result from the single-tuple horizon mask as
            # authoritative when the full cumulative profile was evaluated or the
            # single global peak lies closer than the aircraft (and outside the
            # 2 km mobility buffer). Otherwise fall back to the DEM path profile.
            can_fast_clear = bool(
                mask.sector_profiles is not None
                or (obs_dist >= MOBILITY_BUFFER_KM and dist_km > obs_dist)
            )
            if blocked or can_fast_clear:
                drop_m = earth_curvature_drop_m(dist_km)
                angle_deg = geometric_elevation_angle_deg(obs_elev, ac_alt, dist_km)
                return TerrainLineOfSightResult(
                    status="blocked" if blocked else "clear",
                    reason_code="TERRAIN_BLOCKED_HORIZON_MASK" if blocked else "TERRAIN_CLEAR_HORIZON_MASK",
                    explanation=(
                        f"Precomputed 360° DEM horizon mask blocked sightline at {obs_dist:.1f} km (clearance {clearance_deg:.2f}°)."
                        if blocked
                        else f"Precomputed 360° DEM horizon mask clear (clearance {clearance_deg:+.2f}°, 2 km mobility buffer active)."
                    ),
                    terrain_data_version=mask.source,
                    terrain_quality="verified",
                    horizontal_distance_km=round(dist_km, 3),
                    observer_elevation_m=round(obs_elev, 2),
                    aircraft_altitude_m=round(ac_alt, 2),
                    earth_curvature_drop_at_target_m=round(drop_m, 2),
                    elevation_angle_deg=round(angle_deg, 3),
                )
            if trigger_fetch and mask.sector_profiles is None:
                schedule_horizon_mask_warmup(float(obs_lat), float(obs_lon))
        elif trigger_fetch:
            schedule_horizon_mask_warmup(float(obs_lat), float(obs_lon))

    key = _terrain_cache_key(float(obs_lat), float(obs_lon), float(ac_lat), float(ac_lon))
    profile: TerrainProfileData | None = None
    if trigger_fetch:
        profile = eff_cache.get(
            key,
            lambda olat=float(obs_lat), olon=float(obs_lon), tlat=float(ac_lat), tlon=float(ac_lon): fetch_open_meteo_terrain_profile(
                olat, olon, tlat, tlon
            ),
            default=None,
            ttl=TERRAIN_CACHE_TTL_S,
        )
    else:
        entry = getattr(eff_cache, "entries", {}).get(key)
        if entry and entry[0] > time.monotonic():
            profile = entry[1]

    if profile is None:
        drop_m = earth_curvature_drop_m(dist_km)
        angle_deg = geometric_elevation_angle_deg(obs_elev, ac_alt, dist_km)
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_PROFILE_PENDING" if trigger_fetch else "TERRAIN_UNKNOWN_NOT_REQUESTED",
            explanation=(
                "Cached DEM elevation profile refresh is pending in background; refusing to guess line of sight."
                if trigger_fetch
                else "Terrain DEM profile not fetched for non-qualifying distant traffic; recorded as unknown."
            ),
            terrain_data_version=f"{OPEN_METEO_DEM_VERSION}:pending" if trigger_fetch else "UNAVAILABLE",
            terrain_quality="missing",
            horizontal_distance_km=round(dist_km, 3),
            observer_elevation_m=round(obs_elev, 2),
            aircraft_altitude_m=round(ac_alt, 2),
            earth_curvature_drop_at_target_m=round(drop_m, 2),
            elevation_angle_deg=round(angle_deg, 3),
        )

    return evaluate_terrain_line_of_sight(
        observer_elevation_m=obs_elev,
        aircraft_altitude_m=ac_alt,
        horizontal_distance_km=dist_km,
        profile=profile,
        altitude_uncertainty_m=altitude_uncertainty_m,
    )


def evaluate_pass_terrain_visibility(
    *,
    observer_lat: float | None,
    observer_lon: float | None,
    observer_elevation_m: float | None,
    aircraft_lat: float | None,
    aircraft_lon: float | None,
    aircraft_altitude_m: float | None,
    prediction: Any | None = None,
    alert_radius_km: float | None = None,
    cache: Any | None = None,
    trigger_fetch: bool = True,
    altitude_uncertainty_m: float | None = None,
) -> TerrainLineOfSightResult:
    """Evaluate geometric terrain visibility for a predicted observer pass.

    Protects genuine passes by evaluating the predicted CPA point (plus current
    and radius-entry points inside `alert_radius_km` when distinct):
    - If ANY in-radius anchor is geometrically `clear`, returns `clear` so an
      aircraft currently behind a distant foothill that emerges into view at CPA
      (or enters the alert radius in clear view) is NEVER falsely suppressed.
    - Returns `blocked` ONLY when ALL evaluated in-radius pass anchors are proven
      `blocked` by verified DEM (`<= 180m`, `<= 2.5km` spacing) beyond the
      vertical uncertainty margin.
    - Returns `unknown` whenever any required DEM profile or altitude is missing,
      pending, coarse, sparse, or within uncertainty.
    """
    alt_unc = (
        _finite(altitude_uncertainty_m)
        if altitude_uncertainty_m is not None
        else (_finite(getattr(prediction, "altitude_uncertainty_m", None)) or 75.0)
    )
    eff_cache = _default_terrain_cache() if cache is None else cache
    ac_lat = _finite(aircraft_lat)
    ac_lon = _finite(aircraft_lon)
    ac_alt = _finite(aircraft_altitude_m)
    obs_lat = _finite(observer_lat)
    obs_lon = _finite(observer_lon)
    radius_km = _finite(alert_radius_km)

    enters_radius = bool(prediction is not None and getattr(prediction, "enters_alert_radius", False))
    if not enters_radius or None in (obs_lat, obs_lon):
        return evaluate_cached_terrain_los(
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            observer_elevation_m=observer_elevation_m,
            aircraft_lat=ac_lat,
            aircraft_lon=ac_lon,
            aircraft_altitude_m=ac_alt,
            cache=eff_cache,
            trigger_fetch=trigger_fetch,
            altitude_uncertainty_m=alt_unc,
        )

    path = list(getattr(prediction, "path", None) or ())
    cpa_t = _finite(getattr(prediction, "time_to_cpa_s", None))

    cpa_lat, cpa_lon, cpa_alt = ac_lat, ac_lon, ac_alt
    if path and cpa_t is not None and cpa_t > 0.0:
        after = bisect_left(path, cpa_t, key=lambda pt: _finite(getattr(pt, "seconds", None)) or 0.0)
        best_pt = min(path[max(0, after - 1) : after + 1], key=lambda pt: abs((_finite(getattr(pt, "seconds", None)) or 0.0) - cpa_t))
        pt_lat = _finite(getattr(best_pt, "latitude", None))
        pt_lon = _finite(getattr(best_pt, "longitude", None))
        pt_alt = _finite(getattr(best_pt, "altitude_m", None))
        if pt_lat is not None and pt_lon is not None:
            cpa_lat, cpa_lon = pt_lat, pt_lon
            if pt_alt is not None:
                cpa_alt = pt_alt

    cpa_los = evaluate_cached_terrain_los(
        observer_lat=obs_lat,
        observer_lon=obs_lon,
        observer_elevation_m=observer_elevation_m,
        aircraft_lat=cpa_lat,
        aircraft_lon=cpa_lon,
        aircraft_altitude_m=cpa_alt,
        cache=eff_cache,
        trigger_fetch=trigger_fetch,
        altitude_uncertainty_m=alt_unc,
    )
    if cpa_los.status == "clear":
        return cpa_los

    secondary_anchors: list[tuple[float, float, float | None]] = []
    if radius_km is not None and radius_km > 0.0:
        if None not in (ac_lat, ac_lon):
            cur_dist = _finite(getattr(prediction, "current_distance_km", None))
            if cur_dist is None:
                cur_dist = haversine_km(float(obs_lat), float(obs_lon), float(ac_lat), float(ac_lon))
            if cur_dist <= radius_km and None not in (cpa_lat, cpa_lon):
                if haversine_km(float(ac_lat), float(ac_lon), float(cpa_lat), float(cpa_lon)) > 0.5:
                    secondary_anchors.append((float(ac_lat), float(ac_lon), ac_alt))

        if path and None not in (cpa_lat, cpa_lon):
            in_radius_pts = [
                pt
                for pt in path
                if (_finite(getattr(pt, "horizontal_km", None)) or math.inf) <= radius_km
                and _finite(getattr(pt, "latitude", None)) is not None
                and _finite(getattr(pt, "longitude", None)) is not None
            ]
            if in_radius_pts:
                entry_pt = in_radius_pts[0]
                elat = float(entry_pt.latitude)
                elon = float(entry_pt.longitude)
                ealt = _finite(getattr(entry_pt, "altitude_m", None))
                if ealt is None:
                    ealt = ac_alt
                if haversine_km(elat, elon, float(cpa_lat), float(cpa_lon)) > 1.5:
                    if not any(haversine_km(elat, elon, slat, slon) <= 0.75 for slat, slon, _ in secondary_anchors):
                        secondary_anchors.append((elat, elon, ealt))

    secondary_results: list[TerrainLineOfSightResult] = []
    for slat, slon, salt in secondary_anchors:
        res = evaluate_cached_terrain_los(
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            observer_elevation_m=observer_elevation_m,
            aircraft_lat=slat,
            aircraft_lon=slon,
            aircraft_altitude_m=salt,
            cache=eff_cache,
            trigger_fetch=trigger_fetch,
            altitude_uncertainty_m=alt_unc,
        )
        if res.status == "clear":
            return TerrainLineOfSightResult(
                status="clear",
                reason_code="TERRAIN_CLEAR_PARTIAL_IN_RADIUS_PASS",
                explanation=(
                    "Predicted pass has a geometrically clear in-radius sightline segment "
                    f"(clearance {res.min_clearance_m or 0.0:.1f}m at {res.horizontal_distance_km or 0.0:.2f} km; "
                    "clouds, haze, buildings and visual conditions are evaluated separately)."
                ),
                terrain_data_version=res.terrain_data_version,
                terrain_quality=res.terrain_quality,
                horizontal_distance_km=res.horizontal_distance_km,
                observer_elevation_m=res.observer_elevation_m,
                aircraft_altitude_m=res.aircraft_altitude_m,
                min_clearance_m=res.min_clearance_m,
                max_obstruction_m=0.0,
                earth_curvature_drop_at_target_m=res.earth_curvature_drop_at_target_m,
                elevation_angle_deg=res.elevation_angle_deg,
                sample_count=res.sample_count,
                max_gap_km=res.max_gap_km,
                visual_conditions_included=False,
                scope="geometric_terrain_and_earth_curvature_only",
            )
        secondary_results.append(res)

    all_results = [cpa_los, *secondary_results]
    if (
        any(r.status == "blocked" for r in all_results)
        and any(r.reason_code == "TERRAIN_UNKNOWN_PROFILE_PENDING" for r in all_results)
        and all(
            r.status == "blocked" or r.reason_code == "TERRAIN_UNKNOWN_PROFILE_PENDING"
            for r in all_results
        )
    ):
        pending_res = next(
            r for r in all_results if r.reason_code == "TERRAIN_UNKNOWN_PROFILE_PENDING"
        )
        return TerrainLineOfSightResult(
            status="unknown",
            reason_code="TERRAIN_UNKNOWN_CPA_PROFILE_PENDING_AFTER_BLOCKED",
            explanation=(
                "An observed pass anchor is terrain-blocked while a newly projected pass anchor DEM "
                "profile refresh is pending in background; refusing to guess line of sight."
            ),
            terrain_data_version=pending_res.terrain_data_version,
            terrain_quality=pending_res.terrain_quality,
            horizontal_distance_km=pending_res.horizontal_distance_km,
            observer_elevation_m=pending_res.observer_elevation_m,
            aircraft_altitude_m=pending_res.aircraft_altitude_m,
            earth_curvature_drop_at_target_m=pending_res.earth_curvature_drop_at_target_m,
            elevation_angle_deg=pending_res.elevation_angle_deg,
            visual_conditions_included=False,
            scope="geometric_terrain_and_earth_curvature_only",
        )

    if cpa_los.status == "unknown":
        return cpa_los

    for res in secondary_results:
        if res.status == "unknown":
            return res

    return cpa_los


