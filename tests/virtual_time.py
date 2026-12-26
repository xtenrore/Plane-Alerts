"""Runs async code on a clock that jumps to whatever is due next, so an hour of alert rounds takes seconds."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Coroutine

EPOCH = 1_800_000_000.0


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.now = 1000.0

    def time(self) -> float:
        return self.now

    def _run_once(self) -> None:
        if not self._ready:
            due = [handle._when for handle in self._scheduled if not handle._cancelled]
            if due:
                self.now = max(self.now, min(due))
        super()._run_once()

    def run_in_executor(self, executor, func, *args):
        future = self.create_future()
        try:
            future.set_result(func(*args))
        except BaseException as exc:
            future.set_exception(exc)
        return future


def run_virtually(scenario: Coroutine[Any, Any, Any]) -> Any:
    loop, real = VirtualLoop(), (time.monotonic, time.time)
    time.monotonic, time.time = lambda: loop.now, lambda: EPOCH + loop.now
    try:
        return loop.run_until_complete(scenario)
    finally:
        loop.run_until_complete(_stop_the_rest())
        loop.close()
        time.monotonic, time.time = real


async def _stop_the_rest() -> None:
    tasks = asyncio.all_tasks() - {asyncio.current_task()}
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
