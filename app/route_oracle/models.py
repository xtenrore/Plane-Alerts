"""Typed data structures for Plane Alerts v6.8 Route History & Trajectory Branching Oracle."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


ANOMALY_NONE = 0
ANOMALY_GO_AROUND = 1 << 0
ANOMALY_HOLDING_PATTERN = 1 << 1
ANOMALY_DIVERTED = 1 << 2
ANOMALY_STITCHED_MIDNIGHT = 1 << 3


@dataclass(slots=True)
class TracePoint:
    """A single decoded aircraft kinematic state point along a flight leg."""

    timestamp: float
    latitude: float
    longitude: float
    altitude_ft: float | None = None
    ground_speed_kt: float | None = None
    track_deg: float | None = None
    vertical_rate_fpm: float | None = None
    on_ground: bool = False
    stale: bool = False
    new_leg_flag: bool = False
    wind_dir_deg: float | None = None
    wind_speed_kt: float | None = None


@dataclass(slots=True)
class AnomalySummary:
    """Detected abnormal maneuvers on a historical flight leg."""

    flags: int = ANOMALY_NONE
    go_around_idx: int | None = None
    go_around_lat: float | None = None
    go_around_lon: float | None = None
    go_around_airport_icao: str = ""
    holding_start_idx: int | None = None
    holding_end_idx: int | None = None
    holding_loops: int = 0

    @property
    def has_go_around(self) -> bool:
        return bool(self.flags & ANOMALY_GO_AROUND)

    @property
    def has_holding_pattern(self) -> bool:
        return bool(self.flags & ANOMALY_HOLDING_PATTERN)


@dataclass(slots=True)
class FlightLeg:
    """A segmented, callsign-keyed historical flight leg (never keyed by airframe for matching)."""

    leg_id: str
    utc_date: str
    callsign: str
    origin_icao: str
    dest_icao: str
    start_ts: float
    end_ts: float
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    iata_season: str
    dominant_heading_sector: str
    wind_regime: str
    anomaly_flags: int = ANOMALY_NONE
    go_around_idx: int | None = None
    go_around_lat: float | None = None
    go_around_lon: float | None = None
    go_around_airport_icao: str = ""
    holding_start_idx: int | None = None
    holding_end_idx: int | None = None
    holding_loops: int = 0
    points: list[TracePoint] = field(default_factory=list)
    icao24_hint: str = ""  # Used strictly for UTC-midnight stitching & active-leg exclusion, never route matching!

    @property
    def has_go_around(self) -> bool:
        return bool(self.anomaly_flags & ANOMALY_GO_AROUND)

    @property
    def has_holding_pattern(self) -> bool:
        return bool(self.anomaly_flags & ANOMALY_HOLDING_PATTERN)


@dataclass(slots=True, frozen=True)
class ReleaseAsset:
    """One downloadable part (`.tar`, `.tar.aa`, `.tar.ab`, ...) of a daily adsb.lol release."""

    name: str
    url: str
    size_bytes: int


@dataclass(slots=True, frozen=True)
class DiscoveredRelease:
    """Resolved daily archive metadata from adsb.lol's GitHub yearly repository."""

    utc_date: str
    repo_full_name: str
    tag_name: str
    source_variant: str  # prod-0, prod-1, staging-0
    published_at: str
    total_size_bytes: int
    assets: tuple[ReleaseAsset, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "utc_date": self.utc_date,
            "repo_full_name": self.repo_full_name,
            "tag_name": self.tag_name,
            "source_variant": self.source_variant,
            "published_at": self.published_at,
            "total_size_bytes": self.total_size_bytes,
            "assets": [
                {"name": a.name, "url": a.url, "size_bytes": a.size_bytes}
                for a in self.assets
            ],
        }


@dataclass(slots=True, frozen=True)
class LiveSampleInput:
    """One live aircraft telemetry sample sent by Plane Alerts for prefix alignment."""

    timestamp: float
    latitude: float
    longitude: float
    altitude_ft: float | None = None
    ground_speed_kt: float | None = None
    track_deg: float | None = None
    vertical_rate_fpm: float | None = None


@dataclass(slots=True)
class RouteOracleQuery:
    """Complete live aircraft + observer query evaluated by the Route Oracle."""

    callsign: str
    icao24: str
    now_utc: float
    latitude: float
    longitude: float
    altitude_ft: float | None
    ground_speed_kt: float | None
    track_deg: float | None
    vertical_rate_fpm: float | None
    user_lat: float
    user_lon: float
    alert_radius_km: float
    live_eta_to_cpa_s: float | None = None
    live_eta_to_radius_s: float | None = None
    live_projected_cpa_km: float | None = None
    live_current_distance_km: float | None = None
    origin_icao: str = ""
    dest_icao: str = ""
    wind_dir_deg: float | None = None
    wind_speed_kmh: float | None = None
    recent_samples: list[LiveSampleInput] = field(default_factory=list)


@dataclass(slots=True)
class MatchedLegEvaluation:
    """Evaluation of a single historical leg aligned to the live aircraft's current prefix."""

    leg_id: str
    utc_date: str
    age_days: float
    source_mode: str  # "callsign" or "od_corridor"
    tier: str  # "7d", "30d", "365d"
    matched_index: int
    prefix_median_error_km: float
    prefix_max_error_km: float
    heading_error_deg: float
    altitude_error_ft: float | None
    composite_weight: float
    hits_radius: bool
    historical_cpa_km: float
    curved_distance_to_entry_km: float | None
    curved_distance_to_cpa_km: float | None
    curved_eta_to_entry_s: float | None
    curved_eta_to_cpa_s: float | None
    is_go_around_hit: bool
    is_holding_leg: bool
    future_points: list[TracePoint] = field(default_factory=list)
    divergence_distance_km: float | None = None
    divergence_lat: float | None = None
    divergence_lon: float | None = None
    divergence_eta_s: float | None = None
    dest_icao: str = ""


@dataclass(slots=True)
class BranchClusterSummary:
    """A clustered future trajectory corridor emerging after the aircraft's current position."""

    branch_id: int
    outcome: str  # "HIT", "MISS", "GO_AROUND_HIT", "HOLDING_UNCERTAIN"
    leg_count: int
    total_weight: float
    probability: float
    representative_leg_id: str
    representative_date: str
    median_cpa_km: float
    median_curved_eta_s: float | None
    divergence_distance_km: float | None = None
    divergence_lat: float | None = None
    divergence_lon: float | None = None
    divergence_eta_s: float | None = None
    dominant_dest_icao: str = ""
    sample_dates: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class LastTurnPoint:
    """The furthest credible downstream point where a competing historical branch could turn away."""

    latitude: float
    longitude: float
    distance_from_aircraft_km: float
    eta_to_turn_s: float | None
    commitment_margin_km: float
    effective_clear_distance_km: float
    passed_commitment_margin: bool
    miss_branch_count: int
    miss_branch_probability: float
    dominant_miss_dest_icao: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RouteOracleDecision:
    """Final mystery-solving verdict returned by the Route History & Branching Oracle."""

    action: str  # CONFIRM_NOTIFY | HOLD_UNTIL_LAST_TURN | SUPPRESS_TURN_EXPECTED | FALLBACK_LIVE_ETA
    callsign: str
    tier_used: str  # 7d | 30d | 365d | none
    match_mode: str  # callsign | od_corridor | none
    matched_leg_count: int
    excluded_active_legs: int
    weighted_hit_probability: float | None
    weighted_miss_probability: float | None
    isolated_go_around_count: int
    live_go_around_detected: bool
    closest_match_date: str | None
    closest_match_error_km: float | None
    fused_eta_to_cpa_s: float | None
    fused_cpa_km: float | None
    confidence_delta: float
    reason_code: str
    explanation: str
    telegram_hint: str
    last_turn_point: LastTurnPoint | None = None
    branches: list[BranchClusterSummary] = field(default_factory=list)
    oracle_source: str = "homelab"  # homelab | local_fallback | live_eta_only
    latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if self.last_turn_point is not None:
            payload["last_turn_point"] = self.last_turn_point.as_dict()
        payload["branches"] = [b.as_dict() for b in self.branches]
        return payload


@dataclass(slots=True)
class Next60AircraftInput:
    """One live regional aircraft passed into `/v1/next60-project`."""

    callsign: str
    icao24: str
    aircraft_type: str
    latitude: float
    longitude: float
    altitude_ft: float | None = None
    ground_speed_kt: float | None = None
    track_deg: float | None = None
    vertical_rate_fpm: float | None = None
    on_ground: bool = False
    origin_icao: str = ""
    dest_icao: str = ""


@dataclass(slots=True)
class Next60ProjectionResult:
    """Curved-path historical projection for one live regional aircraft in `/next60`."""

    callsign: str
    icao24: str
    aircraft_type: str
    will_cross_radius: bool
    suppressed_by_turn: bool
    tier_used: str
    match_mode: str
    matched_leg_count: int
    hit_probability: float
    projected_cpa_km: float
    projected_eta_s: float
    isolated_go_around_count: int
    dominant_dest_icao: str
    reason_code: str
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Next60CorridorCadence:
    """Historical recurring pass pattern discovered directly from the 365d index (zero cold-start)."""

    callsign: str
    dest_icao: str
    origin_icao: str
    expected_cpa_km: float
    expected_eta_s: float
    weighted_support: float
    sample_count: int
    tier_used: str
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class EarlierPass:
    """One flight that came by a place at about the same time of day on an earlier day."""

    callsign: str
    days_ago: int
    at: float
    km: float
    origin_icao: str
    dest_icao: str
    iata_season: str
    wind_regime: str
