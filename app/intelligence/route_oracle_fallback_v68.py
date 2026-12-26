"""Community Automatic Local Regional Fallback Service for Route Oracle (v6.8).

Whenever the central homelab oracle (`https://routes.xtenrore.com`) is offline or
unreachable (circuit breaker OPEN), this lightweight local fallback automatically
activates inside any community Plane Alerts deployment:
- Uses the exact same `app.route_oracle` streaming `.tar` parser (ZERO raw `.tar` files saved).
- Keeps the traffic within 450 km around every place that was asked about in the last two weeks, and remembers for each
  day which regions it holds, so that a new place is filled in later.
- Defaults to 30d regional retention & 500 MB hard FIFO cap (7d ingested first within minutes;
  users can opt in up to 365d via `ROUTE_ORACLE_LOCAL_MAX_DAYS=365` in `settings_cli.py`).
- Downloads only while the homelab is really away, and pauses when the server has no room for extras.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Sequence

from app.config import settings
from app.storage_pressure import extras_paused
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
from app.route_oracle.regions import Region, Regions

logger = logging.getLogger(__name__)

_REGION_KEPT_S = 14 * 86400.0
_REGIONS_SAVED_EVERY_S = 3600.0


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
        self._asked: dict[Region, float] | None = None  # when somebody last asked about a place in it
        self._regions_saved = 0.0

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

    def _remember_region(self, store: RouteIndexStore, latitude: float, longitude: float) -> None:
        now = time.time()
        if self._asked is None:
            try:
                self._asked = {Region(*row[:3]): float(row[3]) for row in json.loads(store.get_meta("regions", "[]"))}
            except (TypeError, ValueError):
                self._asked = {}
        home = next((region for region in self._asked if region.is_home_of(latitude, longitude)), None)
        if home is None:
            home = Region(round(latitude, 1), round(longitude, 1), self._radius_km)
            self._regions_saved = 0.0
        self._asked[home] = now
        if now - self._regions_saved >= _REGIONS_SAVED_EVERY_S:
            self._asked = {region: at for region, at in self._asked.items() if now - at < _REGION_KEPT_S}
            store.set_meta("regions", json.dumps([[r.latitude, r.longitude, r.radius_km, at] for r, at in self._asked.items()]))
            self._regions_saved = now

    def _regions(self) -> Regions:
        return Regions((self._asked or {}).copy())

    def _wanted(self, latitude: float, longitude: float, *, download: bool) -> RouteOracleEngine:
        """The local archive for a question about this place. ``download`` lets it grow in the background."""
        store, engine = self._ensure_store()
        if not getattr(settings, "route_oracle_local_fallback_enabled", True):
            return engine
        with self._lock:
            self._remember_region(store, float(latitude), float(longitude))
            if self._ingestor is None:
                self._ingestor = StreamingArchiveIngestor(
                    store,
                    AdsbLolArchiveDiscovery(),
                    regions=self._regions,
                    may_run=lambda: not extras_paused(),
                    poll_interval_s=3600.0,
                    max_days_per_cycle=2,
                    max_backfill_days=self._max_days,
                )
            if download and self._auto_start_ingestor:
                self._active = True
                if not self._ingestor.current_status().get("running"):
                    logger.warning(
                        "route_oracle_local_fallback_activated regions=%d radius_km=%.0f max_days=%d max_mb=%d",
                        len(self._asked or ()), self._radius_km, self._max_days, self._max_mb,
                    )
                    self._ingestor.start()
        return engine

    @property
    def active(self) -> bool:
        return self._active

    def pause(self) -> None:
        """Stop downloading, the homelab is back. Called on the event loop, so it waits for nothing and nobody."""
        self._active = False
        if self._ingestor is not None:
            self._ingestor.stop(timeout_s=0.0)
            logger.info("route_oracle_local_fallback_paused_homelab_recovered")

    def evaluate_route(self, query: RouteOracleQuery, *, download: bool = True) -> RouteOracleDecision:
        return self._wanted(query.user_lat, query.user_lon, download=download).evaluate_route(query)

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
        download: bool = True,
    ) -> tuple[list[Next60ProjectionResult], list[Next60CorridorCadence]]:
        return self._wanted(user_lat, user_lon, download=download).project_next60_batch(
            user_lat=user_lat,
            user_lon=user_lon,
            alert_radius_km=alert_radius_km,
            now_utc=now_utc,
            aircraft_list=aircraft_list,
            wind_dir_deg=wind_dir_deg,
            wind_speed_kmh=wind_speed_kmh,
            include_corridor_cadence=include_corridor_cadence,
        )

    def passes_near(
        self, callsigns: Sequence[str], *, user_lat: float, user_lon: float, download: bool = True, **options: Any
    ) -> dict[str, list[dict[str, Any]]]:
        return self._wanted(user_lat, user_lon, download=download).passes_near(callsigns, user_lat=user_lat, user_lon=user_lon, **options)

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
