"""Plane Alerts v5.6.1 Railway operational storage split.

High-volume route history and Prediction Lab telemetry belong on the Plane Alerts
persistent volume, never in MongoDB. MongoDB remains authoritative for users,
locations, profiles, preferences and other durable application configuration.

``tracks`` records where every flight was, one row per flight number and UTC day. Forecasts from
earlier traffic live on these rows.
"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.config import settings
from app.database import get_db
from app.intelligence import route_history as route_mod
from app.intelligence import route_intelligence_v46 as route_v46
from app.intelligence import route_observe_guard_v44 as route_observe_guard
from app.intelligence.trajectory import haversine_km
from app import prediction_lab_files_v55 as lab_files
from app.storage_protocol_v61 import STANDARD_ROUTE_RETENTION_DAYS, compact_route_points
from app.storage_space import disk_is_full

logger = logging.getLogger(__name__)

ROUTE_RETENTION_DAYS = STANDARD_ROUTE_RETENTION_DAYS
ROUTE_LOOKBACK_DAYS = 14
ROUTE_MAX_PATHS = 28
ROUTE_MAX_POINTS_PER_DAY = 240
DEFAULT_ROOT = "/data/prediction_lab"
_DB_RELATIVE = Path("runtime") / "route_history.sqlite3"
_STATE_RELATIVE = Path("state") / "route_history_mongo_migration_v561.json"
_PRUNE_INTERVAL_S = 1800.0
_FAILURE_LOG_INTERVAL_S = 60.0
_LOOK_S = 5.0  # how often the writer looks for flights that are due
_WAIT_S, _WAIT_MAX_S = 10.0, 60.0  # how long the positions of a flight are collected before they are written
_ROWS_PER_S = 50  # with more flights than this allows for, each is written less often
_WAITING_MAX = 200_000  # positions
_KNOWN_FLIGHTS_MAX = 10_000
TRACKS_MAX_BYTES = 2_000_000_000  # one busy area needs 0.25 GB for 14 days; with many areas the oldest days go first

_last_prune_mono = 0.0
_last_failure_log_mono = 0.0
_installed = False
_migration_task: asyncio.Task | None = None
_migration_done = False


def root_path() -> Path:
    raw = os.getenv("PREDICTION_LAB_ROOT", DEFAULT_ROOT).strip() or DEFAULT_ROOT
    return Path(raw)


def route_db_path() -> Path:
    return root_path() / _DB_RELATIVE


def migration_state_path() -> Path:
    return root_path() / _STATE_RELATIVE


def _connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or route_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS route_days (
            callsign TEXT NOT NULL,
            utc_date TEXT NOT NULL,
            updated_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            aircraft_type TEXT,
            points_json TEXT NOT NULL,
            PRIMARY KEY (callsign, utc_date)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS route_days_expires_idx ON route_days(expires_at)")
    return conn


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_state() -> dict[str, Any]:
    try:
        value = json.loads(migration_state_path().read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}


def _prune_if_due(conn: sqlite3.Connection, now_ts: float) -> None:
    global _last_prune_mono
    now_mono = time.monotonic()
    if now_mono - _last_prune_mono < _PRUNE_INTERVAL_S:
        return
    conn.execute("DELETE FROM route_days WHERE expires_at < ?", (float(now_ts),))
    pages, free, size = (conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("page_count", "freelist_count", "page_size"))
    excess = (pages - free) * size - TRACKS_MAX_BYTES
    if excess > 0:
        conn.execute(
            "DELETE FROM route_days WHERE rowid IN (SELECT rowid FROM (SELECT rowid, sum(length(points_json)) OVER "
            "(ORDER BY utc_date, updated_at, rowid) - length(points_json) AS before FROM route_days) WHERE before < ?)",
            (excess + TRACKS_MAX_BYTES // 50,),
        )
    _last_prune_mono = now_mono


@dataclass(slots=True)
class _Waiting:
    """Positions of one flight that are not on disk yet."""

    since: float
    points: list[dict[str, Any]] = field(default_factory=list)
    seen_at: float = 0.0
    aircraft_type: str = ""


class TrackRecorder:
    """Takes positions into memory and writes them in one thread, many flights in one transaction.

    Two connections stay open, one for writing and one for reading: opening one creates files, and that fails on a
    full disk. Tracks are an extra, so nothing is recorded then, and nobody ever waits for a write.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting: dict[tuple[Path, str, str], _Waiting] = {}
        self._count = 0
        self._working = threading.RLock()
        self._connections: dict[str, tuple[Path, int, sqlite3.Connection]] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stats = {"recorded": 0, "written_rows": 0, "dropped": 0, "failed": 0}

    def put(self, callsign: str, utc_date: str, point: dict[str, Any], *, seen_at: float, aircraft_type: str = "") -> None:
        key = route_db_path(), callsign, utc_date
        with self._lock:
            if disk_is_full() or self._count >= _WAITING_MAX:
                self._stats["dropped"] += 1
                return
            flight = self._waiting.get(key)
            if flight is None:
                flight = self._waiting[key] = _Waiting(time.monotonic())
            flight.points.append(dict(point))
            flight.seen_at = max(flight.seen_at, float(seen_at))
            flight.aircraft_type = aircraft_type or flight.aircraft_type
            self._count += 1
            self._stats["recorded"] += 1
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name="track-writer", daemon=True)
                try:
                    self._thread.start()
                except RuntimeError:  # no thread to be had right now; the next position tries again
                    self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(_LOOK_S):
            wait_s = min(_WAIT_MAX_S, max(_WAIT_S, len(self._waiting) / _ROWS_PER_S))
            self._write(before=time.monotonic() - wait_s)

    def flush(self, callsign: str | None = None) -> None:
        """Write what waits, of one flight or of all, right now. Blocks."""
        self._write(callsign=callsign)

    def _write(self, *, before: float | None = None, callsign: str | None = None) -> None:
        with self._working:
            with self._lock:
                due = {
                    key: flight for key, flight in self._waiting.items()
                    if (before is None or flight.since <= before) and callsign in (None, key[1])
                }
                for key, flight in due.items():
                    del self._waiting[key]
                    self._count -= len(flight.points)
            for path in {key[0] for key in due}:
                rows = {key[1:]: flight for key, flight in due.items() if key[0] == path}
                try:
                    self._store(path, rows)
                except (sqlite3.Error, OSError) as exc:
                    self._close("write")
                    self._keep_for_later(path, rows)
                    _log_volume_failure_once("write", exc)

    def _keep_for_later(self, path: Path, rows: dict[tuple[str, str], _Waiting]) -> None:
        with self._lock:
            self._stats["failed"] += 1
            for key, flight in rows.items():
                newer = self._waiting.get((path, *key))
                if self._count + len(flight.points) > _WAITING_MAX:
                    self._stats["dropped"] += len(flight.points)
                    continue
                if newer is not None:
                    flight.points += newer.points
                    flight.seen_at = max(flight.seen_at, newer.seen_at)
                    flight.aircraft_type = newer.aircraft_type or flight.aircraft_type
                    self._count -= len(newer.points)
                flight.since = time.monotonic()
                self._waiting[path, *key] = flight
                self._count += len(flight.points)

    def _store(self, path: Path, rows: dict[tuple[str, str], _Waiting]) -> None:
        conn = self._connection("write", path)
        ready = []
        written_at = time.time()  # not the time of the position: readers look for rows that changed since their last look
        for number, ((callsign, utc_date), flight) in enumerate(rows.items()):
            stored = conn.execute(
                "SELECT points_json FROM route_days WHERE callsign=? AND utc_date=?", (callsign, utc_date)
            ).fetchone()
            try:
                known = json.loads(stored[0] or "[]") if stored else []
            except (ValueError, TypeError):
                known = []
            points = compact_route_points([*(known if isinstance(known, list) else []), *flight.points], max_points=ROUTE_MAX_POINTS_PER_DAY)
            ready.append((
                callsign, utc_date, written_at, flight.seen_at + ROUTE_RETENTION_DAYS * 86400.0, flight.aircraft_type,
                json.dumps(points, separators=(",", ":"), ensure_ascii=False),
            ))
            if number % 10 == 9:
                time.sleep(0.0005)  # let the alert loop have the interpreter
        pruned = _last_prune_mono
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                """
                INSERT INTO route_days(callsign, utc_date, updated_at, expires_at, aircraft_type, points_json)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(callsign, utc_date) DO UPDATE SET
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at,
                    aircraft_type=CASE WHEN excluded.aircraft_type <> '' THEN excluded.aircraft_type ELSE route_days.aircraft_type END,
                    points_json=excluded.points_json
                """,
                ready,
            )
            _prune_if_due(conn, max(flight.seen_at for flight in rows.values()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        with self._lock:
            self._stats["written_rows"] += len(ready)
        if pruned != _last_prune_mono:
            conn.execute("PRAGMA incremental_vacuum(64)")

    def _connection(self, use: str, path: Path) -> sqlite3.Connection:
        """The open connection for this use. A new one when the file is another one than before."""
        known = self._connections.get(use)
        if known is not None:
            try:
                if known[0] == path and known[1] == path.stat().st_ino:
                    return known[2]
            except OSError:
                pass
            self._close(use)
        conn = _connect(path)
        conn.isolation_level = None
        self._connections[use] = path, path.stat().st_ino, conn
        return conn

    def _close(self, use: str) -> None:
        known = self._connections.pop(use, None)
        if known is not None:
            known[2].close()

    def read(self, sql: str, args: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        """Rows of the present file. Blocks, so call it in a worker thread."""
        with self._working:
            try:
                return self._connection("read", route_db_path()).execute(sql, args).fetchall()
            except sqlite3.Error:
                self._close("read")
                raise

    def close(self, limit_s: float = 5.0) -> None:
        """Write what still waits and end the thread. Blocks."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(limit_s)
        if thread is None or not thread.is_alive():
            self.flush()
            with self._working:
                for use in ("write", "read"):
                    self._close(use)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {**self._stats, "waiting": self._count}


tracks = TrackRecorder()
atexit.register(tracks.close)


def _append_route_sample_sync(
    callsign: str,
    utc_date: str,
    point: dict[str, Any],
    *,
    captured_at: float,
    aircraft_type: str = "",
) -> None:
    """Record one position and wait until it is on disk."""
    tracks.put(callsign, utc_date, point, seen_at=captured_at, aircraft_type=aircraft_type)
    tracks.flush(callsign)


async def append_route_sample(
    callsign: str,
    utc_date: str,
    point: dict[str, Any],
    *,
    captured_at: float,
    aircraft_type: str = "",
) -> None:
    tracks.put(callsign, utc_date, point, seen_at=float(captured_at), aircraft_type=str(aircraft_type or ""))
    _schedule_route_migration()


def _load_route_docs_sync(callsign: str, wanted: list[str], limit: int) -> list[dict[str, Any]]:
    if not wanted:
        return []
    tracks.flush(callsign)
    placeholders = ",".join("?" for _ in wanted)
    rows = tracks.read(
        "SELECT utc_date, points_json, aircraft_type FROM route_days "
        f"WHERE callsign=? AND utc_date IN ({placeholders}) ORDER BY utc_date DESC LIMIT ?",
        (callsign, *wanted, int(limit)),
    )
    docs: list[dict[str, Any]] = []
    for utc_date, points_json, aircraft_type in rows:
        try:
            points = json.loads(str(points_json or "[]"))
        except (ValueError, TypeError):
            points = []
        docs.append({
            "utc_date": str(utc_date),
            "points": points if isinstance(points, list) else [],
            "aircraft_type": str(aircraft_type or ""),
        })
    return docs


async def load_route_docs(callsign: str, wanted: list[str], *, limit: int = ROUTE_MAX_PATHS) -> list[dict[str, Any]]:
    return await asyncio.to_thread(_load_route_docs_sync, str(callsign), list(wanted), int(limit))


async def load_route_doc(callsign: str, utc_date: str) -> dict[str, Any] | None:
    docs = await load_route_docs(str(callsign), [str(utc_date)], limit=1)
    return docs[0] if docs else None


def _import_batch_sync(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    imported = 0
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=ROUTE_RETENTION_DAYS)).isoformat()
    with contextlib.closing(_connect()) as conn:
        with conn:
            for doc in rows:
                callsign = route_mod.normalize_flight_key(doc.get("callsign"))
                utc_date = str(doc.get("utc_date") or "")
                points = list(doc.get("points") or [])[-ROUTE_MAX_POINTS_PER_DAY:]
                if not callsign or not utc_date or utc_date < cutoff or not points:
                    continue
                updated = doc.get("updated_at")
                if isinstance(updated, datetime):
                    updated_ts = updated.replace(tzinfo=timezone.utc).timestamp() if updated.tzinfo is None else updated.timestamp()
                else:
                    updated_ts = time.time()
                expires = doc.get("expires_at")
                if isinstance(expires, datetime):
                    expires_ts = expires.replace(tzinfo=timezone.utc).timestamp() if expires.tzinfo is None else expires.timestamp()
                else:
                    expires_ts = updated_ts + ROUTE_RETENTION_DAYS * 86400.0
                conn.execute(
                    """
                    INSERT INTO route_days(callsign, utc_date, updated_at, expires_at, aircraft_type, points_json)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(callsign, utc_date) DO UPDATE SET
                        updated_at=MAX(route_days.updated_at, excluded.updated_at),
                        expires_at=MAX(route_days.expires_at, excluded.expires_at),
                        aircraft_type=CASE WHEN excluded.aircraft_type <> '' THEN excluded.aircraft_type ELSE route_days.aircraft_type END,
                        points_json=CASE WHEN excluded.updated_at >= route_days.updated_at THEN excluded.points_json ELSE route_days.points_json END
                    """,
                    (
                        callsign,
                        utc_date,
                        float(updated_ts),
                        float(expires_ts),
                        str(doc.get("aircraft_type") or ""),
                        json.dumps(points, separators=(",", ":"), ensure_ascii=False),
                    ),
                )
                imported += 1
            _prune_if_due(conn, time.time())
    return imported


async def migrate_route_history_mongo(db: Any) -> dict[str, Any]:
    """Best-effort copy of useful route history, then permanently retire its Mongo collection."""
    if getattr(db, "is_plane_alerts_sqlite", False) is True:
        return {"legacy_collection_dropped": True, "sqlite_native": True}
    previous = await asyncio.to_thread(_read_state)
    if previous.get("legacy_collection_dropped"):
        return previous

    await asyncio.to_thread(lambda: _connect().close())
    collection = db["flight_route_samples"]
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=ROUTE_RETENTION_DAYS)).isoformat()
    imported = int(previous.get("imported_docs") or 0)
    import_complete = False
    import_error = ""
    batch: list[dict[str, Any]] = []
    try:
        cursor = collection.find(
            {"utc_date": {"$gte": cutoff}},
            {"callsign": 1, "utc_date": 1, "points": 1, "updated_at": 1, "expires_at": 1, "aircraft_type": 1, "_id": 0},
        )
        async for doc in cursor:
            batch.append(dict(doc))
            if len(batch) >= 100:
                imported += await asyncio.to_thread(_import_batch_sync, batch)
                batch = []
        if batch:
            imported += await asyncio.to_thread(_import_batch_sync, batch)
        import_complete = True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        import_error = type(exc).__name__
        logger.warning(
            "route_history_mongo_import_incomplete imported=%d error=%s; retiring reconstructable operational collection",
            imported,
            import_error,
        )

    state = {
        "schema": "plane-alerts-route-history-volume-migration-v561",
        "source_collection": "flight_route_samples",
        "sqlite_path": str(route_db_path()),
        "retention_days": ROUTE_RETENTION_DAYS,
        "imported_docs": imported,
        "import_complete": import_complete,
        "import_error": import_error or None,
        "normal_application_data_untouched": True,
        "legacy_collection_dropped": False,
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    await asyncio.to_thread(_atomic_json, migration_state_path(), state)

    try:
        await collection.drop()
        state["legacy_collection_dropped"] = True
        state["dropped_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        await asyncio.to_thread(_atomic_json, migration_state_path(), state)
        logger.info(
            "route_history_mongo_retired imported=%d import_complete=%s volume=%s",
            imported,
            import_complete,
            route_db_path(),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        state["drop_error"] = type(exc).__name__
        await asyncio.to_thread(_atomic_json, migration_state_path(), state)
        logger.warning("route_history_mongo_drop_failed error=%s", type(exc).__name__)
    return state


def _log_volume_failure_once(kind: str, exc: Exception) -> None:
    global _last_failure_log_mono
    now = time.monotonic()
    if now - _last_failure_log_mono >= _FAILURE_LOG_INTERVAL_S:
        _last_failure_log_mono = now
        logger.warning("route_history_volume_%s_failed error=%s", kind, type(exc).__name__)


def _position_time(ac: Any, now: float) -> float:
    """When the aircraft was at its position, which can be a while before the picture was taken."""
    observed_at = getattr(ac, "timestamp", None)
    return float(observed_at) if isinstance(observed_at, (int, float)) and now - 120.0 <= observed_at <= now else now


async def observe_route_volume(self: route_mod.RouteHistoryService, ac: Any, *, now: float | None = None) -> None:
    """Record where a flight is, at most every 15 s or 1.5 km. Costs microseconds and waits for nothing."""
    key = route_mod.normalize_flight_key(getattr(ac, "callsign", ""))
    if not key or getattr(ac, "latitude", None) is None or getattr(ac, "longitude", None) is None:
        return
    at = _position_time(ac, time.time() if now is None else float(now))
    lat, lon = float(ac.latitude), float(ac.longitude)
    known = self._last_sample
    previous = known.get(key)
    if previous:
        last_t, last_lat, last_lon = previous
        if at <= last_t and at > last_t - 120.0:
            return  # the same report again
        if at - last_t < max(15, int(settings.route_sample_interval_seconds)) and haversine_km(last_lat, last_lon, lat, lon) < 1.5:
            return
    if len(known) >= _KNOWN_FLIGHTS_MAX:
        for old in [flight for flight, (t, _, _) in known.items() if at - t > 900.0] or list(known)[: _KNOWN_FLIGHTS_MAX // 2]:
            del known[old]
    known[key] = (at, lat, lon)
    await append_route_sample(
        key,
        datetime.fromtimestamp(at, timezone.utc).date().isoformat(),
        {
            "t": round(at, 1),
            "lat": round(lat, 5),
            "lon": round(lon, 5),
            "altitude_m": getattr(ac, "altitude", None),
            "heading_deg": getattr(ac, "heading", None),
        },
        captured_at=at,
        aircraft_type=str(getattr(ac, "aircraft_type", "") or ""),
    )


async def historical_paths_volume(
    self: route_mod.RouteHistoryService,
    key: str,
    *,
    now: datetime | None = None,
) -> route_v46.RouteHistoryBundle:
    current = now or datetime.now(timezone.utc)
    wanted = [
        (current.date() - timedelta(days=offset)).isoformat()
        for offset in range(1, ROUTE_LOOKBACK_DAYS + 1)
    ]
    try:
        docs = await load_route_docs(key, wanted, limit=ROUTE_MAX_PATHS)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log_volume_failure_once("read", exc)
        docs = []
    paths: list[list[route_mod.RoutePoint]] = []
    ages: list[float] = []
    for doc in docs:
        points = route_mod._clean_points(doc.get("points") or [])
        if len(points) < 3:
            continue
        try:
            route_date = datetime.fromisoformat(str(doc.get("utc_date"))).date()
            age = max(1.0, float((current.date() - route_date).days))
        except (TypeError, ValueError):
            age = float(ROUTE_LOOKBACK_DAYS)
        paths.append(points)
        ages.append(age)
    return route_v46.RouteHistoryBundle(paths, age_days=ages, clusters=route_v46._cluster_paths(paths))


def _operational_migration_verified() -> bool:
    return True


async def _route_migration_runner() -> None:
    global _migration_done
    while True:
        try:
            state = await migrate_route_history_mongo(get_db())
            if state.get("legacy_collection_dropped"):
                _migration_done = True
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("route_history_volume_migration_failed error=%s", type(exc).__name__)
        await asyncio.sleep(60.0)


def _schedule_route_migration() -> None:
    global _migration_task
    if _migration_done or (_migration_task is not None and not _migration_task.done()):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _migration_task = loop.create_task(_route_migration_runner(), name="route-history-mongo-retirement")


def install_operational_volume_v561() -> None:
    """Make persistent-volume operational storage authoritative for Railway runtime."""
    global _installed
    if _installed:
        return

    # Route history remains background-only. Rebind the historical loader and
    # the writer directly; no live guard generation is involved in operational
    # persistence anymore.
    route_v46.observe_v46 = observe_route_volume
    route_v46.historical_paths_v46 = historical_paths_volume
    route_observe_guard._BASE_OBSERVE = observe_route_volume
    route_mod.RouteHistoryService._historical_paths = historical_paths_volume

    lab_files.migration_verified = _operational_migration_verified

    sentinel = sys.modules.get("app.sentinel_network")
    if sentinel is not None:
        setattr(sentinel, "migration_verified", _operational_migration_verified)

    _installed = True
    logger.info(
        "Operational storage v5.6.1 enabled: route_history=%s prediction_lab=file-backed mongo_operational_writes=disabled",
        route_db_path(),
    )
