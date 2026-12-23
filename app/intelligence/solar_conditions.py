"""Deterministic local solar elevation & weather spotting-condition evaluator.

Computes exact solar elevation angle from observer coordinates and UTC time
using the NOAA solar position equations (no external API required), and combines
it with cloud-cover / visibility telemetry to determine whether spotting
conditions are poor (too cloudy or after sunset / before sunrise).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import time
from typing import Any

# Civil twilight threshold: below -6 deg the sky is dark for visual plane spotting.
CIVIL_TWILIGHT_DEG = -6.0
SUNSET_HORIZON_DEG = -0.833
DEFAULT_POOR_CLOUD_COVER_PCT = 80.0
DEFAULT_POOR_VISIBILITY_PROB = 0.28


@dataclass(frozen=True, slots=True)
class SpottingConditionAssessment:
    conditions_poor: bool
    is_dark: bool
    is_twilight: bool
    is_cloudy: bool
    solar_elevation_deg: float
    cloud_cover_pct: float | None
    visibility_prob: float | None
    reasons: tuple[str, ...]
    badge_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "conditions_poor": self.conditions_poor,
            "is_dark": self.is_dark,
            "is_twilight": self.is_twilight,
            "is_cloudy": self.is_cloudy,
            "solar_elevation_deg": self.solar_elevation_deg,
            "cloud_cover_pct": self.cloud_cover_pct,
            "visibility_prob": self.visibility_prob,
            "reasons": list(self.reasons),
            "badge_text": self.badge_text,
        }


def solar_elevation_deg(latitude: float, longitude: float, when_utc: datetime | None = None) -> float:
    """Return solar elevation angle in degrees above horizon (NOAA algorithm)."""
    dt = when_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)

    # Julian Day & Julian Century (J2000.0)
    unix_ts = dt.timestamp()
    jd = unix_ts / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0

    # Geometric mean longitude & anomaly of the Sun (deg)
    l0 = (280.46646 + t * (36000.76983 + 0.0003032 * t)) % 360.0
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    m_rad = math.radians(m)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)

    # Sun equation of center & true longitude
    c = (
        math.sin(m_rad) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2.0 * m_rad) * (0.019993 - 0.000101 * t)
        + math.sin(3.0 * m_rad) * 0.000289
    )
    true_long = l0 + c

    # Apparent longitude & mean/corrected obliquity of ecliptic
    omega = 125.04 - 1934.136 * t
    app_long = true_long - 0.00569 - 0.00478 * math.sin(math.radians(omega))
    mean_obliq = 23.0 + (26.0 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60.0) / 60.0
    obliq_corr = mean_obliq + 0.00256 * math.cos(math.radians(omega))

    # Solar declination
    sin_decl = math.sin(math.radians(obliq_corr)) * math.sin(math.radians(app_long))
    decl = math.asin(max(-1.0, min(1.0, sin_decl)))

    # Equation of time (minutes)
    y = math.tan(math.radians(obliq_corr / 2.0)) ** 2
    l0_rad = math.radians(l0)
    eq_time = 4.0 * math.degrees(
        y * math.sin(2.0 * l0_rad)
        - 2.0 * e * math.sin(m_rad)
        + 4.0 * e * y * math.sin(m_rad) * math.cos(2.0 * l0_rad)
        - 0.5 * y * y * math.sin(4.0 * l0_rad)
        - 1.25 * e * e * math.sin(2.0 * m_rad)
    )

    # True solar time & hour angle
    utc_minutes = dt.hour * 60.0 + dt.minute + dt.second / 60.0 + dt.microsecond / 60_000_000.0
    tst = (utc_minutes + eq_time + 4.0 * float(longitude)) % 1440.0
    hour_angle_deg = tst / 4.0 - 180.0
    if hour_angle_deg < -180.0:
        hour_angle_deg += 360.0

    lat_rad = math.radians(max(-90.0, min(90.0, float(latitude))))
    ha_rad = math.radians(hour_angle_deg)
    cos_zenith = (
        math.sin(lat_rad) * math.sin(decl)
        + math.cos(lat_rad) * math.cos(decl) * math.cos(ha_rad)
    )
    zenith_deg = math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))
    return round(90.0 - zenith_deg, 2)


def evaluate_spotting_conditions(
    latitude: float,
    longitude: float,
    when_utc: datetime | None = None,
    *,
    cloud_cover_pct: float | None = None,
    visibility_prob: float | None = None,
    cloud_threshold_pct: float = DEFAULT_POOR_CLOUD_COVER_PCT,
    darkness_threshold_deg: float = CIVIL_TWILIGHT_DEG,
) -> SpottingConditionAssessment:
    """Assess whether local solar daylight and cloud cover allow visual spotting."""
    elev = solar_elevation_deg(latitude, longitude, when_utc)
    is_dark = elev < float(darkness_threshold_deg)
    is_twilight = (not is_dark) and elev < SUNSET_HORIZON_DEG

    is_cloudy = False
    if cloud_cover_pct is not None and float(cloud_cover_pct) >= float(cloud_threshold_pct):
        is_cloudy = True
    if visibility_prob is not None and float(visibility_prob) <= DEFAULT_POOR_VISIBILITY_PROB:
        is_cloudy = True

    reasons: list[str] = []
    if is_dark:
        reasons.append("dark_night")
    if is_cloudy:
        reasons.append("heavy_clouds")

    conditions_poor = bool(reasons)
    if is_dark and is_cloudy:
        badge = "Poor conditions: Nighttime & heavy clouds"
    elif is_dark:
        badge = "Poor conditions: After sunset / dark sky"
    elif is_cloudy:
        pct_txt = f" ({int(round(float(cloud_cover_pct)))}% clouds)" if cloud_cover_pct is not None else ""
        badge = f"Poor conditions: Heavy cloud cover{pct_txt}"
    elif is_twilight:
        badge = "Twilight lighting"
    else:
        badge = "Good visual conditions"

    return SpottingConditionAssessment(
        conditions_poor=conditions_poor,
        is_dark=is_dark,
        is_twilight=is_twilight,
        is_cloudy=is_cloudy,
        solar_elevation_deg=elev,
        cloud_cover_pct=round(float(cloud_cover_pct), 1) if cloud_cover_pct is not None else None,
        visibility_prob=round(float(visibility_prob), 3) if visibility_prob is not None else None,
        reasons=tuple(reasons),
        badge_text=badge,
    )


def cached_cloud_cover_pct(latitude: float, longitude: float) -> float | None:
    """Read-only non-blocking lookup of cached Open-Meteo/METAR cloud cover if available."""
    try:
        from app.intelligence.weather_visibility_v61 import _CELL_CACHE

        entry = _CELL_CACHE.get((round(float(latitude), 1), round(float(longitude), 1)))
        if not entry or entry[0] <= time.monotonic():
            return None
        snap = entry[1]
        if snap is None:
            return None
        if getattr(snap, "cloud_cover_total_pct", None) is not None:
            return float(snap.cloud_cover_total_pct)
        if getattr(snap, "cloud_cover_low_pct", None) is not None:
            return float(snap.cloud_cover_low_pct)
    except Exception:
        return None
    return None
