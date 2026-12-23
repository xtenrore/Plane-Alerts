"""Plane Alerts v6.1 Railway Storage Optimization & Low-Storage Eviction Protocol.

Optimizes persistent-volume and operational SQLite footprint on Railway while
ensuring older plane telemetry ages out deterministically and low-storage pressure
triggers a prioritized plane-data eviction ladder before disk exhaustion can occur.

Hard safety invariant:
Durable user/application collections (`users`, `locations`, `profiles`,
`preferences`, `camera_profiles`, and user `feedback`) are NEVER touched by any
retention or emergency eviction tier.
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.prediction_lab_spool_v567 import ROUTINE_KINDS, compact_unsynced_raw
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
EMERGENCY_FREE_WATERMARK_BYTES = int(os.getenv("PLANE_STORAGE_EMERGENCY_FREE_MB", "24") or "24") * 1024 * 1024

# Bounded per-DB byte budget so plane tracks stay compact even on large disks
MAX_ROUTE_DB_BYTES = int(os.getenv("PLANE_ROUTE_DB_MAX_MB", "96") or "96") * 1024 * 1024

SQLITE_MAGIC = b"SQLite format 3\x00"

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


def _is_valid_sqlite_file(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 100:
            return False
        with path.open("rb") as handle:
            return handle.read(16) == SQLITE_MAGIC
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
    """Reclaim deleted SQLite pages and truncate WAL so Railway sees real free bytes."""
    if not _is_valid_sqlite_file(path):
        return 0
    before = _sqlite_bundle_bytes(path)
    try:
        conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            mode_row = conn.execute("PRAGMA auto_vacuum").fetchone()
            auto_mode = int(mode_row[0]) if mode_row else 0
            if full_vacuum and auto_mode == 0:
                conn.execute("VACUUM")
            elif auto_mode == 2:
                conn.execute("PRAGMA incremental_vacuum")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("sqlite_page_reclaim_skipped path=%s error=%s", path, type(exc).__name__)
        return 0
    after = _sqlite_bundle_bytes(path)
    return max(0, before - after)


def _decode_document(payload: str) -> dict[str, Any]:
    """Decode a ``plane_documents`` payload, including its tagged datetimes."""
    from app.local_database_v55 import _loads

    return _loads(payload)


def _as_iso_utc(value: Any) -> str:
    if isinstance(value, datetime):
        aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return aware.astimezone(timezone.utc).isoformat()
    return str(value or "")


def classify_storage_tier(free_bytes: int | None, *, route_db_bytes: int = 0) -> str:
    """Classify current Railway volume pressure into deterministic protocol tiers."""
    if free_bytes is not None and free_bytes >= 0:
        if free_bytes < CRITICAL_FREE_WATERMARK_BYTES:
            return "critical_low_storage"
        if free_bytes < LOW_FREE_WATERMARK_BYTES:
            return "low_storage"
        if free_bytes < SOFT_FREE_WATERMARK_BYTES:
            return "soft_pressure"
    if route_db_bytes > MAX_ROUTE_DB_BYTES:
        # The byte budget exists for small hosted volumes. A disk with plenty of room is
        # not "low" because one database is large; treating it so deleted lab evidence.
        if free_bytes is not None and free_bytes >= AMPLE_FREE_BYTES:
            return "soft_pressure"
        return "low_storage"
    if route_db_bytes > int(MAX_ROUTE_DB_BYTES * 0.80):
        return "soft_pressure"
    return "healthy"


def _load_protected_plane_keys(notification_db: Path) -> tuple[set[str], set[str]]:
    """Extract callsigns that triggered user alerts and notification IDs with feedback."""
    alerted_callsigns: set[str] = set()
    feedback_notif_ids: set[str] = set()
    if not _is_valid_sqlite_file(notification_db):
        return alerted_callsigns, feedback_notif_ids
    try:
        conn = sqlite3.connect(notification_db, timeout=3.0)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "plane_documents" in tables:
                rows = conn.execute(
                    "SELECT doc_key, payload FROM plane_documents WHERE collection='notification_history'"
                ).fetchall()
                for doc_id, raw_json in rows:
                    try:
                        doc = _decode_document(str(raw_json or "{}"))
                    except (ValueError, TypeError):
                        continue
                    cs = str(doc.get("callsign") or "").strip().upper()
                    if cs:
                        alerted_callsigns.add(cs)
                    if doc.get("feedback") or doc.get("feedback_reason") or doc.get("user_note"):
                        feedback_notif_ids.add(str(doc_id))
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return alerted_callsigns, feedback_notif_ids


def _prune_route_db(
    route_db: Path,
    *,
    tier: str,
    now_ts: float,
    alerted_callsigns: set[str],
    free_bytes_fn,
    target_free_bytes: int,
) -> tuple[int, int]:
    """Prune and downsample plane route tracks according to storage protocol tier."""
    if not _is_valid_sqlite_file(route_db):
        return 0, 0
    evicted = 0
    downsampled = 0
    now_dt = datetime.fromtimestamp(now_ts, timezone.utc)
    standard_cutoff_date = (now_dt.date() - timedelta(days=STANDARD_ROUTE_RETENTION_DAYS)).isoformat()

    try:
        conn = sqlite3.connect(route_db, timeout=5.0)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "route_days" not in tables:
                return 0, 0

            # 1. Always enforce standard TTL & date retention (14 days default)
            cur = conn.execute(
                "DELETE FROM route_days WHERE expires_at < ? OR utc_date < ?",
                (float(now_ts), standard_cutoff_date),
            )
            evicted += max(0, int(cur.rowcount or 0))
            conn.commit()

            if tier == "healthy":
                return evicted, downsampled

            # 2. Tier >= soft_pressure: evict short transient non-alerted tracks (>48h, <=3 pts)
            #    and downsample tracks >7d to <=60 points
            cutoff_48h = now_ts - 2 * 86400.0
            cutoff_7d_date = (now_dt.date() - timedelta(days=7)).isoformat()
            rows = conn.execute(
                "SELECT callsign, utc_date, updated_at, points_json FROM route_days"
            ).fetchall()
            to_delete: list[tuple[str, str]] = []
            to_update: list[tuple[str, str, str]] = []
            for callsign, utc_date, updated_at, points_json in rows:
                cs = str(callsign or "").upper()
                is_alerted = cs in alerted_callsigns
                try:
                    pts = json.loads(str(points_json or "[]"))
                    if not isinstance(pts, list):
                        pts = []
                except (ValueError, TypeError):
                    pts = []

                if not is_alerted and float(updated_at or 0.0) < cutoff_48h and len(pts) <= 3:
                    to_delete.append((str(callsign), str(utc_date)))
                    continue

                if tier in {"low_storage", "critical_low_storage"}:
                    non_alerted_cutoff = (now_dt.date() - timedelta(days=5)).isoformat()
                    alerted_cutoff = (now_dt.date() - timedelta(days=10)).isoformat()
                    if (not is_alerted and str(utc_date) < non_alerted_cutoff) or (
                        is_alerted and str(utc_date) < alerted_cutoff
                    ):
                        to_delete.append((str(callsign), str(utc_date)))
                        continue

                max_older_pts = 40 if tier in {"low_storage", "critical_low_storage"} else 60
                if str(utc_date) < cutoff_7d_date and len(pts) > max_older_pts:
                    reduced = downsample_points(compact_route_points(pts, max_points=max_older_pts), max_older_pts)
                    to_update.append(
                        (
                            json.dumps(reduced, separators=(",", ":"), ensure_ascii=False),
                            str(callsign),
                            str(utc_date),
                        )
                    )

            if to_delete:
                conn.executemany("DELETE FROM route_days WHERE callsign=? AND utc_date=?", to_delete)
                evicted += len(to_delete)
            if to_update:
                conn.executemany("UPDATE route_days SET points_json=? WHERE callsign=? AND utc_date=?", to_update)
                downsampled += len(to_update)
            conn.commit()

            # 3. Tier == critical_low_storage: batch-delete lowest-utility plane tracks
            #    (non-alerted oldest planes first; protect most recent 48h of alerted planes)
            if tier == "critical_low_storage":
                protected_recent_ts = now_ts - 2 * 86400.0
                remaining = conn.execute(
                    "SELECT callsign, utc_date, updated_at FROM route_days ORDER BY updated_at ASC"
                ).fetchall()
                ranked: list[tuple[int, float, str, str]] = []
                for callsign, utc_date, updated_at in remaining:
                    cs = str(callsign or "").upper()
                    upd = float(updated_at or 0.0)
                    is_alerted = cs in alerted_callsigns
                    if is_alerted and upd >= protected_recent_ts:
                        continue
                    ranked.append((1 if is_alerted else 0, upd, str(callsign), str(utc_date)))
                ranked.sort(key=lambda item: (item[0], item[1]))

                batch_size = 200
                for offset in range(0, len(ranked), batch_size):
                    current_free = free_bytes_fn()
                    current_db = _sqlite_bundle_bytes(route_db)
                    if (
                        current_free is not None
                        and current_free >= target_free_bytes
                        and current_db <= MAX_ROUTE_DB_BYTES
                    ):
                        break
                    chunk = [(cs, dt) for _, _, cs, dt in ranked[offset : offset + batch_size]]
                    if not chunk:
                        break
                    conn.executemany("DELETE FROM route_days WHERE callsign=? AND utc_date=?", chunk)
                    conn.commit()
                    evicted += len(chunk)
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
    if not _is_valid_sqlite_file(notification_db):
        return 0
    keep_days = STANDARD_NOTIFICATION_RETENTION_DAYS
    if tier == "low_storage":
        keep_days = min(keep_days, 10)
    elif tier == "critical_low_storage":
        keep_days = min(keep_days, 5)
    cutoff_iso = datetime.fromtimestamp(now_ts - keep_days * 86400.0, timezone.utc).isoformat()
    removed = 0
    try:
        conn = sqlite3.connect(notification_db, timeout=5.0)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "plane_documents" not in tables:
                return 0
            rows = conn.execute(
                "SELECT doc_key, payload FROM plane_documents WHERE collection='notification_history'"
            ).fetchall()
            to_delete: list[tuple[str,]] = []
            for doc_id, raw_json in rows:
                sid = str(doc_id)
                if sid in feedback_notif_ids:
                    continue
                try:
                    doc = _decode_document(str(raw_json or "{}"))
                except (ValueError, TypeError):
                    continue
                if doc.get("feedback") or doc.get("feedback_reason") or doc.get("user_note"):
                    continue
                last_evt = _as_iso_utc(doc.get("last_event_at") or doc.get("first_notified_at"))
                if last_evt and last_evt < cutoff_iso:
                    to_delete.append((sid,))
            if to_delete:
                conn.executemany(
                    "DELETE FROM plane_documents WHERE collection='notification_history' AND doc_key=?",
                    to_delete,
                )
                conn.commit()
                removed = len(to_delete)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("storage_protocol_notification_prune_failed error=%s", type(exc).__name__)
    return removed


def _prune_pass_db(pass_db: Path, *, tier: str, now_ts: float) -> int:
    """Prune compact `/next60` pass-pattern rows beyond retention window."""
    if not _is_valid_sqlite_file(pass_db):
        return 0
    keep_days = STANDARD_PASS_RETENTION_DAYS
    if tier == "critical_low_storage":
        keep_days = min(keep_days, 14)
    cutoff_ts = now_ts - keep_days * 86400.0
    try:
        conn = sqlite3.connect(pass_db, timeout=5.0)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "next60_passes" not in tables:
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
    """Execute the deterministic v6.1 Railway storage optimization & low-storage eviction protocol."""
    base = root_path(root)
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

    def _get_free() -> int | None:
        if simulated_free_bytes is not None:
            return int(simulated_free_bytes)
        try:
            return int(shutil.disk_usage(base).free)
        except OSError:
            return None

    runtime_dir = base / "runtime"
    route_db = runtime_dir / "route_history.sqlite3"
    notification_db = runtime_dir / "notification_history.sqlite3"
    pass_db = runtime_dir / "next60_passes.sqlite3"
    horizon_db = runtime_dir / "horizon_masks.sqlite3"

    free_before = _get_free()
    route_bytes_before = _sqlite_bundle_bytes(route_db)
    tier = classify_storage_tier(free_before, route_db_bytes=route_bytes_before)

    # Step 1: Always prune repository-acknowledged *.synced spool files
    synced_res = prune_acknowledged_evidence(
        root=base,
        target_free_bytes=SOFT_FREE_WATERMARK_BYTES,
    )

    # Step 2: Compact raw JSON spool on soft/low pressure; purge unverified archive on critical
    if tier in {"soft_pressure", "low_storage", "critical_low_storage"}:
        compact_unsynced_raw(root=base, force=(tier == "critical_low_storage"))
    if tier == "critical_low_storage":
        purge_unverified_legacy_export(root=base)

    # Step 3: Load protected user-alert callsigns & feedback-linked notifications
    alerted_callsigns, feedback_notif_ids = _load_protected_plane_keys(notification_db)

    # Step 4: Prune & downsample plane data across SQLite runtime stores
    evicted_planes, downsampled_planes = _prune_route_db(
        route_db,
        tier=tier,
        now_ts=current_ts,
        alerted_callsigns=alerted_callsigns,
        free_bytes_fn=_get_free,
        target_free_bytes=LOW_FREE_WATERMARK_BYTES,
    )
    evicted_notifs = _prune_notification_db(
        notification_db,
        tier=tier,
        now_ts=current_ts,
        feedback_notif_ids=feedback_notif_ids,
    )
    evicted_passes = _prune_pass_db(pass_db, tier=tier, now_ts=current_ts)

    evicted_routine_spool = 0
    if tier == "critical_low_storage":
        evicted_routine_spool = _prune_stale_routine_raw_spool(base, now_ts=current_ts)

    # Enforce v6.6 configurable PREDICTION_LAB_MAX_GB (20 GB owner / 2 GB community default)
    # via lossless .ndjson.gz compaction + oldest-first FIFO deletion!
    governor_report: dict[str, Any] = {}
    try:
        from app.prediction_lab_v66 import PredictionLabStorageGovernor
        governor_report = PredictionLabStorageGovernor(base).enforce_budget()
    except Exception:
        logger.debug("prediction_lab_storage_governor_failed", exc_info=True)

    # Step 5: Reclaim freed SQLite pages & WAL files back to the OS filesystem
    reclaimed_bytes = 0
    full_vac = tier in {"low_storage", "critical_low_storage"}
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
            "railway_storage_protocol tier=%s evicted_planes=%d downsampled_planes=%d evicted_notifs=%d reclaimed_bytes=%d free_after=%s user_data_untouched=true",
            tier,
            evicted_planes,
            downsampled_planes,
            evicted_notifs,
            reclaimed_bytes,
            free_after,
        )
    return report
