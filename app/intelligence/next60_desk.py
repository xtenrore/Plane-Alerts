"""One calculation for everybody who asks the same question, and a quick "not now" when too many wait."""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Hashable
import logging
import time
from typing import Any

from fastapi import HTTPException

from app.front_door import server_busy

logger = logging.getLogger(__name__)


class NotNow(HTTPException):
    """There is no answer at this moment, but there should be one soon. On the way to a browser it becomes a 503."""

    def __init__(self, why: str, retry_after_s: float) -> None:
        answer = server_busy(why, retry_after_s)
        super().__init__(answer.status_code, answer.detail, answer.headers)
        self.why = why
        self.retry_after_s = retry_after_s


class Desk:
    """Works on a few questions at a time while a few more stand in line.

    An answer is good for ``fresh_s``. After that it is worked out again, and whoever cannot get the new one within
    a moment still gets the old one, up to ``usable_s``. When the line is full there is no point in joining it.
    """

    PATIENCE_S = 1.0

    def __init__(self, name: str, *, at_once: int, in_line: int, fresh_s: float, usable_s: float, kept: int = 256) -> None:
        self.name = name
        self.fresh_s, self.usable_s = fresh_s, usable_s
        self._at_once, self._in_line, self._kept = at_once, in_line, kept
        self._known: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._under_way: dict[Hashable, asyncio.Task[Any]] = {}
        self._took_s: deque[float] = deque([1.0], maxlen=16)
        self._loop: asyncio.AbstractEventLoop | None = None
        self.refused = 0

    def last(self, key: Hashable) -> Any | None:
        """The last answer to this question, however old it is."""
        known = self._known.get(key) if self._loop is asyncio.get_running_loop() else None
        return known[1] if known is not None else None

    def clear(self) -> None:
        self._known.clear()
        self._under_way.clear()

    async def get(self, key: Hashable, work: Callable[[], Awaitable[Any]]) -> Any:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._slots = loop, asyncio.Semaphore(self._at_once)
            self._under_way.clear()
        made_at, value = self._known.get(key, (None, None))
        age_s = time.monotonic() - made_at if made_at is not None else float("inf")
        if age_s <= self.fresh_s:
            return value
        task = self._under_way.get(key) or self._start(key, work)
        if age_s <= self.usable_s:
            if task is not None:
                await asyncio.wait({task}, timeout=self.PATIENCE_S)
            done = task is not None and task.done() and not task.cancelled() and task.exception() is None
            return task.result() if done else value  # type: ignore[union-attr]
        if task is None:
            self.refused += 1
            raise NotNow("The server is busy with other requests.", self.wait_s())
        # A caller that hangs up must not cancel the work the others are waiting for.
        return await asyncio.shield(task)

    def wait_s(self) -> float:
        """About how long the line takes from here."""
        return max(2.0, min(30.0, len(self._under_way) * sum(self._took_s) / len(self._took_s) / self._at_once))

    def _start(self, key: Hashable, work: Callable[[], Awaitable[Any]]) -> asyncio.Task[Any] | None:
        if len(self._under_way) >= self._at_once + self._in_line:
            return None
        task = self._under_way[key] = asyncio.create_task(self._work(key, work), name=f"{self.name}-desk")
        task.add_done_callback(lambda done: self._finished(key, done))
        return task

    async def _work(self, key: Hashable, work: Callable[[], Awaitable[Any]]) -> Any:
        async with self._slots:
            started = time.monotonic()
            value = await work()
            self._took_s.append(time.monotonic() - started)
        self._known[key] = (time.monotonic(), value)
        self._known.move_to_end(key)
        # The oldest come first. What nobody could use any more is not kept either.
        while len(self._known) > self._kept or next(iter(self._known.values()))[0] < time.monotonic() - self.usable_s:
            self._known.popitem(last=False)
        return value

    def _finished(self, key: Hashable, task: asyncio.Task[Any]) -> None:
        if self._under_way.get(key) is task:
            del self._under_way[key]
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and not isinstance(error, NotNow):
            logger.error("next60_forecast_failed desk=%s", self.name, exc_info=error)
