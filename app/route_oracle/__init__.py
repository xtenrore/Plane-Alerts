"""Plane Alerts v6.8 ADSB.lol Cloud-Streamed Route History & Trajectory Branching Oracle."""
from __future__ import annotations

from .anomaly_detector import detect_historical_anomalies, detect_live_go_around
from .discovery import AdsbLolArchiveDiscovery
from .index_store import DEFAULT_FALLBACK_MAX_MB, DEFAULT_HOMELAB_MAX_GB, RouteIndexStore
from .ingestor import StreamingArchiveIngestor
from .leg_segmenter import normalize_callsign, segment_readsb_trace, stitch_midnight_legs
from .models import (
    ANOMALY_DIVERTED,
    ANOMALY_GO_AROUND,
    ANOMALY_HOLDING_PATTERN,
    ANOMALY_NONE,
    ANOMALY_STITCHED_MIDNIGHT,
    BranchClusterSummary,
    DiscoveredRelease,
    FlightLeg,
    LastTurnPoint,
    LiveSampleInput,
    Next60AircraftInput,
    Next60CorridorCadence,
    Next60ProjectionResult,
    ReleaseAsset,
    RouteOracleDecision,
    RouteOracleQuery,
    TracePoint,
)
from .oracle_engine import RouteOracleEngine, is_active_current_flight_leg
from .stream_reader import MultiPartHttpStream, iter_trace_jsons_from_stream, stream_release_traces
from .track_codec import decode_track_blob, encode_track_blob, simplify_leg_points

__all__ = [
    "ANOMALY_DIVERTED",
    "ANOMALY_GO_AROUND",
    "ANOMALY_HOLDING_PATTERN",
    "ANOMALY_NONE",
    "ANOMALY_STITCHED_MIDNIGHT",
    "AdsbLolArchiveDiscovery",
    "BranchClusterSummary",
    "DEFAULT_FALLBACK_MAX_MB",
    "DEFAULT_HOMELAB_MAX_GB",
    "DiscoveredRelease",
    "FlightLeg",
    "LastTurnPoint",
    "LiveSampleInput",
    "MultiPartHttpStream",
    "Next60AircraftInput",
    "Next60CorridorCadence",
    "Next60ProjectionResult",
    "ReleaseAsset",
    "RouteIndexStore",
    "RouteOracleDecision",
    "RouteOracleEngine",
    "RouteOracleQuery",
    "StreamingArchiveIngestor",
    "TracePoint",
    "decode_track_blob",
    "detect_historical_anomalies",
    "detect_live_go_around",
    "encode_track_blob",
    "is_active_current_flight_leg",
    "iter_trace_jsons_from_stream",
    "normalize_callsign",
    "segment_readsb_trace",
    "simplify_leg_points",
    "stitch_midnight_legs",
    "stream_release_traces",
]
