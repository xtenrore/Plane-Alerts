"""Plane Alerts v6.1 deterministic manual camera exposure & framing engine.

Replaces legacy v3.4 Auto ISO defaults with an analytical Scene-EV100 manual
exposure solver calibrated against real-world super-telephoto spotting
(Canon EOS R7 APS-C 1.6x + RF 200-800mm f/6.3-9 reference: ~1/2000s baseline
shutter, widest sharp aperture at focal length, lowest clean manual ISO, and
explicit backlit-belly compensation without Auto ISO).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .trajectory import ProjectedPoint, TrajectoryPrediction, bearing_deg

AIRCRAFT_DIMENSIONS: dict[str, tuple[float, float, float]] = {
    "A388": (79.75, 72.72, 24.1), "A359": (64.75, 66.80, 17.1), "A35K": (64.75, 73.79, 17.1),
    "A346": (63.45, 75.36, 17.3), "A333": (60.30, 63.69, 16.8), "A332": (60.30, 58.82, 17.4),
    "A339": (64.00, 63.66, 16.8), "A21N": (35.80, 44.51, 11.8), "A321": (35.80, 44.51, 11.8),
    "A20N": (35.80, 37.57, 11.8), "A320": (35.80, 37.57, 11.8), "A319": (35.80, 33.84, 11.8),
    "B77W": (64.80, 73.86, 18.5), "B772": (60.90, 63.73, 18.5), "B77L": (64.80, 63.73, 18.6),
    "B789": (60.12, 62.81, 17.0), "B788": (60.12, 56.72, 17.0), "B78X": (60.12, 68.28, 17.0),
    "B763": (47.57, 54.94, 15.8), "B752": (38.05, 47.32, 13.6),
    "B748": (68.40, 76.25, 19.4), "B744": (64.44, 70.67, 19.4), "MD11": (51.66, 61.21, 17.6),
    "B38M": (35.92, 39.52, 12.3), "B39M": (35.92, 42.16, 12.3), "B738": (35.79, 39.47, 12.5),
    "B739": (35.79, 42.11, 12.5), "B737": (35.79, 33.63, 12.5),
    "E190": (28.72, 36.24, 10.6), "E195": (28.72, 38.65, 10.6), "BCS3": (35.10, 38.70, 11.5),
    "AT76": (27.05, 27.17, 7.65), "DH8D": (28.42, 32.83, 8.34),
    # Business jets & military transports
    "GLEX": (28.65, 30.30, 7.77), "GL7T": (31.70, 33.88, 8.26), "GL5T": (28.65, 29.50, 7.77),
    "GLF6": (30.36, 30.41, 7.72), "GLF5": (28.50, 29.39, 7.87), "CL60": (19.61, 20.85, 6.30),
    "C68A": (19.38, 18.95, 6.15), "FA7X": (26.21, 23.38, 7.83), "FA8X": (26.29, 24.46, 7.94),
    "PC12": (16.28, 14.40, 4.26),
    "C17": (51.75, 53.04, 16.8), "C5M": (67.89, 75.31, 19.8), "A400": (42.40, 45.10, 14.7),
    "C130": (40.41, 29.79, 11.6), "F16": (9.96, 15.06, 4.9),
}

STANDARD_ISO_STOPS: tuple[int, ...] = (
    100, 125, 160, 200, 250, 320, 400, 500, 640, 800,
    1000, 1250, 1600, 2000, 2500, 3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000, 25600,
)
STANDARD_F_STOPS: tuple[float, ...] = (2.8, 3.2, 3.5, 4.0, 4.5, 5.0, 5.6, 6.3, 7.1, 8.0, 9.0, 10.0, 11.0, 13.0)
SHUTTER_CHOICES: tuple[int, ...] = (160, 200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000, 2500, 3200, 4000, 5000, 6400, 8000)


@dataclass(slots=True)
class CameraGeometry:
    sensor_width_mm: float
    sensor_height_mm: float
    megapixels: float | None
    crop_factor: float


@dataclass(slots=True)
class FrameEstimate:
    focal_mm: float
    frame_width_pct: float
    frame_height_pct: float | None
    clipping_risk: str


@dataclass(slots=True)
class CameraRecommendation:
    mode: str
    shutter_speed: str
    shutter_floor: str
    aperture: str
    iso: str
    exposure_compensation: str
    focal_length: str
    focal_range_mm: tuple[int, int]
    frame_fill_pct: float | None
    clipping_risk: str
    autofocus: str
    burst: str
    stabilization: str
    angular_speed_deg_s: float | None
    best_window_start_s: float | None
    best_window_end_s: float | None
    dynamic_focal: list[tuple[int, int]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    scene_ev100: float | None = None
    solved_iso: int | None = None
    low_light_advisory: str = ""


def geometry_from_profile(camera: Any) -> CameraGeometry:
    sw, sh = getattr(camera, "sensor_width_mm", None), getattr(camera, "sensor_height_mm", None)
    mp, crop = getattr(camera, "sensor_megapixels", None), getattr(camera, "crop_factor", None)
    if sw and sh:
        return CameraGeometry(float(sw), float(sh), float(mp) if mp else None, float(crop or (36.0 / float(sw))))
    fmt = str(getattr(camera, "sensor_format", "") or "").lower()
    model = (str(getattr(camera, "model", "") or "") + " " + str(getattr(camera, "raw_input", "") or "")).lower()
    if "r7" in model:
        return CameraGeometry(22.3, 14.9, float(mp or 32.5), 1.6)
    if "micro" in fmt or "mft" in fmt or "four thirds" in fmt:
        return CameraGeometry(17.3, 13.0, float(mp) if mp else None, 2.0)
    if "aps-c" in fmt or "apsc" in fmt:
        return (
            CameraGeometry(22.3, 14.9, float(mp) if mp else None, 1.6)
            if "canon" in model
            else CameraGeometry(23.5, 15.6, float(mp) if mp else None, 1.5)
        )
    if "1 inch" in fmt or "1-inch" in fmt:
        return CameraGeometry(13.2, 8.8, float(mp) if mp else None, 2.73)
    return CameraGeometry(36.0, 24.0, float(mp) if mp else None, 1.0)


def default_clean_iso_ceiling(geom: CameraGeometry) -> int:
    """Sensor-size-aware clean ISO ceiling before grain degrades aircraft detail."""
    if geom.crop_factor >= 2.3:
        return 1250
    if geom.crop_factor >= 1.85:
        return 2000
    if geom.crop_factor >= 1.35:
        return 3200  # APS-C (Canon EOS R7 / Sony a6700 class)
    return 6400  # Full-frame


def aircraft_dimensions(aircraft_type: str) -> tuple[float, float, float] | None:
    code = (aircraft_type or "").upper().strip()
    if not code:
        return None
    if code in AIRCRAFT_DIMENSIONS:
        return AIRCRAFT_DIMENSIONS[code]
    for key, dims in AIRCRAFT_DIMENSIONS.items():
        if code.startswith(key[:3]):
            return dims
    return None


def frame_occupancy(
    sensor_width_mm: float,
    sensor_height_mm: float,
    focal_mm: float,
    distance_km: float,
    wingspan_m: float,
    length_m: float | None = None,
) -> FrameEstimate:
    if (
        not all(math.isfinite(v) for v in (sensor_width_mm, sensor_height_mm, focal_mm, distance_km, wingspan_m))
        or min(sensor_width_mm, sensor_height_mm, focal_mm, wingspan_m) <= 0
        or distance_km < 0
    ):
        raise ValueError("positive geometry values required")
    effective_distance_km = max(float(distance_km), 1e-3)
    distance_m = effective_distance_km * 1000.0
    width_pct = 100.0 * (focal_mm * wingspan_m / distance_m) / sensor_width_mm
    height_pct = 100.0 * (focal_mm * length_m / distance_m) / sensor_height_mm if length_m else None
    extent = max(width_pct, height_pct or 0.0)
    risk = "High" if extent >= 94 else "Moderate" if extent >= 84 else "Low"
    return FrameEstimate(focal_mm, max(0.0, width_pct), max(0.0, height_pct) if height_pct is not None else None, risk)


def focal_for_fill(sensor_width_mm: float, distance_km: float, wingspan_m: float, target_fill: float = 0.70) -> float:
    if not math.isfinite(distance_km) or distance_km <= 0 or wingspan_m <= 0:
        return 0.0
    return target_fill * sensor_width_mm * distance_km * 1000.0 / wingspan_m


def angular_speed_deg_s(
    observer_lat: float,
    observer_lon: float,
    point: ProjectedPoint,
    next_point: ProjectedPoint | None,
) -> float | None:
    if next_point is None or next_point.seconds <= point.seconds:
        return None
    az1 = bearing_deg(observer_lat, observer_lon, point.latitude, point.longitude)
    az2 = bearing_deg(observer_lat, observer_lon, next_point.latitude, next_point.longitude)
    el1 = math.degrees(math.atan2((point.altitude_m or 0.0) / 1000.0, max(point.horizontal_km, 1e-4)))
    el2 = math.degrees(math.atan2((next_point.altitude_m or 0.0) / 1000.0, max(next_point.horizontal_km, 1e-4)))
    daz = (az2 - az1 + 180.0) % 360.0 - 180.0
    dt = next_point.seconds - point.seconds
    a, b, delta = map(math.radians, (el1, el2, daz))
    chord = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(delta / 2) ** 2
    return math.degrees(2 * math.asin(math.sqrt(min(1.0, max(0.0, chord))))) / dt


def _standard_shutter(denom: float) -> int:
    return next((v for v in SHUTTER_CHOICES if v >= denom), SHUTTER_CHOICES[-1])


def _nearest_iso(raw_iso: float, *, min_iso: int = 100, max_iso: int = 25600) -> int:
    clamped = max(float(min_iso), min(float(max_iso), float(raw_iso)))
    return min(STANDARD_ISO_STOPS, key=lambda stop: abs(math.log2(stop) - math.log2(clamped)))


def _nearest_fstop(raw_f: float) -> float:
    return next((f for f in STANDARD_F_STOPS if f >= raw_f - 0.05), STANDARD_F_STOPS[-1])


def _lens_max_aperture_at_focal(lens: Any | None, reco_focal: int, lens_min: int, lens_max: int) -> float:
    """Interpolate widest available f-number across variable-aperture super-telephotos."""
    model_str = (
        f"{getattr(lens, 'model', '') or ''} {getattr(lens, 'raw_input', '') or ''}"
    ).lower() if lens else ""
    wide = getattr(lens, "max_aperture_wide", None) if lens else None
    tele = getattr(lens, "max_aperture_tele", None) if lens else None
    if wide is None and tele is None:
        if "200-800" in model_str or (lens_min == 200 and lens_max == 800):
            wide, tele = 6.3, 9.0
        elif "100-500" in model_str:
            wide, tele = 4.5, 7.1
        elif "100-400" in model_str:
            wide, tele = 5.6, 8.0
        elif lens_max >= 750:
            wide, tele = 6.3, 9.0
        else:
            wide, tele = 5.6, 6.3
    w_f = float(wide or tele or 6.3)
    t_f = float(tele or wide or w_f)
    if lens_max <= lens_min or reco_focal <= lens_min:
        return _nearest_fstop(w_f)
    if reco_focal >= lens_max:
        return _nearest_fstop(t_f)
    frac = (float(reco_focal) - float(lens_min)) / float(lens_max - lens_min)
    interp = w_f + frac * (t_f - w_f)
    return _nearest_fstop(interp)


def estimate_scene_ev100(
    *,
    sun_elevation_deg: float | None,
    cloud_cover_pct: float | None = None,
    precipitation_mm: float | None = None,
    visibility_m: float | None = None,
    light_relationship: str = "unknown",
    mode: str = "Standard aviation",
) -> tuple[float, float]:
    """Return `(sky_ev100, subject_ev100)` for deterministic manual aircraft exposure.

    `subject_ev100` accounts for aircraft belly shadow when back/side-lit against
    a bright sky—preventing the classic Auto ISO silhouette/blown-sky failure.
    """
    elev = 35.0 if sun_elevation_deg is None else float(sun_elevation_deg)
    if elev >= 35.0:
        sky_ev = 14.9
    elif elev >= 20.0:
        sky_ev = 14.4 + 0.5 * ((elev - 20.0) / 15.0)
    elif elev >= 10.0:
        sky_ev = 13.6 + 0.8 * ((elev - 10.0) / 10.0)
    elif elev >= 3.0:
        sky_ev = 12.2 + 1.4 * ((elev - 3.0) / 7.0)
    elif elev >= 0.0:
        sky_ev = 10.8 + 1.4 * (elev / 3.0)
    elif elev >= -6.0:
        sky_ev = 7.5 + 3.3 * ((elev + 6.0) / 6.0)
    else:
        sky_ev = 5.5

    cloud = float(cloud_cover_pct) if cloud_cover_pct is not None else 15.0
    if cloud >= 85.0:
        sky_ev -= 1.6
    elif cloud >= 60.0:
        sky_ev -= 0.8
    elif cloud >= 35.0:
        sky_ev -= 0.3

    if (precipitation_mm or 0.0) > 0.2:
        sky_ev -= 0.7
    if visibility_m is not None and float(visibility_m) < 3000.0:
        sky_ev -= 0.5

    rel = (light_relationship or "").lower()
    if mode == "Silhouette":
        belly_offset = +0.7  # expose for bright sky to silhouette aircraft
    elif "back" in rel:
        belly_offset = -0.8  # open up +0.8 EV so shaded fuselage/belly is not dark
    elif "side" in rel:
        belly_offset = -0.2
    elif "front" in rel:
        belly_offset = +0.1
    else:
        belly_offset = -0.3  # aircraft underside typically 1/3 EV darker than sky dome

    return round(sky_ev, 2), round(sky_ev + belly_offset, 2)


def _shutter_targets(
    angular_deg_s: float | None,
    focal_mm: float,
    geom: CameraGeometry,
    mode: str,
    user_shutter_floor: int,
) -> tuple[int, int]:
    """Compute `(motion_floor_denom, preferred_denom)` calibrated around 1/2000s."""
    if mode == "Prop blur":
        return 250, 320
    if mode == "Night aircraft":
        return 640, 1000
    if mode == "Silhouette":
        return 1600, 2000

    eq_focal = focal_mm * max(1.0, geom.crop_factor)
    equiv_floor = 2000 if eq_focal >= 600 else 1600
    calibrated_base = max(1000, int(user_shutter_floor or 2000))

    if angular_deg_s is None:
        motion_floor = max(1250, min(calibrated_base, equiv_floor))
    else:
        h_pixels = math.sqrt((geom.megapixels or 24.0) * 1_000_000 * 3.0 / 2.0)
        hfov = math.degrees(2.0 * math.atan(geom.sensor_width_mm / (2.0 * max(focal_mm, 1.0))))
        deg_per_px = max(hfov / h_pixels, 1e-6)
        # 4.5-pixel active panning tolerance
        motion_floor = int(max(1000, min(3200, _standard_shutter(angular_deg_s / (4.5 * deg_per_px)))))

    preferred = max(calibrated_base, equiv_floor, motion_floor)
    if mode == "Maximum detail":
        preferred = _standard_shutter(preferred * 1.25)
    else:
        preferred = _standard_shutter(preferred)
    return motion_floor, min(4000, preferred)


def _practical_standard_shutter(
    floor: int,
    preferred: int,
    closest: ProjectedPoint | Any | None,
    mode: str,
) -> tuple[int, int]:
    """v6.1 calibrated standard-aviation shutter helper (~1/2000s baseline, capping excessive 1/4000+)."""
    if mode != "Standard aviation":
        return floor, preferred
    return min(max(floor, 1600), 2000), min(max(preferred, 2000), 2500)


def _window_score(
    fill: float | None,
    point: ProjectedPoint,
    angular: float | None,
    light_quality: float,
    haze_penalty: float,
) -> float:
    slant = max(0.0, float(point.slant_km)) if math.isfinite(point.slant_km) else 999.0
    distance_score = 1.0 / (1.0 + slant / 8.0)
    fill_score = 0.5 if fill is None else max(0.0, 1.0 - abs(fill - 70.0) / 55.0)
    tracking = 1.0 if angular is None else max(0.25, 1.0 - angular / 8.0)
    return 0.38 * distance_score + 0.30 * fill_score + 0.18 * light_quality + 0.14 * tracking - haze_penalty


def recommend_camera(
    *,
    camera: Any,
    lens: Any | None,
    aircraft_type: str,
    prediction: TrajectoryPrediction,
    observer_lat: float,
    observer_lon: float,
    mode: str = "Standard aviation",
    max_auto_iso: int = 3200,
    clean_iso_ceiling: int | None = None,
    shutter_floor: int = 2000,
    ev_bias: float = 0.0,
    cloud_cover_pct: float | None = None,
    precipitation_mm: float | None = None,
    visibility_m: float | None = None,
    light_relationship: str = "unknown",
    sun_elevation_deg: float | None = None,
    heat_haze_level: str = "Low",
) -> CameraRecommendation:
    geom = geometry_from_profile(camera)
    dims = aircraft_dimensions(aircraft_type)
    wingspan = dims[0] if dims else None
    length = dims[1] if dims else None

    lens_min = int(round(float(getattr(lens, "min_focal_mm", None) or 100))) if lens else 100
    lens_max = int(round(float(getattr(lens, "max_focal_mm", None) or 600))) if lens else 600
    target = 0.62 if mode == "Contrail shot" else 0.70

    closest = min(prediction.path, key=lambda p: p.horizontal_km) if prediction.path else None
    fill = None
    clipping = "Unknown"
    reco_focal = min(lens_max, max(lens_min, int((lens_min + lens_max) / 2)))
    if closest and wingspan:
        if math.isfinite(closest.slant_km) and closest.slant_km > 0.0:
            raw = focal_for_fill(geom.sensor_width_mm, closest.slant_km, wingspan, target)
            reco_focal = int(round(max(lens_min, min(lens_max, raw)) / 10) * 10)
            est = frame_occupancy(geom.sensor_width_mm, geom.sensor_height_mm, reco_focal, closest.slant_km, wingspan, length)
            fill, clipping = est.frame_width_pct, est.clipping_risk
        else:
            reco_focal = lens_min

    cpa_idx = prediction.path.index(closest) if closest and prediction.path else 0
    next_p = prediction.path[cpa_idx + 1] if prediction.path and cpa_idx + 1 < len(prediction.path) else None
    angular = angular_speed_deg_s(observer_lat, observer_lon, closest, next_p) if closest else None

    motion_floor, preferred_shutter = _shutter_targets(
        angular,
        max(reco_focal, lens_min),
        geom,
        mode,
        shutter_floor,
    )

    f_num = _lens_max_aperture_at_focal(lens, reco_focal, lens_min, lens_max)
    if mode in {"Maximum detail", "Contrail shot"} and f_num < 8.0 and (sun_elevation_deg is None or sun_elevation_deg >= 20.0):
        f_num = _nearest_fstop(max(f_num, 8.0))

    _sky_ev, subject_ev = estimate_scene_ev100(
        sun_elevation_deg=sun_elevation_deg,
        cloud_cover_pct=cloud_cover_pct,
        precipitation_mm=precipitation_mm,
        visibility_m=visibility_m,
        light_relationship=light_relationship,
        mode=mode,
    )
    # Positive ev_bias means user wants a brighter image -> lower effective EV -> higher solved exposure
    effective_ev = subject_ev - float(ev_bias or 0.0)

    iso_ceiling = int(clean_iso_ceiling or max(1600, min(12800, int(max_auto_iso or default_clean_iso_ceiling(geom)))))
    if clean_iso_ceiling is None and max_auto_iso == 1600:
        iso_ceiling = default_clean_iso_ceiling(geom)

    def _raw_iso_for(denom: int, f_val: float) -> float:
        t_sec = 1.0 / float(max(1, denom))
        return 100.0 * (f_val ** 2) / (t_sec * (2.0 ** effective_ev))

    raw_iso = _raw_iso_for(preferred_shutter, f_num)

    # If bright sunlight + fast aperture pushes ISO below 100 (e.g., Prop blur 1/320), stop down or speed up
    if raw_iso < 95.0 and mode == "Prop blur":
        while raw_iso < 95.0 and f_num < 13.0:
            f_num = _nearest_fstop(f_num + 0.6)
            raw_iso = _raw_iso_for(preferred_shutter, f_num)
    elif raw_iso < 95.0:
        while raw_iso < 95.0 and preferred_shutter < 4000:
            preferred_shutter = _standard_shutter(preferred_shutter * 1.25)
            raw_iso = _raw_iso_for(preferred_shutter, f_num)

    # Noise-aware trade-off: if solved ISO exceeds clean ceiling, relax shutter gently toward motion_floor first
    low_light_advisory = ""
    if raw_iso > iso_ceiling and mode not in {"Prop blur", "Night aircraft"}:
        relaxed_choices = sorted([s for s in SHUTTER_CHOICES if motion_floor <= s <= preferred_shutter], reverse=True)
        for cand in relaxed_choices:
            cand_iso = _raw_iso_for(cand, f_num)
            preferred_shutter = cand
            raw_iso = cand_iso
            if cand_iso <= iso_ceiling:
                break

    solved_iso = _nearest_iso(raw_iso, min_iso=100, max_iso=25600)
    if solved_iso > iso_ceiling or (sun_elevation_deg is not None and sun_elevation_deg <= 6.0 and solved_iso >= 1600):
        low_light_advisory = (
            f"🌆 Low light — needs ISO {solved_iso} at 1/{preferred_shutter} ({f'f/{f_num:g}'}); "
            f"expect noticeable sensor noise."
        )

    aperture = f"f/{f_num:g}"
    iso = f"ISO {solved_iso}"
    rel_lower = light_relationship.lower()
    if mode == "Silhouette":
        ev = "-0.7 EV (silhouette)"
    elif "back" in rel_lower:
        ev = "Manual (+0.8 EV belly-lit baked into ISO)"
    elif abs(float(ev_bias or 0.0)) >= 0.1:
        ev = f"Manual ({float(ev_bias):+.1f} EV user cal)"
    else:
        ev = "Manual (0 EV — fixed ISO avoids sky blowout)"

    haze_penalty = {"Very Low": 0.0, "Low": 0.02, "Moderate": 0.07, "High": 0.14, "Severe": 0.22}.get(
        heat_haze_level, 0.05
    )
    light_quality = 0.45 if "back" in rel_lower else 0.95 if "side" in rel_lower else 0.75

    scores = []
    dynamic = []
    for i, p in enumerate(prediction.path):
        if p.seconds > (prediction.time_to_cpa_s or 900) + 45:
            break
        f = occ = None
        if wingspan and math.isfinite(p.slant_km) and p.slant_km > 0.0:
            f = max(lens_min, min(lens_max, focal_for_fill(geom.sensor_width_mm, p.slant_km, wingspan, target)))
            occ = frame_occupancy(geom.sensor_width_mm, geom.sensor_height_mm, f, p.slant_km, wingspan).frame_width_pct
            if int(p.seconds) % 30 <= 2:
                dynamic.append((int(p.seconds), int(round(f / 10) * 10)))
        ang = angular_speed_deg_s(
            observer_lat,
            observer_lon,
            p,
            prediction.path[i + 1] if i + 1 < len(prediction.path) else None,
        )
        scores.append((_window_score(occ, p, ang, light_quality, haze_penalty), p, f, occ))

    start_s = end_s = None
    if scores:
        best = max(v[0] for v in scores)
        usable = [r for r in scores if r[0] >= best - 0.07 and r[1].seconds <= (prediction.time_to_cpa_s or 900) + 10]
        if usable:
            center = max(usable, key=lambda r: r[0])[1].seconds
            around = [r for r in usable if abs(r[1].seconds - center) <= 24]
            start_s = min(r[1].seconds for r in around)
            end_s = max(r[1].seconds for r in around)

    notes = [
        f"Manual exposure ({iso}, 1/{preferred_shutter}, {aperture}) locks aircraft brightness so bright sky/clouds never trick Auto ISO."
    ]
    if low_light_advisory:
        notes.append(low_light_advisory)
    if wingspan is None:
        notes.append("Exact aircraft dimensions unavailable; framing estimate is conservative.")
    if heat_haze_level in {"High", "Severe"}:
        notes.append("Atmospheric shimmer may erase detail before the lens reaches its maximum focal length.")

    return CameraRecommendation(
        mode=mode,
        shutter_speed=f"1/{preferred_shutter}",
        shutter_floor=f"1/{motion_floor}",
        aperture=aperture,
        iso=iso,
        exposure_compensation=ev,
        focal_length=f"~{reco_focal} mm",
        focal_range_mm=(max(lens_min, reco_focal - 70), min(lens_max, reco_focal + 70)),
        frame_fill_pct=round(fill, 1) if fill is not None else None,
        clipping_risk=clipping,
        autofocus="Continuous/Servo AF + aircraft/subject tracking",
        burst="High-speed continuous burst",
        stabilization="Lens/IBIS on for viewfinder stability; do not rely on it to freeze subject motion",
        angular_speed_deg_s=round(angular, 2) if angular is not None else None,
        best_window_start_s=start_s,
        best_window_end_s=end_s,
        dynamic_focal=dynamic[:8],
        notes=notes,
        scene_ev100=round(effective_ev, 2),
        solved_iso=solved_iso,
        low_light_advisory=low_light_advisory,
    )
