"""Plane Alerts v6.1 storage clean-up: old plane data goes before the disk runs full.

Everything ages out after a while. When less than app/storage_space.py wants to keep free is left, old evidence
and old tracks are thinned out in a fixed order until there is room again.

Hard safety invariant:
Durable user/application collections (`users`, `locations`, `profiles`,
`preferences`, `camera_profiles`, and user `feedback`) are NEVER touched by any
retention or emergency eviction tier.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.prediction_lab_spool_v567 import ROUTINE_KINDS, compact_unsynced_raw
from app.storage_space import check_disks, disk_space
from app.volume_headroom_v565 import prune_acknowledged_evidence, purge_unverified_legacy_export

logger = logging.getLogger(__name__)

DEFAULT_ROOT = "/data/prediction_lab"

# Optimized v6.1 retention windows (days)
STANDARD_ROUTE_RETENTION_DAYS = max(3, int(os.getenv("PLANE_ROUTE_RETENTION_DAYS", "14") or "14"))
STANDARD_PASS_RETENTION_DAYS = max(7, int(os.getenv("PLANE_PASS_RETENTION_DAYS", "28") or "28"))
STANDARD_NOTIFICATION_RETENTION_DAYS = max(7, int(os.getenv("PLANE_NOTIFICATION_RETENTION_DAYS", "21") or "21"))

# Railway volume free-space watermarks (bytes)
SOFT_FREE_WATERMARK_BYTES = int(os.getenv("PLANE_STORAGE_SOFT_FREE_MB", "160") or "160") * 1024 * 1024
LOW_FREE_WATERMARK_BYTES = int(os.getenv("PLANE_STORAGE_LOW_FREE_MB", "96") or "96") * 1024 * 1024
CRITICAL_FREE_WATERMARK_BYTES = int(os.getenv("PLANE_STORAGE_CRITICAL_FREE_MB", "48") or "48") * 1024 * 1024
# Above this much free space the volume itself is under no pressure at all
AMPLE_FREE_BYTES = 8 * SOFT_FREE_WATERMARK_BYTES
_PRUNE_BATCH = 200
_DISK_CHECK_S = 15.0
_CLEAN_UP_INTERVAL_S = 300.0
_CLEAN_UP_WHEN_SHORT_S = 60.0
_FIRST_CLEAN_UP_AFTER_S = 20.0
EMERGENCY_FREE_WATERMARK_BYTES = int(os.getenv("PLANE_STORAGE_EMERGENCY_FREE_MB", "24") or "24") * 1024 * 1024

# Bounded per-DB byte budget so plane tracks stay compact even on large disks
MAX_ROUTE_DB_BYTES = int(os.getenv("PLANE_ROUTE_DB_MAX_MB", "96") or "96") * 1024 * 1024

_run_lock = threading.Lock()
_report_lock = threading.Lock()
_last_report: dict[str, Any] = {
    "tier": "uninitialized",
    "ran_at": None,
    "free_before_bytes": None,
    "free_after_bytes": None,
    "evicted_plane_rows": 0,
    "downsampled_plane_rows": 0,
    "evicted_notification_rows": 0,
    "evicted_pass_rows": 0,
    "evicted_routine_spool_files": 0,
    "reclaimed_sqlite_bytes": 0,
    "user_data_untouched": True,
}


def root_path(root: Path | None = None) -> Path:
    if root is not None:
        return Path(root)
    raw = os.getenv("PREDICTION_LAB_ROOT", DEFAULT_ROOT).strip() or DEFAULT_ROOT
    return Path(raw)


def last_protocol_report() -> dict[str, Any]:
    with _report_lock:
        return dict(_last_report)


def quantize_route_point(point: dict[str, Any]) -> dict[str, Any]:
    """Quantize a single plane breadcrumb point to compact JSON fields."""
    out: dict[str, Any] = {}
    if "t" in point and point["t"] is not None:
        out["t"] = round(float(point["t"]), 1)
    if "lat" in point and point["lat"] is not None:
        out["lat"] = round(float(point["lat"]), 4)
    if "lon" in point and point["lon"] is not None:
        out["lon"] = round(float(point["lon"]), 4)
    alt = point.get("altitude_m")
    if alt is not None:
        out["altitude_m"] = int(round(float(alt)))
    hdg = point.get("heading_deg")
    if hdg is not None:
        out["heading_deg"] = int(round(float(hdg))) % 360
    return out


def _approx_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dlat = (lat2 - lat1) * 111.32
    dlon = (lon2 - lon1) * 111.32 * math.cos(math.radians((lat1 + lat2) * 0.5))
    return math.hypot(dlat, dlon)


def _heading_delta_deg(h1: float | None, h2: float | None) -> float:
    if h1 is None or h2 is None:
        return 0.0
    return abs((float(h2) - float(h1) + 180.0) % 360.0 - 180.0)


def compact_route_points(points: list[dict[str, Any]], *, max_points: int = 240) -> list[dict[str, Any]]:
    """Quantize plane breadcrumbs and thin redundant straight-line segments on long tracks."""
    if not points:
        return []
    quantized = [quantize_route_point(p) for p in points if isinstance(p, dict) and "lat" in p and "lon" in p]
    if len(quantized) <= 12:
        return quantized[-max_points:]

    compacted: list[dict[str, Any]] = [quantized[0]]
    for idx in range(1, len(quantized) - 1):
        prev = compacted[-1]
        curr = quantized[idx]
        nxt = quantized[idx + 1]
        dist_km = _approx_km(float(prev["lat"]), float(prev["lon"]), float(curr["lat"]), float(curr["lon"]))
        dt = float(curr.get("t", 0.0)) - float(prev.get("t", 0.0))
        alt_diff = abs(float(curr.get("altitude_m") or 0.0) - float(prev.get("altitude_m") or 0.0))
        turn = _heading_delta_deg(prev.get("heading_deg"), curr.get("heading_deg")) + _heading_delta_deg(
            curr.get("heading_deg"), nxt.get("heading_deg")
        )
        # Drop nearly stationary or straight-and-level dense interior breadcrumbs
        if dist_km < 0.20 and alt_diff < 30.0:
            continue
        if 0.0 <= dt < 40.0 and turn <= 3.0 and alt_diff < 45.0 and dist_km < 4.5:
            continue
        compacted.append(curr)
    compacted.append(quantized[-1])

    if len(compacted) > max_points:
        compacted = downsample_points(compacted, max_points)
    return compacted


def downsample_points(points: list[dict[str, Any]], target_count: int) -> list[dict[str, Any]]:
    """Deterministically downsample a plane track while preserving start and end points."""
    target = max(2, int(target_count))
    if len(points) <= target:
        return list(points)
    last_idx = len(points) - 1
    chosen_indices = sorted({0, last_idx, *(int(round(i * last_idx / (target - 1))) for i in range(target))})
    return [points[i] for i in chosen_indices]


def _holds_data(path: Path) -> bool:
    """Whether there is a database to clean up. Never open() it to look inside: closing a plain file handle drops
    the locks of every SQLite connection this process has on the same file (POSIX rules), and the next program that
    comes along would then delete the write-ahead log in use. A damaged file is reported by sqlite3 itself."""
    try:
        return path.is_file() and path.stat().st_size >= 100
    except OSError:
        return False


def _sqlite_bundle_bytes(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{path}{suffix}")
        try:
            if candidate.is_file():
                total += int(candidate.stat().st_size)
        except OSError:
            continue
    return total


def reclaim_sqlite_pages(path: Path, *, full_vacuum: bool = False) -> int:
    """Give the pages of deleted rows back to the disk."""
    if not _holds_data(path):
        return 0
    before = _sqlite_bundle_bytes(path)
    try:
        conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
        try:
            auto_mode, unused, pages, page_size = (
                int(conn.execute(f"PRAGMA {name}").fetchone()[0]) for name in ("auto_vacuum", "freelist_count", "page_count", "page_size")
            )
            space = disk_space(path)
            if auto_mode == 2:
                conn.execute("PRAGMA incremental_vacuum")
            elif full_vacuum and unused > pages // 4 and space is not None and space.free > 2 * pages * page_size:
                # Rewrites the whole file once, which needs as much room again. After that it can shrink in steps.
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("VACUUM")
            conn.execute(f"PRAGMA wal_checkpoint({'TRUNCATE' if full_vacuum else 'PASSIVE'})")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("sqlite_page_reclaim_skipped path=%s error=%s", path, type(exc).__name__)
        return 0
    return max(0, before - _sqlite_bundle_bytes(path))


def classify_storage_tier(free_bytes: int | None, *, route_db_bytes: int = 0, keep_free_bytes: int = 0) -> str:
    """Classify how short the disk is. ``keep_free_bytes``: what this disk is meant to have free at all times."""
    if free_bytes is not None and free_bytes >= 0:
        if free_bytes < CRITICAL_FREE_WATERMARK_BYTES:
            return "critical_low_storage"
        if free_bytes < LOW_FREE_WATERMARK_BYTES:
            return "low_storage"
        if free_bytes < max(SOFT_FREE_WATERMARK_BYTES, keep_free_bytes):
            return "soft_pressure"
        if free_bytes >= AMPLE_FREE_BYTES:
            # The budget below exists for small hosted volumes. On a disk with plenty of room a large track
            # database is no reason to thin out anything.
            return "healthy"
    if route_db_bytes > MAX_ROUTE_DB_BYTES:
        return "low_storage"
    if route_db_bytes > int(MAX_ROUTE_DB_BYTES * 0.80):
        return "soft_pressure"
    return "healthy"


# SQL for the alert history, which is stored as JSON documents (app/local_database_v55.py).
_HAS_FEEDBACK = "coalesce(nullif(json_extract(payload,'$.feedback'),''), nullif(json_extract(payload,'$.feedback_reason'),''), nullif(json_extract(payload,'$.user_note'),''))"
_LAST_EVENT = "coalesce(" + ",".join(
    f"json_extract(payload,'$.{field}{part}')" for field in ("last_event_at", "first_notified_at") for part in (".value", "")
) + ")"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _load_protected_plane_keys(notification_db: Path) -> tuple[set[str], set[str]]:
    """Extract callsigns that triggered user alerts and notification IDs with feedback."""
    if not _holds_data(notification_db):
        return set(), set()
    try:
        conn = sqlite3.connect(notification_db, timeout=3.0)
        try:
            if not _has_table(conn, "plane_documents"):
                return set(), set()
            source = "FROM plane_documents WHERE collection='notification_history' AND json_valid(payload)"
            callsigns = conn.execute(f"SELECT json_group_array(DISTINCT upper(trim(json_extract(payload,'$.callsign')))) {source}").fetchone()[0]
            feedback = conn.execute(f"SELECT json_group_array(doc_key) {source} AND {_HAS_FEEDBACK} IS NOT NULL").fetchone()[0]
            return {name for name in json.loads(callsigns) if name}, set(json.loads(feedback))
        finally:
            conn.close()
    except sqlite3.Error:
        return set(), set()


def _prune_route_db(
    route_db: Path,
    *,
    tier: str,
    now_ts: float,
    alerted_callsigns: set[str],
    free_bytes_fn,
    target_free_bytes: int,
) -> tuple[int, int]:
    """Prune and downsample plane route tracks according to storage protocol tier.

    SQLite picks the rows, so only tracks that are really thinned are read, and each of them once. Tracks of
    flights that users were alerted about stay longer.
    """
    if not _holds_data(route_db):
        return 0, 0
    evicted = 0
    downsampled = 0
    today = datetime.fromtimestamp(now_ts, timezone.utc).date()

    def days_ago(days: int) -> str:
        return (today - timedelta(days=days)).isoformat()

    points = "CASE WHEN json_valid(points_json) THEN json_array_length(points_json) ELSE 0 END"
    not_alerted = "upper(callsign) NOT IN (SELECT value FROM json_each(?))"
    alerted = json.dumps(sorted(alerted_callsigns))
    try:
        conn = sqlite3.connect(route_db, timeout=5.0)
        try:
            if not _has_table(conn, "route_days"):
                return 0, 0

            def delete(where: str, *values: Any) -> int:
                removed = conn.execute(f"DELETE FROM route_days WHERE {where}", values).rowcount
                conn.commit()
                return max(0, int(removed or 0))

            # 1. Always enforce standard TTL & date retention (14 days default)
            evicted += delete("expires_at < ? OR utc_date < ?", float(now_ts), days_ago(STANDARD_ROUTE_RETENTION_DAYS))
            if tier == "healthy":
                return evicted, downsampled

            # 2. Tier >= soft_pressure: evict short transient non-alerted tracks (>48h, <=3 pts)
            #    and downsample tracks >7d to <=60 points
            recent_ts = now_ts - 2 * 86400.0
            evicted += delete(f"updated_at < ? AND {points} <= 3 AND {not_alerted}", recent_ts, alerted)
            short = tier in {"low_storage", "critical_low_storage"}
            if short:
                evicted += delete(f"utc_date < ? OR (utc_date < ? AND {not_alerted})", days_ago(10), days_ago(5), alerted)
            max_points = 40 if short else 60
            while rows := conn.execute(
                f"SELECT callsign, utc_date, points_json FROM route_days WHERE utc_date < ? AND {points} > ? LIMIT ?",
                (days_ago(7), max_points, _PRUNE_BATCH),
            ).fetchall():
                conn.executemany(
                    "UPDATE route_days SET points_json=? WHERE callsign=? AND utc_date=?",
                    [
                        (json.dumps(downsample_points(compact_route_points(json.loads(text), max_points=max_points), max_points), separators=(",", ":"), ensure_ascii=False), callsign, utc_date)
                        for callsign, utc_date, text in rows
                    ],
                )
                conn.commit()
                downsampled += len(rows)

            # 3. Tier == critical_low_storage: delete the least useful tracks, but only as many as it takes
            #    (non-alerted oldest first; protect most recent 48h of alerted planes). When all of them would
            #    not be enough, something else fills the disk, and the forecasts keep what they are made from.
            if tier == "critical_low_storage":
                needed = max(target_free_bytes - int(free_bytes_fn() or 0), _sqlite_bundle_bytes(route_db) - MAX_ROUTE_DB_BYTES)
                ranked = conn.execute(
                    f"SELECT callsign, utc_date, length(points_json) FROM route_days WHERE updated_at < ? OR {not_alerted} "
                    f"ORDER BY {not_alerted} DESC, updated_at",
                    (recent_ts, alerted, alerted),
                ).fetchall()
                doomed = []
                for callsign, utc_date, size in ranked if sum(size for _, _, size in ranked) >= needed else ():
                    if needed <= 0:
                        break
                    needed -= size
                    doomed.append((callsign, utc_date))
                conn.executemany("DELETE FROM route_days WHERE callsign=? AND utc_date=?", doomed)
                conn.commit()
                evicted += len(doomed)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("storage_protocol_route_prune_failed error=%s", type(exc).__name__)
    return evicted, downsampled


def _prune_notification_db(
    notification_db: Path,
    *,
    tier: str,
    now_ts: float,
    feedback_notif_ids: set[str],
) -> int:
    """Prune expired operational notification history while preserving feedback-linked records."""
    if not _holds_data(notification_db):
        return 0
    keep_days = STANDARD_NOTIFICATION_RETENTION_DAYS
    if tier == "low_storage":
        keep_days = min(keep_days, 10)
    elif tier == "critical_low_storage":
        keep_days = min(keep_days, 5)
    cutoff_iso = datetime.fromtimestamp(now_ts - keep_days * 86400.0, timezone.utc).isoformat()
    try:
        conn = sqlite3.connect(notification_db, timeout=5.0)
        try:
            if not _has_table(conn, "plane_documents"):
                return 0
            # Look first and delete then: looking takes long, and nobody can save anything during a DELETE.
            old = conn.execute(
                "SELECT json_group_array(doc_key) FROM plane_documents WHERE collection='notification_history' AND json_valid(payload) "
                f"AND {_LAST_EVENT} < ? AND {_HAS_FEEDBACK} IS NULL AND doc_key NOT IN (SELECT value FROM json_each(?))",
                (cutoff_iso, json.dumps(sorted(feedback_notif_ids))),
            ).fetchone()[0]
            removed = conn.execute(
                "DELETE FROM plane_documents WHERE collection='notification_history' AND doc_key IN (SELECT value FROM json_each(?))", (old,)
            ).rowcount
            conn.commit()
            return max(0, int(removed or 0))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("storage_protocol_notification_prune_failed error=%s", type(exc).__name__)
    return 0


def _prune_pass_db(pass_db: Path, *, tier: str, now_ts: float) -> int:
    """Prune compact `/next60` pass-pattern rows beyond retention window."""
    if not _holds_data(pass_db):
        return 0
    keep_days = STANDARD_PASS_RETENTION_DAYS
    if tier == "critical_low_storage":
        keep_days = min(keep_days, 14)
    cutoff_ts = now_ts - keep_days * 86400.0
    try:
        conn = sqlite3.connect(pass_db, timeout=5.0)
        try:
            if not _has_table(conn, "next60_passes"):
                return 0
            cur = conn.execute("DELETE FROM next60_passes WHERE observed_at < ?", (float(cutoff_ts),))
            conn.commit()
            return max(0, int(cur.rowcount or 0))
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def _prune_stale_routine_raw_spool(base: Path, *, now_ts: float) -> int:
    """In critical low storage ONLY, drop >24h routine sampling JSON while protecting feedback/bug events."""
    raw_dir = base / "raw"
    if not raw_dir.exists():
        return 0
    cutoff = now_ts - 24 * 3600.0
    removed = 0
    for item in sorted(raw_dir.rglob("*.json")):
        if item.name.endswith(".synced"):
            continue
        try:
            st = item.stat()
            if st.st_mtime >= cutoff:
                continue
            payload = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        kind = str(payload.get("kind") or payload.get("event_type") or "")
        if kind in ROUTINE_KINDS and not payload.get("feedback_reason") and not payload.get("user_note"):
            try:
                item.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def enforce_storage_protocol(
    *,
    root: Path | None = None,
    now_ts: float | None = None,
    simulated_free_bytes: int | None = None,
) -> dict[str, Any]:
    """Clean up once. When a run is still going, its predecessor's report is returned instead."""
    if not _run_lock.acquire(blocking=False):
        return last_protocol_report()
    try:
        return _enforce_storage_protocol(root_path(root), now_ts, simulated_free_bytes)
    finally:
        _run_lock.release()


def _enforce_storage_protocol(base: Path, now_ts: float | None, simulated_free_bytes: int | None) -> dict[str, Any]:
    current_ts = float(time.time() if now_ts is None else now_ts)
    if not base.exists():
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            return {
                "tier": "root_missing",
                "ran_at": datetime.fromtimestamp(current_ts, timezone.utc).isoformat().replace("+00:00", "Z"),
                "free_before_bytes": None,
                "free_after_bytes": None,
                "evicted_plane_rows": 0,
                "downsampled_plane_rows": 0,
                "evicted_notification_rows": 0,
                "evicted_pass_rows": 0,
                "evicted_routine_spool_files": 0,
                "reclaimed_sqlite_bytes": 0,
                "user_data_untouched": True,
            }

    space = disk_space(base)

    def _get_free() -> int | None:
        if simulated_free_bytes is not None:
            return int(simulated_free_bytes)
        current = disk_space(base)
        return current.free if current is not None else None

    runtime_dir = base / "runtime"
    route_db = runtime_dir / "route_history.sqlite3"
    notification_db = Path(os.getenv("NOTIFICATION_TELEMETRY_DB_PATH", "").strip() or runtime_dir / "notification_history.sqlite3").expanduser()
    pass_db = runtime_dir / "next60_passes.sqlite3"
    horizon_db = runtime_dir / "horizon_masks.sqlite3"

    free_before = _get_free()
    keep_free = space.keep_free if space is not None and simulated_free_bytes is None else 0

    def _tier(free: int | None) -> str:
        return classify_storage_tier(free, route_db_bytes=_sqlite_bundle_bytes(route_db), keep_free_bytes=keep_free)

    tier = _tier(free_before)

    # Step 1: Always prune repository-acknowledged *.synced spool files
    synced_res = prune_acknowledged_evidence(
        root=base,
        target_free_bytes=max(SOFT_FREE_WATERMARK_BYTES, keep_free),
    )

    # Step 2: Compact raw JSON spool on soft/low pressure; purge unverified archive on critical
    if tier in {"soft_pressure", "low_storage", "critical_low_storage"}:
        compact_unsynced_raw(root=base, force=(tier == "critical_low_storage"))
    if tier == "critical_low_storage":
        purge_unverified_legacy_export(root=base)

    # Step 3: Old evidence first: keep the Prediction Lab within its budget and the disk above what stays free
    governor_report: dict[str, Any] = {}
    try:
        from app.prediction_lab_v66 import PredictionLabStorageGovernor

        governor_report = PredictionLabStorageGovernor(base).enforce_budget()
    except Exception:
        logger.exception("prediction_lab_storage_governor_failed")

    # Step 4: Prune & downsample plane data across SQLite runtime stores. Without pressure the old entries
    # expire by themselves (app/local_database_v55.py), so the alert history is left alone.
    remaining = _tier(_get_free())
    alerted_callsigns: set[str] = set()
    feedback_notif_ids: set[str] = set()
    evicted_notifs = 0
    if remaining != "healthy":
        alerted_callsigns, feedback_notif_ids = _load_protected_plane_keys(notification_db)
        evicted_notifs = _prune_notification_db(
            notification_db,
            tier=remaining,
            now_ts=current_ts,
            feedback_notif_ids=feedback_notif_ids,
        )
    evicted_planes, downsampled_planes = _prune_route_db(
        route_db,
        tier=remaining,
        now_ts=current_ts,
        alerted_callsigns=alerted_callsigns,
        free_bytes_fn=_get_free,
        target_free_bytes=LOW_FREE_WATERMARK_BYTES,
    )
    evicted_passes = _prune_pass_db(pass_db, tier=remaining, now_ts=current_ts)

    evicted_routine_spool = 0
    if tier == "critical_low_storage":
        evicted_routine_spool = _prune_stale_routine_raw_spool(base, now_ts=current_ts)

    # Step 5: Reclaim freed SQLite pages & WAL files back to the OS filesystem
    reclaimed_bytes = 0
    full_vac = remaining in {"low_storage", "critical_low_storage"}
    for db_file in (route_db, notification_db, pass_db, horizon_db):
        reclaimed_bytes += reclaim_sqlite_pages(db_file, full_vacuum=full_vac)

    free_after = _get_free()
    report = {
        "tier": tier,
        "ran_at": datetime.fromtimestamp(current_ts, timezone.utc).isoformat().replace("+00:00", "Z"),
        "free_before_bytes": free_before,
        "free_after_bytes": free_after,
        "route_db_bytes": _sqlite_bundle_bytes(route_db),
        "notification_db_bytes": _sqlite_bundle_bytes(notification_db),
        "pass_db_bytes": _sqlite_bundle_bytes(pass_db),
        "synced_files_removed": int(synced_res.get("removed_files", 0) or 0),
        "evidence_files_removed": int(governor_report.get("deleted_files", 0) or 0),
        "evidence_bytes": int(governor_report.get("used_after_bytes", 0) or 0),
        "keep_free_bytes": keep_free,
        "evicted_plane_rows": evicted_planes,
        "downsampled_plane_rows": downsampled_planes,
        "evicted_notification_rows": evicted_notifs,
        "evicted_pass_rows": evicted_passes,
        "evicted_routine_spool_files": evicted_routine_spool,
        "reclaimed_sqlite_bytes": reclaimed_bytes,
        "protected_alerted_callsigns": len(alerted_callsigns),
        "protected_feedback_notifications": len(feedback_notif_ids),
        "user_data_untouched": True,
    }
    with _report_lock:
        _last_report.clear()
        _last_report.update(report)

    if tier != "healthy" or evicted_planes or evicted_notifs or reclaimed_bytes:
        logger.info(
            "storage_protocol tier=%s evicted_planes=%d downsampled_planes=%d evicted_notifs=%d reclaimed_bytes=%d free_after=%s user_data_untouched=true",
            tier,
            evicted_planes,
            downsampled_planes,
            evicted_notifs,
            reclaimed_bytes,
            free_after,
        )
    return report


async def storage_maintenance_loop() -> None:
    """Watch the disks and clean up every five minutes, or every minute while space is short."""
    last, following = float("-inf"), time.monotonic() + _FIRST_CLEAN_UP_AFTER_S
    while True:
        try:
            short = (await asyncio.to_thread(check_disks))["state"] in {"low", "full"}
            if time.monotonic() >= (min(following, last + _CLEAN_UP_WHEN_SHORT_S) if short else following):
                last = time.monotonic()
                following = last + _CLEAN_UP_INTERVAL_S
                await asyncio.to_thread(enforce_storage_protocol)
                await asyncio.to_thread(check_disks)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("storage_maintenance_failed")
        await asyncio.sleep(_DISK_CHECK_S)
