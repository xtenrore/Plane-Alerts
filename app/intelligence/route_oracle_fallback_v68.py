"""Community Automatic Local Regional Fallback Service for Route Oracle (v6.8).

Whenever the central homelab oracle (`https://routes.xtenrore.com`) is offline or
unreachable (circuit breaker OPEN), this lightweight local fallback automatically
activates inside any community Plane Alerts deployment:
- Uses the exact same `app.route_oracle` streaming `.tar` parser (ZERO raw `.tar` files saved).
- Spatially filters traces to a 450 km radius around the bot's active user location(s).
- Defaults to 30d regional retention & 500 MB hard FIFO cap (7d ingested first within minutes;
  users can opt in up to 365d via `ROUTE_ORACLE_LOCAL_MAX_DAYS=365` in `settings_cli.py`).
- Automatically pauses background streaming once the homelab recovers.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
from typing import Any, Sequence

from app.config import settings
from app.route_oracle import (
    AdsbLolArchiveDiscovery,
    Next60AircraftInput,
    Next60CorridorCadence,
    Next60ProjectionResult,
    RouteIndexStore,
    RouteOracleDecision,
    RouteOracleEngine,
    RouteOracleQuery,
    StreamingArchiveIngestor,
)

logger = logging.getLogger(__name__)


def _fallback_data_root() -> Path:
    raw = os.getenv("ROUTE_ORACLE_LOCAL_DIR", "").strip()
    if raw:
        return Path(raw)
    lab_root = os.getenv("PREDICTION_LAB_ROOT", "").strip()
    if lab_root:
        return Path(lab_root) / "route_oracle_fallback"
    return Path.cwd() / ".community" / "route_oracle_fallback"


class LocalRegionalRouteFallback:
    """Self-contained regional Route Oracle that boots automatically on homelab outage."""

    def __init__(
        self,
        *,
        root_dir: str | Path | None = None,
        max_mb: int | None = None,
        max_days: int | None = None,
        radius_km: float | None = None,
        auto_start_ingestor: bool = True,
    ) -> None:
        self._root_dir = Path(root_dir) if root_dir is not None else _fallback_data_root()
        self._max_mb = int(max_mb if max_mb is not None else getattr(settings, "route_oracle_local_max_mb", 500))
        self._max_days = int(max_days if max_days is not None else getattr(settings, "route_oracle_local_max_days", 30))
        self._radius_km = float(
            radius_km if radius_km is not None else getattr(settings, "route_oracle_local_radius_km", 450.0)
        )
        self._auto_start_ingestor = auto_start_ingestor

        self._lock = threading.RLock()
        self._store: RouteIndexStore | None = None
        self._engine: RouteOracleEngine | None = None
        self._ingestor: StreamingArchiveIngestor | None = None
        self._active = False
        self._center: tuple[float, float] | None = None

    def _ensure_store(self) -> tuple[RouteIndexStore, RouteOracleEngine]:
        with self._lock:
            if self._store is None:
                self._store = RouteIndexStore(
                    self._root_dir,
                    max_bytes=max(32, self._max_mb) * 1024 * 1024,
                    rolling_days=max(1, min(365, self._max_days)),
                )
            if self._engine is None:
                self._engine = RouteOracleEngine(self._store, oracle_source="local_fallback")
            return (self._store, self._engine)

    def activate(self, center_lat: float, center_lon: float) -> None:
        """Activate local regional streaming fallback centered near `(center_lat, center_lon)`."""
        if not getattr(settings, "route_oracle_local_fallback_enabled", True):
            return
        with self._lock:
            store, _ = self._ensure_store()
            self._center = (float(center_lat), float(center_lon))
            self._active = True
            if self._ingestor is None:
                self._ingestor = StreamingArchiveIngestor(
                    store,
                    AdsbLolArchiveDiscovery(),
                    spatial_center=self._center,
                    spatial_radius_km=self._radius_km,
                    poll_interval_s=3600.0,
                    max_days_per_cycle=2,
                    max_backfill_days=self._max_days,
                )
            else:
                self._ingestor.update_spatial_region(center_lat, center_lon, self._radius_km)

            if self._auto_start_ingestor and not self._ingestor.current_status().get("running"):
                logger.warning(
                    "route_oracle_local_fallback_activated center=(%.2f,%.2f) radius_km=%.0f max_days=%d max_mb=%d",
                    center_lat,
                    center_lon,
                    self._radius_km,
                    self._max_days,
                    self._max_mb,
                )
                self._ingestor.start()

    def pause(self) -> None:
        """Pause background regional streaming when central homelab oracle recovers."""
        with self._lock:
            self._active = False
            if self._ingestor is not None:
                self._ingestor.stop(timeout_s=3.0)
                logger.info("route_oracle_local_fallback_paused_homelab_recovered")

    def evaluate_route(self, query: RouteOracleQuery) -> RouteOracleDecision:
        self.activate(query.user_lat, query.user_lon)
        _, engine = self._ensure_store()
        return engine.evaluate_route(query)

    def project_next60_batch(
        self,
        *,
        user_lat: float,
        user_lon: float,
        alert_radius_km: float,
        now_utc: float,
        aircraft_list: Sequence[Next60AircraftInput],
        wind_dir_deg: float | None = None,
        wind_speed_kmh: float | None = None,
        include_corridor_cadence: bool = True,
    ) -> tuple[list[Next60ProjectionResult], list[Next60CorridorCadence]]:
        self.activate(user_lat, user_lon)
        _, engine = self._ensure_store()
        return engine.project_next60_batch(
            user_lat=user_lat,
            user_lon=user_lon,
            alert_radius_km=alert_radius_km,
            now_utc=now_utc,
            aircraft_list=aircraft_list,
            wind_dir_deg=wind_dir_deg,
            wind_speed_kmh=wind_speed_kmh,
            include_corridor_cadence=include_corridor_cadence,
        )

    def passes_near(self, callsigns: Sequence[str], *, user_lat: float, user_lon: float, **options: Any) -> dict[str, list[dict[str, Any]]]:
        self.activate(user_lat, user_lon)
        _, engine = self._ensure_store()
        return engine.passes_near(callsigns, user_lat=user_lat, user_lon=user_lon, **options)

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._store is None:
                return {
                    "active": False,
                    "initialized": False,
                    "max_days": self._max_days,
                    "max_mb": self._max_mb,
                    "radius_km": self._radius_km,
                }
            return {
                "active": self._active,
                "initialized": True,
                "max_days": self._max_days,
                "max_mb": self._max_mb,
                "radius_km": self._radius_km,
                "index": self._store.status_summary(),
                "ingestor": self._ingestor.current_status() if self._ingestor else {"running": False},
            }
