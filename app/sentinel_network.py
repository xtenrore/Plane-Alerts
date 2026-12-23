"""Plane Alerts v5.5 file-backed high-risk Prediction Lab sentinel network.

Sentinels are shadow telemetry only. Fixed European high-risk areas are augmented
with privacy-safe regions centred on every currently delegated admin location.
No sentinel result can create/cancel an alert or modify the deterministic predictor.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.database import connect_db, get_db, system_status_col
from app.intelligence.route_history import normalize_flight_key
from app.next60_outcomes_v55 import resolve_next60_outcomes
from app.prediction_lab_files_v55 import append_evidence, migrate_prediction_lab_mongo, migration_verified, observer_ref, spool_snapshot
from app.storage_protocol_v61 import enforce_storage_protocol
from app.volume_headroom_v565 import prune_acknowledged_evidence, recover_critical_headroom
from app.worker import monitor
from app.worker.geo import haversine

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = max(20.0, float(os.getenv("SENTINEL_POLL_INTERVAL_SECONDS", "30") or 30.0))
RADIUS_NM = max(55, min(140, int(os.getenv("SENTINEL_RADIUS_NM", "90") or 90)))
PUBLIC_PROVIDERS = ("adsb.lol", "adsb.fi", "airplanes.live", "adsb.one")
ROUTE_TTL_DAYS = 8
MAX_POINTS_PER_ROUTE_DAY = 480
MAX_POINTS_PER_POLL = 80
ADMIN_REFRESH_S = 600.0
VOLUME_HEADROOM_CHECK_S = 300.0


@dataclass(frozen=True, slots=True)
class SentinelRegion:
    id: str
    name: str
    latitude: float
    longitude: float
    privacy_scope: str = "public-sentinel"


EUROPE_SENTINELS: tuple[SentinelRegion, ...] = (
    SentinelRegion("istanbul", "Istanbul / Marmara", 41.10, 28.75),
    SentinelRegion("london", "London / South East", 51.35, -0.20),
    SentinelRegion("frankfurt", "Frankfurt / Rhine-Main", 50.05, 8.55),
    SentinelRegion("paris", "Paris / Île-de-France", 49.00, 2.35),
    SentinelRegion("amsterdam", "Amsterdam / Benelux", 52.30, 4.80),
    SentinelRegion("madrid", "Madrid / Central Spain", 40.45, -3.55),
    SentinelRegion("rome", "Rome / Central Italy", 41.85, 12.45),
    SentinelRegion("vienna", "Vienna / Central Europe", 48.15, 16.35),
)

_last_saved: dict[tuple[str, str], tuple[float, float, float]] = {}
_region_provider_cursors: dict[str, int] = {}
_region_sample_cursors: dict[str, int] = {}
_admin_regions: tuple[SentinelRegion, ...] = ()
_admin_regions_refreshed = 0.0


def _source_freshness_text(ac: Any) -> str:
    value = getattr(ac, "source_freshness_s", None)
    if value is None:
        legacy = getattr(ac, "source_freshness", None)
        return "" if legacy is None else str(legacy)
    if isinstance(value, bool):
        return ""
    try:
        num = float(value)
        if math.isfinite(num):
            return str(round(num, 3))
    except (TypeError, ValueError):
        pass
    return str(value)


def _sample_point(ac: Any, now: float) -> dict[str, Any]:
    return {
        "t": round(now, 1), "lat": round(float(ac.latitude), 5), "lon": round(float(ac.longitude), 5),
        "altitude_m": getattr(ac, "altitude", None), "heading_deg": getattr(ac, "heading", None),
        "speed_kts": getattr(ac, "ground_speed", None), "vertical_rate_mps": getattr(ac, "vertical_rate_mps", None),
        "position_age_s": getattr(ac, "position_age_s", None), "source": str(getattr(ac, "source", "") or ""),
        "source_freshness": _source_freshness_text(ac), "data_quality": str(getattr(ac, "data_quality", "") or ""),
        "icao24": str(getattr(ac, "icao24", "") or "").lower(),
        "on_ground": getattr(ac, "on_ground", None),
    }


def _dedup_key(region_id: str, callsign: str, point: dict[str, Any]) -> tuple[str, str]:
    icao = str(point.get("icao24") or "").lower().strip()
    return (region_id, icao or callsign)


def _is_store_due(region_id: str, callsign: str, point: dict[str, Any]) -> bool:
    key = _dedup_key(region_id, callsign, point)
    now = float(point["t"]); lat = float(point["lat"]); lon = float(point["lon"])
    previous = _last_saved.get(key)
    if previous is not None:
        last_t, last_lat, last_lon = previous
        if now - last_t < 45.0 and haversine(last_lat, last_lon, lat, lon) < 1.2:
            return False
    return True


def _mark_stored(region_id: str, callsign: str, point: dict[str, Any]) -> None:
    key = _dedup_key(region_id, callsign, point)
    now = float(point["t"]); lat = float(point["lat"]); lon = float(point["lon"])
    _last_saved[key] = (now, lat, lon)
    if len(_last_saved) > 8192:
        cutoff = now - 3600.0
        for old_key, (seen_t, _, _) in list(_last_saved.items()):
            if seen_t < cutoff:
                _last_saved.pop(old_key, None)
        while len(_last_saved) > 8192:
            _last_saved.pop(next(iter(_last_saved)))


def _should_store(region_id: str, callsign: str, point: dict[str, Any]) -> bool:
    if not _is_store_due(region_id, callsign, point):
        return False
    _mark_stored(region_id, callsign, point)
    return True


def _is_airborne_candidate(ac: Any, point: dict[str, Any]) -> bool:
    if getattr(ac, "on_ground", None) is True:
        return False
    if point.get("altitude_m") is not None:
        return True
    spd = point.get("speed_kts")
    return spd is not None and float(spd) >= 30.0


def _select_region_rows(
    region_id: str,
    candidates: list[tuple[str, dict[str, Any], Any]],
    *,
    limit: int = MAX_POINTS_PER_POLL,
    sample_cursors: dict[str, int] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    if not candidates or limit <= 0:
        return []
    cursors = _region_sample_cursors if sample_cursors is None else sample_cursors
    cursor = cursors.get(region_id, 0)
    cursors[region_id] = cursor + 1

    airborne = [(cs, pt) for cs, pt, ac in candidates if _is_airborne_candidate(ac, pt)]
    surface = [(cs, pt) for cs, pt, ac in candidates if not _is_airborne_candidate(ac, pt)]

    def _take_rotating(tier: list[tuple[str, dict[str, Any]]], cap: int) -> list[tuple[str, dict[str, Any]]]:
        if not tier or cap <= 0:
            return []
        if len(tier) <= cap:
            return list(tier)
        step = max(1, cap // 2)
        start = (cursor * step) % len(tier)
        return [tier[(start + i) % len(tier)] for i in range(cap)]

    selected = _take_rotating(airborne, limit)
    if len(selected) < limit and surface:
        selected.extend(_take_rotating(surface, limit - len(selected)))
    return selected


def _live_sticky_public_providers() -> set[str]:
    """Return public providers currently pinned as sticky by live v35 user regions."""
    try:
        from app.worker.v35 import _shared_poller

        cursors = getattr(_shared_poller, "_provider_cursor", None)
        if not isinstance(cursors, dict) or not cursors:
            return set()
        return {
            PUBLIC_PROVIDERS[int(idx) % len(PUBLIC_PROVIDERS)]
            for idx in cursors.values()
        }
    except Exception:
        return set()


def _region_provider_candidates(
    region_id: str,
    manager: Any,
    region_cursors: dict[str, int] | None = None,
    *,
    default_offset: int = 0,
) -> list[str]:
    cursors = _region_provider_cursors if region_cursors is None else region_cursors
    cursor = cursors.get(region_id)
    if cursor is None:
        cursor = default_offset % len(PUBLIC_PROVIDERS)
    cursors[region_id] = (cursor + 1) % len(PUBLIC_PROVIDERS)
    rotated = [PUBLIC_PROVIDERS[(cursor + offset) % len(PUBLIC_PROVIDERS)] for offset in range(len(PUBLIC_PROVIDERS))]
    provider_map = getattr(manager, "_provider_by_name", None)
    if isinstance(provider_map, dict) and provider_map:
        runnable = [name for name in rotated if (p := provider_map.get(name)) is None or p.can_request_now()]
    else:
        runnable = rotated
    if len(runnable) > 1:
        sticky = _live_sticky_public_providers()
        if sticky:
            non_sticky = [name for name in runnable if name not in sticky]
            sticky_runnable = [name for name in runnable if name in sticky]
            if non_sticky:
                return [*non_sticky, *sticky_runnable]
    return runnable


async def _poll_sentinel_region(
    region: SentinelRegion,
    manager: Any,
    *,
    region_cursors: dict[str, int] | None = None,
    default_offset: int = 0,
) -> tuple[list[Any], str, dict[str, list[Any]]]:
    candidates = _region_provider_candidates(
        region.id,
        manager,
        region_cursors=region_cursors,
        default_offset=default_offset,
    )
    provider_map = getattr(manager, "_provider_by_name", None)
    for provider in candidates:
        if isinstance(provider_map, dict):
            provider_obj = provider_map.get(provider)
            if provider_obj is not None and not provider_obj.can_request_now():
                continue
        try:
            aircraft, by_provider = await manager.query_providers(
                latitude=region.latitude,
                longitude=region.longitude,
                radius_nm=RADIUS_NM,
                provider_names=[provider],
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("sentinel_provider_query_failed region=%s provider=%s", region.id, provider, exc_info=True)
            continue
        if aircraft:
            return aircraft, provider, by_provider
    return [], (candidates[0] if candidates else "none"), {}


async def _refresh_admin_regions(now_mono: float) -> tuple[SentinelRegion, ...]:
    global _admin_regions, _admin_regions_refreshed
    if now_mono - _admin_regions_refreshed < ADMIN_REFRESH_S:
        return _admin_regions
    try:
        db = get_db()
        admin_docs = [doc async for doc in db["users"].find({"is_admin": True, "setup_complete": True}, {"user_id": 1, "_id": 0})]
        ids = [int(doc["user_id"]) for doc in admin_docs if doc.get("user_id") is not None]
        if not ids:
            _admin_regions = ()
            _admin_regions_refreshed = now_mono
            return _admin_regions
        locations = [doc async for doc in db["locations"].find({"user_id": {"$in": ids}}, {"user_id": 1, "latitude": 1, "longitude": 1, "_id": 0})]
        regions: list[SentinelRegion] = []
        for loc in locations:
            try:
                user_id = int(loc["user_id"]); lat = float(loc["latitude"]); lon = float(loc["longitude"])
            except (KeyError, TypeError, ValueError):
                continue
            ref = observer_ref(user_id)
            region_id = "admin-" + hashlib.sha256(ref.encode("utf-8")).hexdigest()[:12]
            regions.append(SentinelRegion(region_id, "Admin configured location", lat, lon, "private-admin-sentinel"))
        _admin_regions = tuple(regions)
        _admin_regions_refreshed = now_mono
    except Exception:
        logger.debug("prediction_sentinel_admin_refresh_failed", exc_info=True)
    return _admin_regions


async def _legacy_record_region(region: SentinelRegion, rows: list[tuple[str, dict[str, Any]]], provider_name: str, now: float) -> int:
    if migration_verified() or not rows:
        return 0
    try:
        db = get_db()
    except Exception:
        return 0
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    expires_at = datetime.now(timezone.utc) + timedelta(days=ROUTE_TTL_DAYS)
    stored = 0
    for callsign, point in rows:
        try:
            await db["prediction_sentinel_routes"].update_one(
                {"sentinel_id": region.id, "callsign": callsign, "utc_date": day},
                {"$set": {"sentinel_id": region.id, "sentinel_name": region.name if region.privacy_scope == "public-sentinel" else "private-admin-sentinel", "callsign": callsign, "utc_date": day, "provider": provider_name, "updated_at": datetime.now(timezone.utc), "expires_at": expires_at}, "$push": {"points": {"$each": [point], "$slice": -MAX_POINTS_PER_ROUTE_DAY}}},
                upsert=True,
            )
            stored += 1
        except Exception:
            logger.debug("sentinel_legacy_store_failed region=%s callsign=%s", region.id, callsign, exc_info=True)
    return stored


async def _record_region(region: SentinelRegion, aircraft: list[Any], provider_name: str, now: float) -> int:
    candidates: list[tuple[str, dict[str, Any], Any]] = []
    for ac in aircraft:
        if not getattr(ac, "has_position", False):
            continue
        callsign = normalize_flight_key(getattr(ac, "callsign", ""))
        if not callsign:
            continue
        try:
            point = _sample_point(ac, now)
        except (TypeError, ValueError):
            continue
        if not _is_store_due(region.id, callsign, point):
            continue
        candidates.append((callsign, point, ac))
    rows = _select_region_rows(region.id, candidates, limit=MAX_POINTS_PER_POLL)
    if not rows:
        return 0
    for callsign, point in rows:
        _mark_stored(region.id, callsign, point)
    captured = datetime.fromtimestamp(now, timezone.utc)
    payload = {
        "kind": "sentinel_poll", "case_id": f"sentinel-{region.id}-{captured.strftime('%Y%m%d%H%M')}", "captured_at": captured,
        "sentinel_id": region.id, "sentinel_name": region.name if region.privacy_scope == "public-sentinel" else "admin-location",
        "privacy_scope": region.privacy_scope, "provider": provider_name, "coverage_missing": False,
        "coverage_mode": "public_adsb_rotating_high_risk_sentinel", "shadow_only": True,
        "points": [{"callsign": callsign, **point} for callsign, point in rows], "route_keys": sorted({callsign for callsign, _ in rows}),
    }
    await append_evidence(payload)
    await _legacy_record_region(region, rows, provider_name, now)
    return len(rows)


async def _ensure_migration() -> bool:
    # Railway v5.6.1+ marks the persistent file spool authoritative before this
    # coroutine runs. In that mode the legacy Mongo exporter is retired: retrying
    # a historical export against a full/slow Atlas cluster must never affect
    # live sentinel collection or flood production logs.
    if migration_verified():
        logger.info("prediction_lab_migration_retired file_backed_authoritative=true mongo_operational_writes=false")
        return True
    try:
        state = await migrate_prediction_lab_mongo(get_db())
        verified = bool(state.get("verified")); dropped = bool(state.get("legacy_collections_dropped"))
        logger.info("prediction_lab_migration_state verified=%s dropped=%s", verified, dropped)
        if verified and dropped:
            try:
                await connect_db(ensure_indexes=True)
            except Exception:
                logger.exception("prediction_lab_post_migration_index_retry_failed")
                return False
        return verified and dropped
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("prediction_lab_mongo_migration_failed")
        return False


async def _recover_volume_startup() -> None:
    try:
        result = await asyncio.to_thread(recover_critical_headroom)
        protocol = await asyncio.to_thread(enforce_storage_protocol)
        logger.warning(
            "prediction_lab_startup_volume_recovery archive_cleanup=%s synced_cleanup=%s protocol_tier=%s evicted_planes=%s free_before=%s free_after=%s",
            result.get("archive_cleanup"),
            result.get("synced_cleanup"),
            protocol.get("tier"),
            protocol.get("evicted_plane_rows"),
            result.get("before", {}).get("disk", {}).get("free"),
            protocol.get("free_after_bytes"),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("prediction_lab_startup_volume_recovery_failed")


async def _maintain_volume_headroom() -> None:
    try:
        result = await asyncio.to_thread(prune_acknowledged_evidence)
        protocol = await asyncio.to_thread(enforce_storage_protocol)
        if result.get("removed_files") or protocol.get("evicted_plane_rows") or protocol.get("reclaimed_sqlite_bytes"):
            logger.warning(
                "prediction_lab_spool_cleanup removed_files=%s removed_bytes=%s tier=%s evicted_planes=%s reclaimed_bytes=%s free_after=%s unsynced_untouched=true",
                result.get("removed_files"),
                result.get("removed_bytes"),
                protocol.get("tier"),
                protocol.get("evicted_plane_rows"),
                protocol.get("reclaimed_sqlite_bytes"),
                protocol.get("free_after_bytes"),
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("prediction_lab_volume_headroom_check_failed")


async def run_sentinel_network() -> None:
    region_cursor = 0
    # Emergency v5.6.6 recovery runs before the initial delay. It may remove
    # only a locally unverified historical operational-Mongo export plus normal
    # repository-acknowledged evidence. Raw unsynced evidence and runtime SQLite
    # stores are never candidates.
    await _recover_volume_startup()
    await asyncio.sleep(12.0)
    migration_done = await _ensure_migration()
    last_migration_attempt = time.monotonic(); last_spool_cleanup = time.monotonic(); last_next60_resolution = 0.0
    while True:
        started = time.monotonic()
        if not migration_done and started - last_migration_attempt >= 60.0:
            migration_done = await _ensure_migration(); last_migration_attempt = started
        if started - last_spool_cleanup >= VOLUME_HEADROOM_CHECK_S:
            await _maintain_volume_headroom()
            last_spool_cleanup = started
        if started - last_next60_resolution >= 60.0:
            try:
                outcome_counts = await resolve_next60_outcomes(get_db())
                if outcome_counts.get("resolved"):
                    logger.info("prediction_next60_outcomes %s", outcome_counts)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("prediction_next60_outcome_resolution_failed", exc_info=True)
            last_next60_resolution = started
        dynamic = await _refresh_admin_regions(started)
        regions = EUROPE_SENTINELS + dynamic
        region_idx = region_cursor % len(regions)
        region = regions[region_idx]
        region_cursor += 1
        stored = 0; aircraft_count = 0; provider = "none"
        try:
            manager = monitor.get_provider_manager()
            aircraft, provider, _ = await _poll_sentinel_region(region, manager, default_offset=region_idx)
            aircraft_count = len(aircraft)
            if aircraft:
                stored = await _record_region(region, aircraft, provider, time.time())
            try:
                snap = spool_snapshot()
                await system_status_col().update_one(
                    {"_id": "prediction_lab_sentinels"},
                    {"$set": {"enabled": True, "mode": "shadow-only-file-backed", "regions": len(regions), "public_regions": len(EUROPE_SENTINELS), "admin_regions": len(dynamic), "last_region": region.id, "last_provider": provider, "last_aircraft": aircraft_count, "last_points_stored": stored, "poll_interval_seconds": POLL_INTERVAL_S, "spool_written": snap.get("written", 0), "migration_verified": snap.get("migration_verified", False), "updated_at": datetime.now(timezone.utc)}}, upsert=True,
                )
            except Exception:
                logger.debug("sentinel_status_store_failed", exc_info=True)
            logger.info("prediction_sentinel_poll region=%s provider=%s aircraft=%d stored=%d file_backed=true", region.id, provider, aircraft_count, stored)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("prediction_sentinel_poll_failed region=%s provider=%s", region.id, provider)
        elapsed = time.monotonic() - started
        await asyncio.sleep(max(5.0, POLL_INTERVAL_S - elapsed))