"""Day-partitioned SQLite Route Index Store with 365-day rolling retention & FIFO disk cap.

Architecture:
- `<root>/manifest.sqlite3`:
    - `ingested_days`: per-UTC-date status (`complete`, `in_progress`, `failed`), repo, tag,
      leg counts, file size bytes, ingested_at, and the regions it covers (empty = the whole world).
    - `discovery_meta`: latest active repo & discovery timestamp.
- `<root>/days/YYYY-MM-DD.sqlite3`:
    - Immutable per-day SQLite database written atomically via `.tmp` + `os.replace()`.
    - Indexed by `(callsign, start_ts)`, `(origin_icao, dest_icao, start_ts)`, and
      `cell_times(cell_id, first_ts, last_ts, leg)`: who was in which 0.5 deg cell and when, sorted that way, so
      that `/next60` reads one short stretch of the file. Files of older releases have `leg_cells(cell_id, leg_id)`
      instead, which leads to thousands of scattered reads; `convert_old_day` turns them into the new form.
    - Evicting expired days (>365d) or enforcing the FIFO disk cap (40 GB homelab /
      500 MB community local fallback) is an instant `O(1)` file delete with zero VACUUM lag!
    - A flight that is in the air at 00:00 UTC has one piece in each of two files. They are put together
      when they are read, so it does not matter in which order the days were downloaded.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterable, Sequence
import zlib

from .geo_math import bbox_for_radius, cells_covering_radius, point_to_segment_distance_km, spatial_cell_id
from .leg_segmenter import stitch_midnight_legs
from .models import ANOMALY_GO_AROUND, DiscoveredRelease, EarlierPass, FlightLeg
from .regions import Regions
from .track_codec import decode_positions, decode_track_blob, encode_track_blob

logger = logging.getLogger(__name__)

DEFAULT_HOMELAB_MAX_GB = 40.0
DEFAULT_FALLBACK_MAX_MB = 500.0
DEFAULT_ROLLING_DAYS = 365
_DAY_S = 86400.0
_MIDNIGHT_GAP_S = 900.0
_DAY_LIST_S = 30.0


def _day_start(utc_date: str) -> float:
    return datetime.fromisoformat(utc_date).replace(tzinfo=timezone.utc).timestamp()


def _utc_date(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()


_CELL_TIMES = """
    CREATE TABLE cell_times (
        cell_id TEXT NOT NULL,
        first_ts REAL NOT NULL,
        last_ts REAL NOT NULL,
        leg INTEGER NOT NULL,
        PRIMARY KEY (cell_id, first_ts, leg)
    ) WITHOUT ROWID
"""


def _has_cell_times(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'cell_times'").fetchone() is not None


def _times_by_cell(way: Iterable[tuple[float, float, float]]) -> dict[str, tuple[float, float]]:
    """From when to when a flight was in each cell. A stretch between two points counts for the cells at both ends."""
    times: dict[str, list[float]] = {}
    before, before_ts = "", 0.0
    for ts, lat, lon in way:
        cell = spatial_cell_id(lat, lon)
        if before:
            times[before][1] = ts
        if cell != before:
            known = times.get(cell)
            if known is None:
                times[cell] = [before_ts if before else ts, ts]
            else:
                known[1] = ts
        before, before_ts = cell, ts
    return {cell: (first, last) for cell, (first, last) in times.items()}


def _closest_pass(way: Sequence[tuple[float, float, float]], lat: float, lon: float) -> tuple[float, float]:
    """Distance and moment of the closest point of a way given as (time, latitude, longitude)."""
    best_km, best_ts = math.inf, 0.0
    for (t0, lat0, lon0), (t1, lat1, lon1) in zip(way, way[1:]):
        km, along = point_to_segment_distance_km(lat, lon, lat0, lon0, lat1, lon1)
        if km < best_km:
            best_km, best_ts = km, t0 + along * (t1 - t0)
    return best_km, best_ts


class RouteIndexStore:
    """Thread-safe day-partitioned SQLite store for compact callsign & corridor flight legs."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        max_bytes: int = int(DEFAULT_HOMELAB_MAX_GB * (1024**3)),
        rolling_days: int = DEFAULT_ROLLING_DAYS,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.days_dir = self.root_dir / "days"
        self.manifest_path = self.root_dir / "manifest.sqlite3"
        self.max_bytes = max(32 * 1024 * 1024, int(max_bytes))
        self.rolling_days = max(1, min(366, int(rolling_days)))
        self._lock = threading.RLock()
        self._days: tuple[float, dict[str, Regions | None]] | None = None
        self._converted: set[str] = set()

        self.days_dir.mkdir(parents=True, exist_ok=True)
        self._init_manifest()

    def _connect_manifest(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.manifest_path, timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _init_manifest(self) -> None:
        with self._lock:
            conn = self._connect_manifest()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS ingested_days (
                        utc_date TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        repo_full_name TEXT NOT NULL DEFAULT '',
                        tag_name TEXT NOT NULL DEFAULT '',
                        source_variant TEXT NOT NULL DEFAULT '',
                        leg_count INTEGER NOT NULL DEFAULT 0,
                        trace_count INTEGER NOT NULL DEFAULT 0,
                        go_around_count INTEGER NOT NULL DEFAULT 0,
                        db_size_bytes INTEGER NOT NULL DEFAULT 0,
                        raw_tar_bytes INTEGER NOT NULL DEFAULT 0,
                        ingested_at REAL NOT NULL DEFAULT 0,
                        error_text TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE IF NOT EXISTS discovery_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    """
                )
                if "regions" not in {row[1] for row in conn.execute("PRAGMA table_info(ingested_days)")}:
                    conn.execute("ALTER TABLE ingested_days ADD COLUMN regions TEXT NOT NULL DEFAULT ''")
                conn.commit()
            finally:
                conn.close()

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            conn = self._connect_manifest()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO discovery_meta(key, value, updated_at) VALUES (?, ?, ?)",
                    (str(key), str(value), time.time()),
                )
                conn.commit()
            finally:
                conn.close()

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            conn = self._connect_manifest()
            try:
                row = conn.execute("SELECT value FROM discovery_meta WHERE key = ?", (str(key),)).fetchone()
                return str(row[0]) if row else default
            finally:
                conn.close()

    def day_db_path(self, utc_date: str) -> Path:
        return self.days_dir / f"{utc_date}.sqlite3"

    def mark_day_in_progress(self, release: DiscoveredRelease) -> None:
        """A day that is downloaded again for a new region stays complete and in use until the new file is there."""
        with self._lock:
            conn = self._connect_manifest()
            try:
                conn.execute(
                    """
                    INSERT INTO ingested_days(
                        utc_date, status, repo_full_name, tag_name, source_variant,
                        raw_tar_bytes, ingested_at, error_text
                    ) VALUES (?, 'in_progress', ?, ?, ?, ?, ?, '')
                    ON CONFLICT(utc_date) DO UPDATE SET
                        status='in_progress', repo_full_name=excluded.repo_full_name, tag_name=excluded.tag_name,
                        source_variant=excluded.source_variant, raw_tar_bytes=excluded.raw_tar_bytes,
                        ingested_at=excluded.ingested_at, error_text=''
                    WHERE status <> 'complete'
                    """,
                    (
                        release.utc_date,
                        release.repo_full_name,
                        release.tag_name,
                        release.source_variant,
                        release.total_size_bytes,
                        time.time(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def mark_day_failed(self, utc_date: str, error_text: str) -> None:
        with self._lock:
            conn = self._connect_manifest()
            try:
                conn.execute(
                    """
                    INSERT INTO ingested_days(utc_date, status, ingested_at, error_text)
                    VALUES (?, 'failed', ?, ?)
                    ON CONFLICT(utc_date) DO UPDATE SET
                        status='failed',
                        ingested_at=excluded.ingested_at,
                        error_text=excluded.error_text
                    WHERE status <> 'complete'
                    """,
                    (utc_date, time.time(), str(error_text)[:500]),
                )
                conn.commit()
            finally:
                conn.close()

    def write_day_partition(
        self,
        utc_date: str,
        legs: Iterable[FlightLeg],
        *,
        release: DiscoveredRelease | None = None,
        trace_count: int = 0,
        reference_utc: datetime | None = None,
        regions: Regions | None = None,
    ) -> dict[str, Any]:
        """Atomically persist all FlightLegs for `utc_date` into `days/YYYY-MM-DD.sqlite3`."""
        final_path = self.day_db_path(utc_date)
        tmp_path = self.days_dir / f".{utc_date}.sqlite3.tmp.{os.getpid()}"
        if tmp_path.exists():
            tmp_path.unlink()

        conn = sqlite3.connect(tmp_path)
        leg_count = 0
        ga_count = 0
        try:
            conn.execute("PRAGMA journal_mode=OFF")
            conn.execute("PRAGMA synchronous=OFF")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.executescript(
                """
                CREATE TABLE legs (
                    leg_id TEXT PRIMARY KEY,
                    callsign TEXT NOT NULL,
                    icao24_hint TEXT NOT NULL DEFAULT '',
                    origin_icao TEXT NOT NULL DEFAULT '',
                    dest_icao TEXT NOT NULL DEFAULT '',
                    start_ts REAL NOT NULL,
                    end_ts REAL NOT NULL,
                    min_lat REAL NOT NULL,
                    max_lat REAL NOT NULL,
                    min_lon REAL NOT NULL,
                    max_lon REAL NOT NULL,
                    iata_season TEXT NOT NULL DEFAULT '',
                    dominant_heading_sector TEXT NOT NULL DEFAULT 'UNK',
                    wind_regime TEXT NOT NULL DEFAULT 'UNK',
                    anomaly_flags INTEGER NOT NULL DEFAULT 0,
                    go_around_idx INTEGER,
                    go_around_lat REAL,
                    go_around_lon REAL,
                    go_around_airport_icao TEXT NOT NULL DEFAULT '',
                    holding_start_idx INTEGER,
                    holding_end_idx INTEGER,
                    holding_loops INTEGER NOT NULL DEFAULT 0,
                    point_count INTEGER NOT NULL,
                    blob BLOB NOT NULL
                );
                """
            )
            conn.execute(_CELL_TIMES)

            leg_rows: list[tuple[Any, ...]] = []
            cell_rows: list[tuple[str, float, float, int]] = []

            def _flush() -> None:
                if leg_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO legs(
                            rowid, leg_id, callsign, icao24_hint, origin_icao, dest_icao, start_ts, end_ts,
                            min_lat, max_lat, min_lon, max_lon, iata_season, dominant_heading_sector, wind_regime,
                            anomaly_flags, go_around_idx, go_around_lat, go_around_lon, go_around_airport_icao,
                            holding_start_idx, holding_end_idx, holding_loops, point_count, blob
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        leg_rows,
                    )
                    leg_rows.clear()
                if cell_rows:
                    conn.executemany("INSERT OR IGNORE INTO cell_times VALUES (?, ?, ?, ?)", cell_rows)
                    cell_rows.clear()

            for leg in legs:
                if not leg.points:
                    continue
                blob = encode_track_blob(leg.points)
                if not blob:
                    continue

                leg_count += 1
                leg_rows.append(
                    (
                        leg_count,
                        leg.leg_id,
                        leg.callsign,
                        leg.icao24_hint,
                        leg.origin_icao,
                        leg.dest_icao,
                        leg.start_ts,
                        leg.end_ts,
                        leg.min_lat,
                        leg.max_lat,
                        leg.min_lon,
                        leg.max_lon,
                        leg.iata_season,
                        leg.dominant_heading_sector,
                        leg.wind_regime,
                        leg.anomaly_flags,
                        leg.go_around_idx,
                        leg.go_around_lat,
                        leg.go_around_lon,
                        leg.go_around_airport_icao,
                        leg.holding_start_idx,
                        leg.holding_end_idx,
                        leg.holding_loops,
                        len(leg.points),
                        blob,
                    )
                )
                way = ((p.timestamp, p.latitude, p.longitude) for p in leg.points)
                cell_rows += [(cell, first, last, leg_count) for cell, (first, last) in _times_by_cell(way).items()]
                if leg.has_go_around:
                    ga_count += 1
                if len(leg_rows) >= 2000:
                    _flush()

            _flush()
            conn.executescript(
                """
                CREATE INDEX idx_legs_callsign ON legs(callsign, start_ts);
                CREATE INDEX idx_legs_od ON legs(origin_icao, dest_icao, start_ts);
                """
            )
            conn.commit()
        except Exception:
            conn.close()
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        else:
            conn.close()

        os.replace(tmp_path, final_path)
        db_size = final_path.stat().st_size

        with self._lock:
            mconn = self._connect_manifest()
            try:
                mconn.execute(
                    """
                    INSERT OR REPLACE INTO ingested_days(
                        utc_date, status, repo_full_name, tag_name, source_variant,
                        leg_count, trace_count, go_around_count, db_size_bytes,
                        raw_tar_bytes, ingested_at, error_text, regions
                    ) VALUES (?, 'complete', ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                    """,
                    (
                        utc_date,
                        release.repo_full_name if release else "",
                        release.tag_name if release else "",
                        release.source_variant if release else "local",
                        leg_count,
                        trace_count,
                        ga_count,
                        db_size,
                        release.total_size_bytes if release else 0,
                        time.time(),
                        regions.as_text() if regions is not None else "",
                    ),
                )
                mconn.commit()
            finally:
                mconn.close()
            self._days = None

        evicted = self.enforce_retention_and_cap(reference_utc=reference_utc)
        return {
            "utc_date": utc_date,
            "leg_count": leg_count,
            "trace_count": trace_count,
            "go_around_count": ga_count,
            "db_size_bytes": db_size,
            "evicted_days": evicted,
        }

    def _complete_days(self) -> dict[str, Regions | None]:
        """Complete days, newest first, with the regions each one covers (None = the whole world)."""
        known = self._days
        if known is not None and time.monotonic() - known[0] < _DAY_LIST_S:
            return known[1]
        with self._lock:
            conn = self._connect_manifest()
            try:
                rows = conn.execute(
                    "SELECT utc_date, regions FROM ingested_days WHERE status = 'complete' ORDER BY utc_date DESC"
                ).fetchall()
            finally:
                conn.close()
            stored = {path.stem for path in self.days_dir.glob("*.sqlite3")}
            parsed: dict[str, Regions | None] = {}
            for _, text in rows:
                if text not in parsed:
                    parsed[text] = Regions.from_text(text)
            days = {str(day): parsed[text] for day, text in rows if day in stored}
            self._days = time.monotonic(), days
        return days

    def list_complete_days(self) -> list[str]:
        """Return all complete ingested UTC dates sorted newest-first."""
        return list(self._complete_days())

    def priority_backfill_queue(
        self,
        *,
        reference_utc: datetime | None = None,
        max_days: int | None = None,
        regions: Regions | None = None,
    ) -> list[date]:
        """Dates to download, the last week first: those that are missing, then those that lack one of ``regions``."""
        ref = (reference_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        total_days = min(self.rolling_days, int(max_days)) if max_days is not None else self.rolling_days
        have = self._complete_days()
        missing: list[date] = []
        lacking: list[date] = []
        # Offset 1 = yesterday UTC (newest published release), down to total_days
        for offset in range(1, total_days + 1):
            d = ref.date() - timedelta(days=offset)
            if d.isoformat() not in have:
                missing.append(d)
            elif regions is not None:
                stored = have[d.isoformat()]
                if stored is None or not set(regions.all) <= set(stored.all):
                    lacking.append(d)
        week_ago = ref.date() - timedelta(days=7)
        return [d for part in (True, False) for days in (missing, lacking) for d in days if (d >= week_ago) is part]

    def convert_old_day(self, *, days: int = 16) -> str | None:
        """Bring one day file of an older release into the present form. Returns its date, or None when none is left."""
        for day in self.list_complete_days()[:days]:
            if day in self._converted:
                continue
            conn = sqlite3.connect(self.day_db_path(day), timeout=15.0, isolation_level=None)
            try:
                if not _has_cell_times(conn):
                    # Collected in a temporary table, so that the file is only locked for the few seconds of the exchange.
                    conn.execute("CREATE TEMP TABLE found (cell_id TEXT, first_ts REAL, last_ts REAL, leg INTEGER)")
                    legs = conn.execute("SELECT rowid, blob FROM legs")
                    while part := legs.fetchmany(500):
                        conn.executemany("INSERT INTO found VALUES (?, ?, ?, ?)", [
                            (cell, first, last, leg) for leg, blob in part
                            for cell, (first, last) in _times_by_cell(decode_positions(blob, 0.0, math.inf)).items()
                        ])
                        time.sleep(0.002)
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DROP TABLE leg_cells")  # first, so that the new table takes its place in the file
                    conn.execute(_CELL_TIMES)
                    conn.execute("INSERT OR IGNORE INTO cell_times SELECT * FROM found ORDER BY cell_id, first_ts, leg")
                    conn.execute("COMMIT")
                    return day
            finally:
                conn.close()
                self._converted.add(day)
        return None

    def total_disk_bytes(self) -> int:
        total = 0
        if self.manifest_path.is_file():
            total += self.manifest_path.stat().st_size
        for p in self.days_dir.glob("*.sqlite3"):
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    def enforce_retention_and_cap(self, *, reference_utc: datetime | None = None) -> list[str]:
        """Prune partitions older than rolling_days AND enforce FIFO `max_bytes` cap."""
        ref = (reference_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        oldest_allowed = (ref.date() - timedelta(days=self.rolling_days)).isoformat()
        evicted: list[str] = []

        with self._lock:
            # 1. Remove partitions older than rolling 365-day window
            all_files = sorted(self.days_dir.glob("*.sqlite3"))
            for f in all_files:
                dstr = f.stem
                if dstr < oldest_allowed:
                    try:
                        f.unlink()
                        evicted.append(dstr)
                    except OSError:
                        pass

            # 2. Enforce hard FIFO byte cap (oldest day evicted first)
            remaining = sorted(self.days_dir.glob("*.sqlite3"))
            current_bytes = self.total_disk_bytes()
            for f in remaining:
                if current_bytes <= self.max_bytes:
                    break
                try:
                    sz = f.stat().st_size
                    f.unlink()
                    current_bytes = max(0, current_bytes - sz)
                    evicted.append(f.stem)
                except OSError:
                    pass

            if evicted:
                self._days = None
                conn = self._connect_manifest()
                try:
                    conn.executemany(
                        "DELETE FROM ingested_days WHERE utc_date = ?",
                        [(d,) for d in evicted],
                    )
                    conn.commit()
                finally:
                    conn.close()
        return evicted

    def _row_to_leg(self, utc_date: str, row: tuple[Any, ...]) -> FlightLeg:
        pts = decode_track_blob(row[23])
        return FlightLeg(
            leg_id=str(row[0]),
            utc_date=utc_date,
            callsign=str(row[1]),
            icao24_hint=str(row[2]),
            origin_icao=str(row[3]),
            dest_icao=str(row[4]),
            start_ts=float(row[5]),
            end_ts=float(row[6]),
            min_lat=float(row[7]),
            max_lat=float(row[8]),
            min_lon=float(row[9]),
            max_lon=float(row[10]),
            iata_season=str(row[11]),
            dominant_heading_sector=str(row[12]),
            wind_regime=str(row[13]),
            anomaly_flags=int(row[14]),
            go_around_idx=int(row[15]) if row[15] is not None else None,
            go_around_lat=float(row[16]) if row[16] is not None else None,
            go_around_lon=float(row[17]) if row[17] is not None else None,
            go_around_airport_icao=str(row[18]),
            holding_start_idx=int(row[19]) if row[19] is not None else None,
            holding_end_idx=int(row[20]) if row[20] is not None else None,
            holding_loops=int(row[21] or 0),
            points=pts,
        )

    def _dates_in_range(self, start_date_iso: str, end_date_iso: str) -> list[str]:
        return [d for d in self._complete_days() if start_date_iso <= d <= end_date_iso]

    def _read_day(self, utc_date: str, condition: str, args: Sequence[Any]) -> list[FlightLeg]:
        try:
            conn = sqlite3.connect(f"file:{self.day_db_path(utc_date)}?mode=ro", uri=True, timeout=5.0)
            try:
                rows = conn.execute(f"SELECT * FROM legs WHERE {condition}", args).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return []
        legs: list[FlightLeg] = []
        for row in rows:
            try:
                legs.append(self._row_to_leg(utc_date, row))
            except Exception:
                continue
        return legs

    def _read_days(
        self, start_date_iso: str, end_date_iso: str, condition: str, args: Sequence[Any],
        near_bbox: tuple[float, float, float, float] | None, limit: int,
    ) -> list[FlightLeg]:
        """The newest legs that fit, as whole flights."""
        if near_bbox is not None:
            b_min_lat, b_max_lat, b_min_lon, b_max_lon = near_bbox
            condition += " AND max_lat >= ? AND min_lat <= ? AND max_lon >= ? AND min_lon <= ?"
            args = (*args, b_min_lat, b_max_lat, b_min_lon, b_max_lon)
        results: list[FlightLeg] = []
        for dstr in self._dates_in_range(start_date_iso, end_date_iso):
            if len(results) >= limit:
                break
            results += self._read_day(dstr, f"{condition} ORDER BY start_ts DESC LIMIT ?", (*args, limit - len(results)))
        return self.whole_flights(results)

    def whole_flights(self, legs: Iterable[FlightLeg]) -> list[FlightLeg]:
        """Replace each piece that ends at 00:00 UTC in the air by the whole flight, when the next day is there."""
        found = {leg.leg_id: leg for leg in legs}
        for leg in list(found.values()):
            midnight = _day_start(leg.utc_date) + _DAY_S
            if leg.leg_id not in found or leg.points[-1].on_ground or not -1.0 <= midnight - leg.end_ts <= _MIDNIGHT_GAP_S:
                continue
            for rest in self._read_day(
                _utc_date(midnight), "callsign = ? AND start_ts <= ? ORDER BY start_ts DESC", (leg.callsign, midnight + _MIDNIGHT_GAP_S)
            ):
                if rest.start_ts < midnight - 60.0:  # older releases stored the whole flight with the second day
                    whole = rest if abs(rest.start_ts - leg.start_ts) < 60.0 else None
                else:
                    whole = stitch_midnight_legs(leg, rest)
                if whole is not None:
                    found.pop(rest.leg_id, None)
                    del found[leg.leg_id]
                    found[whole.leg_id] = whole
                    break
        return sorted(found.values(), key=lambda leg: leg.start_ts, reverse=True)

    def query_callsign_legs(
        self,
        callsign: str,
        *,
        start_date_iso: str,
        end_date_iso: str,
        near_bbox: tuple[float, float, float, float] | None = None,
        limit: int = 80,
    ) -> list[FlightLeg]:
        """Load historical legs matching exact `callsign` across `[start_date_iso, end_date_iso]`."""
        cs = str(callsign or "").strip().upper()
        if not cs:
            return []
        return self._read_days(start_date_iso, end_date_iso, "callsign = ?", (cs,), near_bbox, limit)

    def query_od_corridor_legs(
        self,
        origin_icao: str,
        dest_icao: str,
        *,
        start_date_iso: str,
        end_date_iso: str,
        exclude_callsign: str = "",
        near_bbox: tuple[float, float, float, float] | None = None,
        limit: int = 60,
    ) -> list[FlightLeg]:
        """Fallback O->D corridor lookup when exact callsign history is sparse."""
        orig = str(origin_icao or "").strip().upper()
        dest = str(dest_icao or "").strip().upper()
        if not orig or not dest:
            return []
        return self._read_days(
            start_date_iso, end_date_iso, "origin_icao = ? AND dest_icao = ? AND callsign != ?", (orig, dest, exclude_callsign),
            near_bbox, limit,
        )

    def passes_at_this_hour(
        self, lat: float, lon: float, radius_km: float, *, from_ts: float, to_ts: float, days: int, max_total: int = 6000
    ) -> tuple[list[EarlierPass], int]:
        """Who came by within ``radius_km`` in the same stretch of the clock on the last ``days`` days, the latest first.

        Also returns on how many of those days that stretch is recorded for this place.
        """
        cells = cells_covering_radius(lat, lon, radius_km + 3.0)
        bbox = bbox_for_radius(lat, lon, radius_km + 3.0)
        here = ",".join("?" for _ in cells)
        found_by = {
            True: f"rowid IN (SELECT leg FROM cell_times WHERE cell_id IN ({here}) AND first_ts <= ? AND last_ts >= ?)",
            False: f"leg_id IN (SELECT leg_id FROM leg_cells WHERE cell_id IN ({here})) AND start_ts <= ? AND end_ts >= ?",
        }
        columns = "SELECT callsign, origin_icao, dest_icao, iata_season, wind_regime, blob FROM legs WHERE"
        close_by = f"AND max_lat >= ? AND min_lat <= ? AND max_lon >= ? AND min_lon <= ? AND NOT anomaly_flags & {ANOMALY_GO_AROUND}"
        recorded = {day for day, regions in self._complete_days().items() if regions is None or regions.home_of(lat, lon)}
        found: dict[tuple[str, int], EarlierPass] = {}  # one pass per flight and day
        read = searched = 0
        for ago in range(1, days + 1):
            first, last = from_ts - ago * _DAY_S, to_ts - ago * _DAY_S
            if read >= max_total:
                break
            if _utc_date(first) not in recorded:
                continue
            searched += 1
            for day in sorted({_utc_date(first), _utc_date(last)} & recorded):
                try:
                    conn = sqlite3.connect(f"file:{self.day_db_path(day)}?mode=ro", uri=True, timeout=5.0)
                    try:
                        rows = conn.execute(
                            f"{columns} {found_by[_has_cell_times(conn)]} {close_by} LIMIT ?",
                            (*cells, last, first, *bbox, max_total - read),
                        ).fetchall()
                    finally:
                        conn.close()
                except sqlite3.Error:
                    continue
                read += len(rows)
                for callsign, origin, dest, season, wind, blob in rows:
                    try:
                        way = decode_positions(blob, first - 600.0, last + 600.0)
                    except (ValueError, zlib.error):
                        continue
                    km, at = _closest_pass(way, lat, lon)
                    if km <= radius_km and first <= at <= last:
                        found.setdefault((callsign, ago), EarlierPass(callsign, ago, at, km, origin, dest, season, wind))
        return list(found.values()), searched

    def status_summary(self, *, reference_utc: datetime | None = None) -> dict[str, Any]:
        """Return rich operational metrics for `/v1/status` and Ops Workbench."""
        ref = (reference_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        d7 = (ref.date() - timedelta(days=7)).isoformat()
        d30 = (ref.date() - timedelta(days=30)).isoformat()
        d365 = (ref.date() - timedelta(days=self.rolling_days)).isoformat()
        today = ref.date().isoformat()

        with self._lock:
            conn = self._connect_manifest()
            try:
                rows = conn.execute(
                    """
                    SELECT utc_date, status, repo_full_name, leg_count, trace_count,
                           go_around_count, db_size_bytes, raw_tar_bytes, ingested_at, error_text
                    FROM ingested_days
                    ORDER BY utc_date DESC
                    """
                ).fetchall()
            finally:
                conn.close()

        complete_7d = 0
        complete_30d = 0
        complete_365d = 0
        total_legs = 0
        total_go_arounds = 0
        in_progress_days: list[str] = []
        failed_days: list[dict[str, str]] = []
        repos_seen: set[str] = set()
        newest_day = ""
        oldest_day = ""

        for r in rows:
            dstr, status, repo, legs, _traces, gas, _sz, _raw, _ts, err = r
            if repo:
                repos_seen.add(str(repo))
            if status == "complete" and self.day_db_path(str(dstr)).is_file():
                total_legs += int(legs or 0)
                total_go_arounds += int(gas or 0)
                if not newest_day:
                    newest_day = str(dstr)
                oldest_day = str(dstr)
                if d7 <= str(dstr) <= today:
                    complete_7d += 1
                if d30 <= str(dstr) <= today:
                    complete_30d += 1
                if d365 <= str(dstr) <= today:
                    complete_365d += 1
            elif status == "in_progress":
                in_progress_days.append(str(dstr))
            elif status == "failed":
                failed_days.append({"utc_date": str(dstr), "error": str(err)})

        disk_bytes = self.total_disk_bytes()
        return {
            "active_repo": self.get_meta("active_repo", ""),
            "discovered_repos": sorted(repos_seen),
            "rolling_window_days": self.rolling_days,
            "coverage": {
                "last_7d_days": complete_7d,
                "last_7d_target": min(7, self.rolling_days),
                "last_30d_days": complete_30d,
                "last_30d_target": min(30, self.rolling_days),
                "last_365d_days": complete_365d,
                "last_365d_target": self.rolling_days,
                "newest_utc_date": newest_day or None,
                "oldest_utc_date": oldest_day or None,
            },
            "totals": {
                "total_legs": total_legs,
                "total_go_arounds_tagged": total_go_arounds,
                "disk_bytes": disk_bytes,
                "disk_mb": round(disk_bytes / (1024 * 1024), 2),
                "disk_gb": round(disk_bytes / (1024**3), 3),
                "cap_gb": round(self.max_bytes / (1024**3), 2),
                "cap_utilization_pct": round((disk_bytes / max(1, self.max_bytes)) * 100.0, 2),
            },
            "in_progress_days": in_progress_days,
            "failed_days_recent": failed_days[:10],
        }
