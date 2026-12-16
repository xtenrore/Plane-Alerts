"""Day-partitioned SQLite Route Index Store with 365-day rolling retention & FIFO disk cap.

Architecture:
- `<root>/manifest.sqlite3`:
    - `ingested_days`: per-UTC-date status (`complete`, `in_progress`, `failed`), repo, tag,
      leg counts, file size bytes, ingested_at.
    - `midnight_tails`: airborne legs ending near 23:59:59 UTC waiting to stitch with
      the following UTC day's head leg.
    - `discovery_meta`: latest active repo & discovery timestamp.
- `<root>/days/YYYY-MM-DD.sqlite3`:
    - Immutable per-day SQLite database written atomically via `.tmp` + `os.replace()`.
    - Indexed by `(callsign, start_ts)`, `(origin_icao, dest_icao, start_ts)`, and
      `leg_cells(cell_id, leg_id)` (0.5 deg grid) for fast `/next60` spatial queries.
    - Evicting expired days (>365d) or enforcing the FIFO disk cap (40 GB homelab /
      500 MB community local fallback) is an instant `O(1)` file delete with zero VACUUM lag!
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterable, Sequence

from .geo_math import bbox_for_radius, cells_covering_radius, cells_for_points
from .leg_segmenter import stitch_midnight_legs
from .models import DiscoveredRelease, FlightLeg
from .track_codec import decode_track_blob, encode_track_blob

logger = logging.getLogger(__name__)

DEFAULT_HOMELAB_MAX_GB = 40.0
DEFAULT_FALLBACK_MAX_MB = 500.0
DEFAULT_ROLLING_DAYS = 365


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
                    CREATE TABLE IF NOT EXISTS midnight_tails (
                        utc_date TEXT NOT NULL,
                        icao24 TEXT NOT NULL,
                        callsign TEXT NOT NULL,
                        leg_id TEXT NOT NULL,
                        origin_icao TEXT NOT NULL DEFAULT '',
                        dest_icao TEXT NOT NULL DEFAULT '',
                        start_ts REAL NOT NULL,
                        end_ts REAL NOT NULL,
                        blob BLOB NOT NULL,
                        PRIMARY KEY (utc_date, icao24, callsign)
                    );
                    CREATE TABLE IF NOT EXISTS discovery_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    """
                )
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
        with self._lock:
            conn = self._connect_manifest()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ingested_days(
                        utc_date, status, repo_full_name, tag_name, source_variant,
                        raw_tar_bytes, ingested_at, error_text
                    ) VALUES (?, 'in_progress', ?, ?, ?, ?, ?, '')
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
                    """,
                    (utc_date, time.time(), str(error_text)[:500]),
                )
                conn.commit()
            finally:
                conn.close()

    def _load_prev_day_tails(self, prev_utc_date: str) -> dict[tuple[str, str], FlightLeg]:
        out: dict[tuple[str, str], FlightLeg] = {}
        with self._lock:
            conn = self._connect_manifest()
            try:
                rows = conn.execute(
                    """
                    SELECT icao24, callsign, leg_id, origin_icao, dest_icao, start_ts, end_ts, blob
                    FROM midnight_tails
                    WHERE utc_date = ?
                    """,
                    (prev_utc_date,),
                ).fetchall()
            finally:
                conn.close()
        for icao24, callsign, leg_id, orig, dest, start_ts, end_ts, blob in rows:
            try:
                pts = decode_track_blob(blob)
            except Exception:
                continue
            if not pts:
                continue
            out[(str(icao24), str(callsign))] = FlightLeg(
                leg_id=str(leg_id),
                utc_date=prev_utc_date,
                callsign=str(callsign),
                origin_icao=str(orig),
                dest_icao=str(dest),
                start_ts=float(start_ts),
                end_ts=float(end_ts),
                min_lat=min(p.latitude for p in pts),
                max_lat=max(p.latitude for p in pts),
                min_lon=min(p.longitude for p in pts),
                max_lon=max(p.longitude for p in pts),
                iata_season="",
                dominant_heading_sector="UNK",
                wind_regime="UNK",
                points=pts,
                icao24_hint=str(icao24),
            )
        return out

    def write_day_partition(
        self,
        utc_date: str,
        legs: Iterable[FlightLeg],
        *,
        release: DiscoveredRelease | None = None,
        trace_count: int = 0,
        reference_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically persist all FlightLegs for `utc_date` into `days/YYYY-MM-DD.sqlite3`."""
        target_day = date.fromisoformat(utc_date)
        prev_day_str = (target_day - timedelta(days=1)).isoformat()
        day_start_epoch = datetime(target_day.year, target_day.month, target_day.day, tzinfo=timezone.utc).timestamp()
        day_end_epoch = day_start_epoch + 86400.0

        prev_tails = self._load_prev_day_tails(prev_day_str)

        final_path = self.day_db_path(utc_date)
        tmp_path = self.days_dir / f".{utc_date}.sqlite3.tmp.{os.getpid()}"
        if tmp_path.exists():
            tmp_path.unlink()

        conn = sqlite3.connect(tmp_path)
        leg_count = 0
        ga_count = 0
        new_tails: list[tuple[str, str, str, str, str, str, float, float, bytes]] = []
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
                CREATE TABLE leg_cells (
                    cell_id TEXT NOT NULL,
                    leg_id TEXT NOT NULL
                );
                """
            )

            leg_rows: list[tuple[Any, ...]] = []
            cell_rows: list[tuple[str, str]] = []

            def _flush() -> None:
                if leg_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO legs VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        leg_rows,
                    )
                    leg_rows.clear()
                if cell_rows:
                    conn.executemany("INSERT INTO leg_cells(cell_id, leg_id) VALUES (?, ?)", cell_rows)
                    cell_rows.clear()

            for leg in legs:
                if not leg.points:
                    continue
                # Stitch with previous UTC day's airborne tail if leg starts within 15m of 00:00 UTC
                if prev_tails and leg.icao24_hint and (leg.start_ts - day_start_epoch) <= 900.0:
                    tail = prev_tails.get((leg.icao24_hint, leg.callsign))
                    if tail is not None:
                        stitched = stitch_midnight_legs(tail, leg)
                        if stitched is not None:
                            leg = stitched

                blob = encode_track_blob(leg.points)
                if not blob:
                    continue

                # Save airborne tail ending within 15m of 23:59:59 UTC for next-day stitching
                if leg.icao24_hint and (day_end_epoch - leg.end_ts) <= 900.0 and not leg.points[-1].on_ground:
                    new_tails.append(
                        (
                            utc_date,
                            leg.icao24_hint,
                            leg.callsign,
                            leg.leg_id,
                            leg.origin_icao,
                            leg.dest_icao,
                            leg.start_ts,
                            leg.end_ts,
                            blob,
                        )
                    )

                leg_rows.append(
                    (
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
                for cid in cells_for_points((p.latitude, p.longitude) for p in leg.points):
                    cell_rows.append((cid, leg.leg_id))

                leg_count += 1
                if leg.has_go_around:
                    ga_count += 1
                if len(leg_rows) >= 2000:
                    _flush()

            _flush()
            conn.executescript(
                """
                CREATE INDEX idx_legs_callsign ON legs(callsign, start_ts);
                CREATE INDEX idx_legs_od ON legs(origin_icao, dest_icao, start_ts);
                CREATE INDEX idx_leg_cells ON leg_cells(cell_id);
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
                        raw_tar_bytes, ingested_at, error_text
                    ) VALUES (?, 'complete', ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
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
                    ),
                )
                mconn.execute("DELETE FROM midnight_tails WHERE utc_date = ?", (utc_date,))
                if new_tails:
                    mconn.executemany(
                        "INSERT OR REPLACE INTO midnight_tails VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        new_tails,
                    )
                # Keep midnight_tails bounded to last 10 days
                mconn.execute(
                    "DELETE FROM midnight_tails WHERE utc_date < ?",
                    ((date.fromisoformat(utc_date) - timedelta(days=10)).isoformat(),),
                )
                mconn.commit()
            finally:
                mconn.close()

        evicted = self.enforce_retention_and_cap(reference_utc=reference_utc)
        return {
            "utc_date": utc_date,
            "leg_count": leg_count,
            "trace_count": trace_count,
            "go_around_count": ga_count,
            "db_size_bytes": db_size,
            "evicted_days": evicted,
        }

    def list_complete_days(self) -> list[str]:
        """Return all complete ingested UTC dates sorted newest-first."""
        with self._lock:
            conn = self._connect_manifest()
            try:
                rows = conn.execute(
                    "SELECT utc_date FROM ingested_days WHERE status = 'complete' ORDER BY utc_date DESC"
                ).fetchall()
            finally:
                conn.close()
        return [str(r[0]) for r in rows if self.day_db_path(str(r[0])).is_file()]

    def priority_backfill_queue(
        self,
        *,
        reference_utc: datetime | None = None,
        max_days: int | None = None,
    ) -> list[date]:
        """Return missing dates in strict priority order: 7d first -> 8-30d -> 31-365d."""
        ref = (reference_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        total_days = min(self.rolling_days, int(max_days)) if max_days is not None else self.rolling_days
        have = set(self.list_complete_days())
        missing: list[date] = []
        # Offset 1 = yesterday UTC (newest published release), down to total_days
        for offset in range(1, total_days + 1):
            d = ref.date() - timedelta(days=offset)
            if d.isoformat() not in have:
                missing.append(d)
        return missing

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
        complete = self.list_complete_days()
        return [d for d in complete if start_date_iso <= d <= end_date_iso]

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
        target_dates = self._dates_in_range(start_date_iso, end_date_iso)
        results: list[FlightLeg] = []
        for dstr in target_dates:
            if len(results) >= limit:
                break
            path = self.day_db_path(dstr)
            if not path.is_file():
                continue
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
                try:
                    if near_bbox is not None:
                        b_min_lat, b_max_lat, b_min_lon, b_max_lon = near_bbox
                        rows = conn.execute(
                            """
                            SELECT * FROM legs
                            WHERE callsign = ?
                              AND max_lat >= ? AND min_lat <= ?
                              AND max_lon >= ? AND min_lon <= ?
                            ORDER BY start_ts DESC
                            LIMIT ?
                            """,
                            (cs, b_min_lat, b_max_lat, b_min_lon, b_max_lon, limit - len(results)),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM legs WHERE callsign = ? ORDER BY start_ts DESC LIMIT ?",
                            (cs, limit - len(results)),
                        ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            for row in rows:
                try:
                    results.append(self._row_to_leg(dstr, row))
                except Exception:
                    continue
        return results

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
        target_dates = self._dates_in_range(start_date_iso, end_date_iso)
        results: list[FlightLeg] = []
        for dstr in target_dates:
            if len(results) >= limit:
                break
            path = self.day_db_path(dstr)
            if not path.is_file():
                continue
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
                try:
                    if near_bbox is not None:
                        b_min_lat, b_max_lat, b_min_lon, b_max_lon = near_bbox
                        rows = conn.execute(
                            """
                            SELECT * FROM legs
                            WHERE origin_icao = ? AND dest_icao = ? AND callsign != ?
                              AND max_lat >= ? AND min_lat <= ?
                              AND max_lon >= ? AND min_lon <= ?
                            ORDER BY start_ts DESC
                            LIMIT ?
                            """,
                            (orig, dest, exclude_callsign, b_min_lat, b_max_lat, b_min_lon, b_max_lon, limit - len(results)),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT * FROM legs
                            WHERE origin_icao = ? AND dest_icao = ? AND callsign != ?
                            ORDER BY start_ts DESC
                            LIMIT ?
                            """,
                            (orig, dest, exclude_callsign, limit - len(results)),
                        ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            for row in rows:
                try:
                    results.append(self._row_to_leg(dstr, row))
                except Exception:
                    continue
        return results

    def query_spatial_legs(
        self,
        lat: float,
        lon: float,
        radius_km: float,
        *,
        start_date_iso: str,
        end_date_iso: str,
        limit_per_day: int = 250,
        max_total: int = 1200,
    ) -> list[FlightLeg]:
        """Load legs whose spatial cells intersect `(lat, lon, radius_km)` for `/next60` cadence."""
        cells = cells_covering_radius(lat, lon, radius_km)
        if not cells:
            return []
        b_min_lat, b_max_lat, b_min_lon, b_max_lon = bbox_for_radius(lat, lon, radius_km)
        target_dates = self._dates_in_range(start_date_iso, end_date_iso)
        placeholders = ",".join("?" for _ in cells)
        results: list[FlightLeg] = []

        for dstr in target_dates:
            if len(results) >= max_total:
                break
            path = self.day_db_path(dstr)
            if not path.is_file():
                continue
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
                try:
                    rows = conn.execute(
                        f"""
                        SELECT DISTINCT l.*
                        FROM legs l
                        JOIN leg_cells c ON c.leg_id = l.leg_id
                        WHERE c.cell_id IN ({placeholders})
                          AND l.max_lat >= ? AND l.min_lat <= ?
                          AND l.max_lon >= ? AND l.min_lon <= ?
                        ORDER BY l.start_ts DESC
                        LIMIT ?
                        """,
                        (*cells, b_min_lat, b_max_lat, b_min_lon, b_max_lon, min(limit_per_day, max_total - len(results))),
                    ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            for row in rows:
                try:
                    results.append(self._row_to_leg(dstr, row))
                except Exception:
                    continue
        return results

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
