"""Bounded measurements of full iterations, including heartbeat/storage work."""
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
import threading
import time
from typing import Any

_lock = threading.Lock()
_durations = deque(maxlen=720)
_intervals = deque(maxlen=720)
_phases: dict[str, deque] = {}
_reporters: dict[str, Callable[[], Any]] = {}
_last_start = None
_last_completed = None
_last_succeeded = None
_failed_cycles = 0
_broken = False


def start_cycle():
    global _last_start, _broken
    now = time.monotonic()
    with _lock:
        _broken = False
        if _last_start is not None:
            _intervals.append((now - _last_start) * 1000)
        _last_start = now
    return now


def cycle_broke_down() -> None:
    """The round under way has failed, although it returns as if nothing had happened."""
    global _broken
    with _lock:
        _broken = True


def finish_cycle(start, *, ok: bool = True):
    global _last_completed, _last_succeeded, _failed_cycles
    elapsed_ms = (time.monotonic() - start) * 1000
    wall_now = time.time()
    with _lock:
        _durations.append(elapsed_ms)
        _last_completed = wall_now
        if ok and not _broken:
            _last_succeeded = wall_now
        else:
            _failed_cycles += 1


@contextmanager
def phase(name):
    start = time.monotonic()
    try:
        yield
    finally:
        elapsed_ms = (time.monotonic() - start) * 1000
        with _lock:
            _phases.setdefault(name, deque(maxlen=2048)).append(elapsed_ms)


def report(name: str, snapshot_of: Callable[[], Any]) -> None:
    """Let another part of the loop add its own figures to the snapshot."""
    _reporters[name] = snapshot_of


def _summary(values):
    if not values:
        return {"samples": 0}
    data = sorted(values)
    return {"samples": len(data), "last_ms": round(values[-1], 1),
            "p50_ms": round(data[int((len(data)-1)*.50)], 1),
            "p95_ms": round(data[int((len(data)-1)*.95)], 1),
            "p99_ms": round(data[int((len(data)-1)*.99)], 1), "max_ms": round(data[-1], 1)}


def snapshot():
    with _lock:
        durs = list(_durations)
        ints = list(_intervals)
        phases_copy = {key: list(value) for key, value in _phases.items()}
        last_completed = _last_completed
        last_succeeded = _last_succeeded
        failed_cycles = _failed_cycles
    return {
        "execution": _summary(durs),
        "start_interval": _summary(ints),
        "phases": {key: _summary(value) for key, value in phases_copy.items()},
        "last_completed_at": last_completed,
        "last_succeeded_at": last_succeeded,
        "failed_cycles": failed_cycles,
        **{name: snapshot_of() for name, snapshot_of in _reporters.items()},
    }
