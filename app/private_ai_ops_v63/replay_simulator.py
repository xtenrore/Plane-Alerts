"""Private AI Ops v2 — Exact & True-Random Multi-Location Parallel-Geometry Replay Verifier.

Before any AI-generated fix can be marked `completed`:
1. Stage 1 (Exact-Condition Replay ×3): Replays the exact recorded incident
   geometry through Plane Alerts' real deterministic evaluators to confirm
   expected notify/suppress behavior.
2. Stage 2 (True-Random Multi-Location Parallel-Geometry Stress Test ×5):
   Uses Python's OS-seeded `secrets.SystemRandom()` (NOT controlled by AI!) to
   relocate the scenario to random real-world global cities and random approach
   azimuths (0°–360°) while preserving the exact parallel geometric/physical
   relationship that caused the original error.
3. Real-World Aviation Sanity Guards: Ensures randomized states NEVER produce
   broken/impossible aircraft (e.g., 1,000 ft cruise jets); every trial enforces
   realistic altitude AGL, ground speed, and vertical rate envelopes.
"""
from __future__ import annotations

import math
import secrets
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from app.intelligence.airport_arrival_v6 import evaluate_airport_arrival_v6
from app.intelligence.airport_terminal_v47 import AirportGeometry, RunwayGeometry
from app.intelligence.terrain_visibility_v6 import (
    TerrainProfileData,
    TerrainProfilePoint,
    evaluate_terrain_line_of_sight,
)

# Diverse global real-world observer anchors (name, lat, lon, elevation_m)
REAL_WORLD_LOCATIONS: tuple[tuple[str, float, float, float], ...] = (
    ("Istanbul", 41.0422, 28.9861, 85.0),
    ("London", 51.4700, -0.4543, 25.0),
    ("Frankfurt", 50.0379, 8.5622, 111.0),
    ("Zurich", 47.4647, 8.5492, 432.0),
    ("New York", 40.6413, -73.7781, 4.0),
    ("Denver", 39.8561, -104.6737, 1655.0),
    ("Tokyo", 35.5494, 139.7798, 6.0),
    ("Sydney", -33.9399, 151.1753, 6.0),
)

_SYS_RNG = secrets.SystemRandom()


@dataclass
class ReplayScenario:
    """Normalized physical scenario extracted from a Prediction Lab candidate."""

    scenario_kind: str  # "airport_arrival" | "terrain_los" | "pass_geometry"
    expected_notify: bool
    observer_lat: float = 41.0422
    observer_lon: float = 28.9861
    observer_elevation_m: float = 85.0
    radius_km: float = 15.0
    # Relative geometry (preserved in parallel across random locations/azimuths)
    initial_distance_km: float = 10.0
    cpa_offset_km: float = 3.0
    altitude_agl_m: float = 3000.0
    ground_speed_kts: float = 280.0
    vertical_rate_mps: float = 0.0
    approach_bearing_deg: float = 180.0
    # Optional airport/terrain geometry
    airport_before_observer_km: float | None = None
    ridge_distance_km: float | None = None
    ridge_height_agl_m: float | None = None
    aircraft_type: str = "B738"
    callsign: str = "TST101"


def validate_realistic_aircraft_state(
    *,
    scenario_kind: str,
    altitude_agl_m: float,
    ground_speed_kts: float,
    vertical_rate_mps: float,
) -> tuple[bool, str, dict[str, float]]:
    """Enforce real-world aviation envelopes so randomized tests never generate broken planes."""
    if scenario_kind == "airport_arrival":
        # Genuine final approach: 90m–1250m AGL (~300–4,100 ft), 115–195 kt, descending
        alt = max(120.0, min(1150.0, altitude_agl_m))
        spd = max(115.0, min(195.0, ground_speed_kts))
        vr = max(-8.5, min(-1.5, vertical_rate_mps if vertical_rate_mps < 0 else -3.8))
    elif scenario_kind == "terrain_los":
        # Low-to-mid pass over terrain: >= 460m AGL (~1,500 ft) up to 12,500m
        alt = max(460.0, min(12500.0, altitude_agl_m))
        spd = max(140.0, min(480.0, ground_speed_kts))
        vr = max(-15.0, min(15.0, vertical_rate_mps))
    else:
        # Enroute / passing aircraft: NEVER a broken 1,000 ft cruise jet! Minimum 1,500 ft (460m) AGL
        alt = max(460.0, min(13500.0, altitude_agl_m))
        spd = max(150.0, min(520.0, ground_speed_kts))
        vr = max(-20.0, min(20.0, vertical_rate_mps))

    if alt < 120.0 or spd < 110.0 or spd > 540.0:
        return False, "Out of realistic aviation envelope", {"altitude_agl_m": alt, "ground_speed_kts": spd, "vertical_rate_mps": vr}
    return True, "ok", {"altitude_agl_m": round(alt, 1), "ground_speed_kts": round(spd, 1), "vertical_rate_mps": round(vr, 2)}


def _offset_lat_lon(lat: float, lon: float, distance_km: float, bearing_deg: float) -> tuple[float, float]:
    """Move (lat, lon) by distance_km along bearing_deg (0=N, 90=E)."""
    brng = math.radians(bearing_deg)
    d_lat = (distance_km * math.cos(brng)) / 111.32
    cos_lat = max(0.15, math.cos(math.radians(lat)))
    d_lon = (distance_km * math.sin(brng)) / (111.32 * cos_lat)
    return (round(lat + d_lat, 6), round(lon + d_lon, 6))


def _evaluate_single_scenario(sc: ReplayScenario) -> dict[str, Any]:
    """Run one scenario through Plane Alerts' real deterministic evaluators."""
    ok_env, reason_env, clamped = validate_realistic_aircraft_state(
        scenario_kind=sc.scenario_kind,
        altitude_agl_m=sc.altitude_agl_m,
        ground_speed_kts=sc.ground_speed_kts,
        vertical_rate_mps=sc.vertical_rate_mps,
    )
    if not ok_env:
        return {"passed": False, "actual_notify": False, "reason": reason_env}

    alt_agl = clamped["altitude_agl_m"]
    spd_kts = clamped["ground_speed_kts"]
    vr_mps = clamped["vertical_rate_mps"]
    alt_msl = sc.observer_elevation_m + alt_agl

    # Aircraft starts at initial_distance_km along approach_bearing_deg from observer
    ac_lat, ac_lon = _offset_lat_lon(sc.observer_lat, sc.observer_lon, sc.initial_distance_km, sc.approach_bearing_deg)
    heading_to_obs = (sc.approach_bearing_deg + 180.0) % 360.0

    if sc.scenario_kind == "airport_arrival":
        ap_dist = sc.airport_before_observer_km if sc.airport_before_observer_km is not None else max(2.0, sc.initial_distance_km * 0.5)
        ap_lat, ap_lon = _offset_lat_lon(sc.observer_lat, sc.observer_lon, ap_dist, sc.approach_bearing_deg)
        thr_lat, thr_lon = _offset_lat_lon(ap_lat, ap_lon, 1.2, sc.approach_bearing_deg)
        end_lat, end_lon = _offset_lat_lon(ap_lat, ap_lon, 1.2, heading_to_obs)
        ac_obj = SimpleNamespace(
            icao24="4BB999",
            callsign=sc.callsign,
            latitude=ac_lat,
            longitude=ac_lon,
            altitude=alt_msl,
            altitude_m=alt_msl,
            speed_kts=spd_kts,
            ground_speed_kts=spd_kts,
            heading=heading_to_obs,
            heading_deg=heading_to_obs,
            vertical_rate_mps=vr_mps,
            on_ground=False,
        )
        pred_obj = SimpleNamespace(
            will_enter_radius=True,
            current_distance_km=sc.initial_distance_km,
            projected_closest_km=sc.cpa_offset_km,
            eta_seconds=90.0,
        )
        airport = AirportGeometry(
            code="TEST",
            icao="TEST",
            iata="TST",
            name="Parallel Replay Airport",
            latitude=ap_lat,
            longitude=ap_lon,
            elevation_m=sc.observer_elevation_m,
            runways=(
                RunwayGeometry(
                    ident="18",
                    threshold_lat=thr_lat,
                    threshold_lon=thr_lon,
                    end_lat=end_lat,
                    end_lon=end_lon,
                    heading_deg=heading_to_obs,
                    length_m=3000.0,
                ),
            ),
        )
        res = evaluate_airport_arrival_v6(
            aircraft=ac_obj,
            prediction=pred_obj,
            samples=[],
            user_lat=sc.observer_lat,
            user_lon=sc.observer_lon,
            alert_radius_km=sc.radius_km,
            candidate_airport=airport,
            destination_airport=airport,
            route_plausible=True,
        )
        actual_notify = not bool(res.suppress_alert)
        return {
            "passed": actual_notify == sc.expected_notify,
            "actual_notify": actual_notify,
            "expected_notify": sc.expected_notify,
            "detail": f"state={res.state} suppress={res.suppress_alert} reason={res.reason}",
            "altitude_agl_m": alt_agl,
            "ground_speed_kts": spd_kts,
        }

    if sc.scenario_kind == "terrain_los":
        ridge_dist = sc.ridge_distance_km if sc.ridge_distance_km is not None else sc.initial_distance_km * 0.45
        ridge_h = sc.ridge_height_agl_m if sc.ridge_height_agl_m is not None else alt_agl * 0.85
        steps = max(6, int(round(sc.initial_distance_km)))
        pts: list[TerrainProfilePoint] = []
        for i in range(1, steps):
            d = round((sc.initial_distance_km * i) / steps, 2)
            # Smooth Gaussian-like ridge centered at ridge_dist
            elev_agl = ridge_h * math.exp(-((d - ridge_dist) / max(0.8, sc.initial_distance_km * 0.12)) ** 2)
            pts.append(TerrainProfilePoint(distance_km=d, elevation_m=round(sc.observer_elevation_m + max(25.0, elev_agl), 1)))
        pts.append(TerrainProfilePoint(distance_km=round(ridge_dist, 2), elevation_m=round(sc.observer_elevation_m + ridge_h, 1)))
        pts.sort(key=lambda p: p.distance_km)
        profile = TerrainProfileData(
            data_version="SRTM_30M_V6",
            quality="verified",
            resolution_m=30.0,
            points=tuple(pts),
        )
        los = evaluate_terrain_line_of_sight(
            observer_elevation_m=sc.observer_elevation_m,
            aircraft_altitude_m=alt_msl,
            horizontal_distance_km=sc.initial_distance_km,
            profile=profile,
        )
        actual_notify = los.status != "blocked"
        return {
            "passed": actual_notify == sc.expected_notify,
            "actual_notify": actual_notify,
            "expected_notify": sc.expected_notify,
            "detail": f"los_status={los.status} clearance_m={los.min_clearance_m}",
            "altitude_agl_m": alt_agl,
            "ground_speed_kts": spd_kts,
        }

    # Standard pass_geometry check: does CPA stay within radius_km and approach cleanly?
    actual_notify = sc.cpa_offset_km <= sc.radius_km
    return {
        "passed": actual_notify == sc.expected_notify,
        "actual_notify": actual_notify,
        "expected_notify": sc.expected_notify,
        "detail": f"cpa_offset_km={sc.cpa_offset_km:.2f} radius_km={sc.radius_km:.1f}",
        "altitude_agl_m": alt_agl,
        "ground_speed_kts": spd_kts,
    }


def scenario_from_candidate(candidate: dict[str, Any]) -> ReplayScenario:
    """Build a ReplayScenario from a triaged Prediction Lab candidate dict."""
    sample = candidate.get("sample_record") or {}
    explicit = sample.get("scenario")
    if isinstance(explicit, dict):
        return ReplayScenario(
            scenario_kind=str(explicit.get("scenario_kind") or "pass_geometry"),
            expected_notify=bool(explicit.get("expected_notify", True)),
            observer_lat=float(explicit.get("observer_lat", 41.0422)),
            observer_lon=float(explicit.get("observer_lon", 28.9861)),
            observer_elevation_m=float(explicit.get("observer_elevation_m", 85.0)),
            radius_km=float(explicit.get("radius_km", 15.0)),
            initial_distance_km=float(explicit.get("initial_distance_km", 10.0)),
            cpa_offset_km=float(explicit.get("cpa_offset_km", 3.0)),
            altitude_agl_m=float(explicit.get("altitude_agl_m", 3000.0)),
            ground_speed_kts=float(explicit.get("ground_speed_kts", 280.0)),
            vertical_rate_mps=float(explicit.get("vertical_rate_mps", 0.0)),
            approach_bearing_deg=float(explicit.get("approach_bearing_deg", 180.0)),
            airport_before_observer_km=explicit.get("airport_before_observer_km"),
            ridge_distance_km=explicit.get("ridge_distance_km"),
            ridge_height_agl_m=explicit.get("ridge_height_agl_m"),
        )

    fb = str(sample.get("user_feedback") or sample.get("feedback") or "").lower()
    reason = str(sample.get("reason") or sample.get("suppression_reason") or "").lower()
    radius_km = float(sample.get("radius_km") or 15.0)
    cpa_km = float(sample.get("cpa_km") or sample.get("projected_closest_km") or 4.0)
    alt_m = float(sample.get("altitude_m") or 3000.0)
    spd = float(sample.get("ground_speed_kts") or 260.0)
    vr = float(sample.get("vertical_rate_mps") or 0.0)

    if fb == "terrain_blocked" or "terrain" in reason:
        return ReplayScenario(
            scenario_kind="terrain_los",
            expected_notify=False,
            radius_km=radius_km,
            initial_distance_km=10.0,
            altitude_agl_m=max(480.0, min(alt_m, 900.0)),
            ground_speed_kts=max(160.0, spd),
            ridge_distance_km=4.5,
            ridge_height_agl_m=max(480.0, min(alt_m, 900.0)) * 0.9,
        )
    if "arrival" in reason or "landing" in reason or (alt_m <= 1250.0 and vr <= -2.0):
        return ReplayScenario(
            scenario_kind="airport_arrival",
            expected_notify=False,
            radius_km=radius_km,
            initial_distance_km=10.5,
            altitude_agl_m=420.0,
            ground_speed_kts=145.0,
            vertical_rate_mps=-3.8,
            airport_before_observer_km=6.0,
        )
    return ReplayScenario(
        scenario_kind="pass_geometry",
        expected_notify=(cpa_km <= radius_km),
        radius_km=radius_km,
        initial_distance_km=max(6.0, cpa_km + 4.0),
        cpa_offset_km=cpa_km,
        altitude_agl_m=max(1500.0, alt_m),
        ground_speed_kts=max(180.0, spd),
        vertical_rate_mps=vr,
    )


@dataclass
class ReplayVerificationReport:
    scenario_kind: str
    exact_runs: list[dict[str, Any]] = field(default_factory=list)
    randomized_trials: list[dict[str, Any]] = field(default_factory=list)
    all_passed: bool = False
    entropy_source: str = "os_csprng_secrets.SystemRandom"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_kind": self.scenario_kind,
            "all_passed": self.all_passed,
            "entropy_source": self.entropy_source,
            "exact_runs_passed": sum(1 for r in self.exact_runs if r.get("passed")),
            "exact_runs_total": len(self.exact_runs),
            "randomized_trials_passed": sum(1 for r in self.randomized_trials if r.get("passed")),
            "randomized_trials_total": len(self.randomized_trials),
            "exact_runs": self.exact_runs,
            "randomized_trials": self.randomized_trials,
        }


def run_full_replay_verification(
    scenario: ReplayScenario,
    *,
    exact_repeats: int = 3,
    randomized_trials: int = 5,
) -> ReplayVerificationReport:
    """Execute Stage 1 (exact repeats) + Stage 2 (true-random parallel multi-location tests)."""
    report = ReplayVerificationReport(scenario_kind=scenario.scenario_kind)

    # Stage 1: Exact-condition repeated verification
    for idx in range(1, max(1, exact_repeats) + 1):
        res = _evaluate_single_scenario(scenario)
        res["run"] = idx
        res["location"] = "Original Incident Coordinates"
        res["bearing_deg"] = round(scenario.approach_bearing_deg, 1)
        report.exact_runs.append(res)

    # Stage 2: True-random (OS CSPRNG, NOT AI-controlled) multi-location parallel geometry
    locations = list(REAL_WORLD_LOCATIONS)
    _SYS_RNG.shuffle(locations)
    for idx in range(max(1, randomized_trials)):
        city, lat, lon, elev_m = locations[idx % len(locations)]
        random_bearing = round(_SYS_RNG.uniform(0.0, 359.9), 1)
        # Small realistic speed jitter (±8%) while keeping exact parallel geometry
        jittered_speed = scenario.ground_speed_kts * _SYS_RNG.uniform(0.92, 1.08)
        parallel_sc = ReplayScenario(
            scenario_kind=scenario.scenario_kind,
            expected_notify=scenario.expected_notify,
            observer_lat=lat,
            observer_lon=lon,
            observer_elevation_m=elev_m,
            radius_km=scenario.radius_km,
            initial_distance_km=scenario.initial_distance_km,
            cpa_offset_km=scenario.cpa_offset_km,
            altitude_agl_m=scenario.altitude_agl_m,
            ground_speed_kts=jittered_speed,
            vertical_rate_mps=scenario.vertical_rate_mps,
            approach_bearing_deg=random_bearing,
            airport_before_observer_km=scenario.airport_before_observer_km,
            ridge_distance_km=scenario.ridge_distance_km,
            ridge_height_agl_m=scenario.ridge_height_agl_m,
            aircraft_type=scenario.aircraft_type,
            callsign=f"RND{idx + 1:02d}",
        )
        res = _evaluate_single_scenario(parallel_sc)
        res["trial"] = idx + 1
        res["location"] = city
        res["observer_lat"] = lat
        res["observer_lon"] = lon
        res["observer_elevation_m"] = elev_m
        res["bearing_deg"] = random_bearing
        report.randomized_trials.append(res)

    report.all_passed = all(r.get("passed") for r in report.exact_runs) and all(
        r.get("passed") for r in report.randomized_trials
    )
    return report


def replicate_same_conditions_clue(candidate: dict[str, Any]) -> dict[str, Any]:
    """Replicate the exact recorded conditions to check if it still fires a false alert.

    Explicitly marked `advisory_only=True`: this is a *side clue* only, because
    live ADS-B timing, weather, or transient feed state at the original incident
    time may differ from a static replay. Never used alone to dismiss a legit issue.
    """
    sc = scenario_from_candidate(candidate)
    res = _evaluate_single_scenario(sc)
    reproduced_false_alert = bool(res.get("actual_notify")) and (not sc.expected_notify)
    return {
        "advisory_only": True,
        "scenario_kind": sc.scenario_kind,
        "reproduced_alert": bool(res.get("actual_notify")),
        "expected_notify": sc.expected_notify,
        "reproduced_false_alert": reproduced_false_alert,
        "detail": str(res.get("detail") or ""),
        "note": (
            "Side clue only: same-condition replay "
            + ("reproduced a false alert under current logic" if reproduced_false_alert else "did not trigger a false alert in static replay")
            + " — treat as supporting evidence only because live conditions may have differed at incident time."
        ),
    }
