"""Keeps the flight data this server receives anyway, to check ETA and live location against real flights later.

Off unless ``FLIGHT_RECORD_DIR`` names a folder with a ``places.json`` in it (``[{"name", "lat", "lon", "km"}, ...]``).
It never asks a data source anything. OpenSky's world picture is kept around the listed places, and the exact positions
of adsb.fi as they come in. It stops at once when a file called ``STOP`` is put into the folder, and waits while the
disk is nearly full. A mistake in here must never reach the alerts, so every failure ends in the log.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import closing
import json
import logging
import math
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

FREE_BYTES = 10 * 1024**3
_TABLE = """CREATE TABLE IF NOT EXISTS seen (icao TEXT, at REAL, source TEXT, taken REAL, callsign TEXT, lat REAL, lon REAL,
 alt_m REAL, ground INTEGER, speed_ms REAL, course REAL, climb_ms REAL, PRIMARY KEY (icao, at, source)) WITHOUT ROWID"""


class Recorder:
    def __init__(self) -> None:
        self._writing = asyncio.Lock()
        self._complained_at = -math.inf

    @staticmethod
    def folder() -> Path | None:
        if not settings.flight_record_dir:
            return None
        folder = Path(settings.flight_record_dir)
        return folder if (folder / "places.json").is_file() and not (folder / "STOP").exists() else None

    async def keep(self, rows: Iterable[Any], source: str, *, everywhere: bool) -> None:
        folder = self.folder()
        if folder is None or self._writing.locked():  # a slow disk costs a picture, not memory
            return
        async with self._writing:
            try:
                await asyncio.to_thread(self._write, folder, list(rows), source, everywhere)
            except Exception as exc:
                if time.monotonic() - self._complained_at > 600.0:
                    self._complained_at = time.monotonic()
                    logger.warning("flight_record_failed error=%s", type(exc).__name__)

    @staticmethod
    def _write(folder: Path, rows: list[Any], source: str, everywhere: bool) -> None:
        if shutil.disk_usage(folder).free < FREE_BYTES:
            raise OSError("disk nearly full")
        places = json.loads((folder / "places.json").read_text())
        now = time.time()

        def near(ac: Any) -> bool:
            return any(
                abs(ac.latitude - p["lat"]) * 111.2 <= p["km"]
                and math.hypot((ac.latitude - p["lat"]) * 111.2, ((ac.longitude - p["lon"] + 540.0) % 360.0 - 180.0) * 111.2 * math.cos(math.radians(p["lat"]))) <= p["km"]
                for p in places
            )

        kept = [
            (ac.icao24, round(float(ac.timestamp), 1), source, round(now, 1), ac.callsign.strip(), ac.latitude, ac.longitude, ac.altitude,
             None if ac.on_ground is None else int(ac.on_ground), ac.velocity, ac.heading, ac.vertical_rate_mps)
            for ac in rows if ac.has_position and ac.timestamp is not None and (everywhere or near(ac))
        ]
        # One file a day, so that a damaged or unwanted day can be taken away alone.
        with closing(sqlite3.connect(folder / f"flights-{time.strftime('%Y-%m-%d', time.gmtime(now))}.sqlite3", timeout=5.0)) as books, books:
            books.execute("PRAGMA journal_mode=WAL")
            books.execute(_TABLE)
            books.executemany("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", kept)


recorder = Recorder()
