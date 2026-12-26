"""Tells whether the server has room for work that nobody waits for.

Alerts come first. When memory, time or disk space runs short, Prediction Lab records, shadow forecasts and other
extras pause, and they carry on by themselves once it has been calm for a while.
"""
from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
from pathlib import Path
import time
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

_CHECK_INTERVAL_S = 1.0
_LAG_WINDOW = 10
_LAG_LIMIT_S = 0.15
_CALM_S = 30.0
_MIN_FREE_MEMORY_BYTES = 100 * 1024 * 1024


def _first_number(path: str) -> int | None:
    try:
        return int(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _memory_limit() -> int | None:
    """The smallest memory limit set for this service or container, if any (Linux control groups)."""
    try:
        group = next(line.split("::", 1)[1].strip() for line in Path("/proc/self/cgroup").read_text().splitlines() if "::" in line)
    except (OSError, StopIteration):
        return None
    folder, limits = Path("/sys/fs/cgroup"), []
    for part in ("", *Path(group.lstrip("/")).parts):
        folder = folder / part
        limits.append(_first_number(str(folder / "memory.max")))
    return min((limit for limit in limits if limit), default=None)


def memory_short() -> bool:
    """Whether this process is close to its limit or the machine is nearly out of memory. False where unknown."""
    try:
        fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        total, available = (int(fields[name].split()[0]) * 1024 for name in ("MemTotal", "MemAvailable"))
        used = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, KeyError, ValueError, IndexError, AttributeError):
        return False
    limit = _memory_limit()
    return available < max(_MIN_FREE_MEMORY_BYTES, total // 20) or (limit is not None and used > 0.8 * limit)


class PressureGauge:
    def __init__(self) -> None:
        self.reason = ""
        self._lags: deque[float] = deque(maxlen=_LAG_WINDOW)
        self._calm_since = 0.0
        self._memory_short = False
        self._checks = 0
        self._pauses = 0

    def update(self, lag_s: float, round_s: float, disk_full: bool, *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._lags.append(max(0.0, lag_s))
        reason = ""
        if disk_full:
            reason = "disk"
        elif self._memory_short:
            reason = "memory"
        elif round_s > settings.poll_interval_seconds or sum(self._lags) / len(self._lags) > _LAG_LIMIT_S:
            reason = "time"
        if reason:
            self._calm_since = 0.0
            if reason != self.reason:
                self._pauses += not self.reason
                logger.warning("extras_paused reason=%s round_s=%.1f lag_s=%.2f", reason, round_s, sum(self._lags) / len(self._lags))
                self.reason = reason
        elif self.reason:
            self._calm_since = self._calm_since or now
            if now - self._calm_since >= _CALM_S:
                logger.warning("extras_resumed after=%s", self.reason)
                self.reason, self._calm_since = "", 0.0

    async def watch(self) -> None:
        """Measure once a second how late the event loop runs, how long a round takes and what is left."""
        from app.storage_space import disk_is_full
        from app.worker.monitor import get_cycle_stats

        while True:
            due = time.monotonic() + _CHECK_INTERVAL_S
            await asyncio.sleep(_CHECK_INTERVAL_S)
            lag_s = time.monotonic() - due
            try:
                if self._checks % 5 == 0:
                    self._memory_short = await asyncio.to_thread(memory_short)
                self._checks += 1
                self.update(lag_s, float(get_cycle_stats().get("last_cycle_duration_ms") or 0.0) / 1000.0, disk_is_full())
            except Exception:
                logger.exception("pressure_check_failed")

    def snapshot(self) -> dict[str, Any]:
        lag = sum(self._lags) / len(self._lags) if self._lags else 0.0
        return {"paused": self.reason or None, "pauses": self._pauses, "event_loop_lag_ms": round(lag * 1000.0, 1)}


gauge = PressureGauge()


def extras_paused() -> str:
    """Why extras have to wait ("memory", "time" or "disk"), or an empty string when they may run."""
    return gauge.reason
