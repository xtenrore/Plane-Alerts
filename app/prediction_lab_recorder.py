"""Takes Prediction Lab records from the alert round and writes them in one thread of its own.

The round hands a record over in memory and goes on at once. The thread puts the records together every few seconds
and writes them twice a minute, one file per batch. Evidence is an extra: when it comes in faster than it can be
written, the oldest records are dropped and counted, the routine ones first, and nobody ever waits for it.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
import logging
import threading
import time
from pathlib import Path
from typing import Any
import zlib

from app import prediction_lab_files_v55 as files
from app.prediction_lab_spool_v567 import log_pressure, should_write
from app.storage_pressure import extras_paused

logger = logging.getLogger(__name__)

_MAX_WAITING = 2000
_BUILD_INTERVAL_S = 5.0
_WRITE_INTERVAL_S = 30.0
_ERROR_LOG_INTERVAL_S = 60.0

Build = Callable[[], Iterable[dict[str, Any]]]


class EvidenceRecorder:
    def __init__(self, *, max_waiting: int = _MAX_WAITING, interval_s: float = _BUILD_INTERVAL_S) -> None:
        self.max_waiting = max_waiting
        self.interval_s = interval_s
        self._lock = threading.Lock()
        self._waiting: dict[bool, deque[tuple[Path, Build]]] = {False: deque(), True: deque()}
        self._rows: dict[tuple[Path, bool], list[files.Row]] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._working = threading.Lock()
        self._next_write = 0.0
        self._next_error_log = 0.0
        self._stats = {"recorded": 0, "written": 0, "dropped_key": 0, "dropped_routine": 0, "failed": 0}

    def put(self, build: Build, *, routine: bool = False) -> None:
        """Hand over a record. ``build`` makes the documents later, in the writing thread.

        ``routine`` marks samples that were taken along the way. They are the first to go when there are too
        many; the others tell what happened to an alert.
        """
        root = files.root_path()
        with self._lock:
            waiting = self._waiting[routine]
            if len(waiting) >= self.max_waiting:
                waiting.popleft()
                self._stats["dropped_routine" if routine else "dropped_key"] += 1
            waiting.append((root, build))
            self._stats["recorded"] += 1
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name="prediction-lab-writer", daemon=True)
                try:
                    self._thread.start()
                except RuntimeError:  # no thread to be had right now; the next record tries again
                    self._thread = None

    def _run(self) -> None:
        self._next_write = time.monotonic() + _WRITE_INTERVAL_S
        while not self._stop.wait(self.interval_s):
            with self._working:
                self._build_waiting()
                if time.monotonic() >= self._next_write or sum(map(len, self._rows.values())) >= self.max_waiting:
                    self._write_rows()

    def write_waiting(self) -> None:
        """Write everything there is right now."""
        with self._working:
            self._build_waiting()
            self._write_rows()

    def _build_waiting(self) -> None:
        for routine in (True, False):  # an outcome is compared with the samples before it
            with self._lock:
                batch, self._waiting[routine] = self._waiting[routine], deque()
            for root, build in batch:
                try:
                    self._rows.setdefault((root, routine), []).extend(files.finished_rows(build(), root))
                except Exception:
                    self._failed(1, "build")

    def _write_rows(self) -> None:
        self._next_write = time.monotonic() + _WRITE_INTERVAL_S
        rows_by_target, self._rows = self._rows, {}
        for (root, routine), rows in rows_by_target.items():
            kind = "prediction" if routine else "outcome"
            allowed, reason, free = should_write(kind, root=root)
            if not allowed:
                log_pressure(kind, reason, free)
                with self._lock:
                    self._stats["dropped_routine" if routine else "dropped_key"] += len(rows)
                continue
            try:
                files.write_rows(rows, routine=routine, root=root)
            except Exception:
                self._failed(len(rows), "write")
                continue
            with self._lock:
                self._stats["written"] += len(rows)

    def _failed(self, count: int, step: str) -> None:
        with self._lock:
            self._stats["failed"] += count
            log_now = time.monotonic() >= self._next_error_log
            if log_now:
                self._next_error_log = time.monotonic() + _ERROR_LOG_INTERVAL_S
        if log_now:
            logger.exception("prediction_lab_record_failed step=%s records=%d", step, count)

    def close(self, limit_s: float = 5.0) -> None:
        """Write what still waits and end the thread. Blocks, so call it in a worker thread."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(limit_s)
        if thread is None or not thread.is_alive():
            self.write_waiting()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {**self._stats, "waiting": sum(map(len, self._waiting.values())) + sum(map(len, list(self._rows.values())))}


class EvidenceShare:
    """Decides which pairs of user and aircraft are looked at closely when there are too many for all of them.

    A pair that is in stays in, so its records tell a whole story. A small server sees everything; a big one keeps
    the share of the pairs that fits the limit.
    """

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self.share = 1.0
        self._asked = 0
        self._kept = 0
        self._minute_ends = 0.0

    def keep(self, user_id: int, icao: str) -> bool:
        if extras_paused():
            return False
        now = time.monotonic()
        if now >= self._minute_ends:
            self.share = min(1.0, self.per_minute / self._asked) if self._asked else 1.0
            self._asked = self._kept = 0
            self._minute_ends = now + 60.0
        self._asked += 1
        if self._kept >= self.per_minute or zlib.crc32(f"{user_id}|{icao}".encode()) >= self.share * 2**32:
            return False
        self._kept += 1
        return True


recorder = EvidenceRecorder()
