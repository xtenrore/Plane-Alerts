"""Small, bounded single-flight cache for optional monitoring enrichment.

Callers never wait for I/O. What was known last is shown until its refresh is
done, but not for ever. Admission is bounded as well as concurrency.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import time
from typing import Any, Callable, Awaitable

import httpx

logger = logging.getLogger(__name__)


RETRY_S = 15.0
STALE_S = 600.0


class OptionalCache:
    def __init__(self, *, max_entries=4096, max_pending=64, concurrency=8, timeout=12.0):
        self.max_entries = max_entries
        self.max_pending = max_pending
        self.timeout = timeout
        self.entries: OrderedDict[Any, tuple[float, Any]] = OrderedDict()  # fresh until, value
        self.stale_until: dict[Any, float] = {}
        self.pending: dict[Any, asyncio.Task] = {}
        self.semaphore = asyncio.Semaphore(concurrency)
        self.dropped = 0
        self.failures = 0

    def get(self, key: Any, factory: Callable[[], Awaitable[Any]], *, default=None, ttl=120.0):
        now = time.monotonic()
        entry = self.entries.get(key)
        if entry and entry[0] > now:
            self.entries.move_to_end(key)
            return entry[1]
        if key not in self.pending:
            if len(self.pending) >= self.max_pending:
                self.dropped += 1
            else:
                self.pending[key] = asyncio.create_task(self._refresh(key, factory, ttl), name="optional-enrichment")
        if entry and self.stale_until.get(key, 0.0) > now:
            return entry[1]
        self._forget(key)
        return default

    def _forget(self, key: Any) -> None:
        self.entries.pop(key, None)
        self.stale_until.pop(key, None)

    def _keep(self, key: Any, value: Any, fresh_s: float) -> None:
        self.entries[key] = (time.monotonic() + fresh_s, value)
        self.entries.move_to_end(key)
        while len(self.entries) > self.max_entries:
            self._forget(next(iter(self.entries)))

    async def _refresh(self, key, factory, ttl):
        try:
            async with self.semaphore:
                result = await asyncio.wait_for(factory(), self.timeout)
            self.stale_until[key] = time.monotonic() + ttl + max(STALE_S, 3.0 * ttl)
            self._keep(key, result, ttl)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failures += 1
            # A broken dependency is not asked again every round; until then what was known last stays.
            usable = key in self.entries and self.stale_until.get(key, 0.0) > time.monotonic()
            self._keep(key, self.entries[key][1] if usable else None, RETRY_S)
            ordinary = isinstance(exc, (asyncio.TimeoutError, OSError, httpx.HTTPError))
            logger.warning(
                "optional_enrichment_failed kind=%s error=%s", key[0] if isinstance(key, tuple) else "unknown", type(exc).__name__,
                exc_info=not ordinary,
            )
        finally:
            self.pending.pop(key, None)

    async def close(self):
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()


enrichment = OptionalCache()
terrain_dem_cache = OptionalCache(
    max_entries=512,
    max_pending=32,
    concurrency=4,
    timeout=4.0,
)

