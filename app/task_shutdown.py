"""Stop long-running background tasks without letting one of them hold up shutdown."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

logger = logging.getLogger(__name__)

_ATTEMPT_TIMEOUT_S = 2.0
_MAX_ATTEMPTS = 5


async def stop_tasks(
    tasks: Iterable[asyncio.Task | None],
    *,
    attempt_timeout_s: float = _ATTEMPT_TIMEOUT_S,
    max_attempts: int = _MAX_ATTEMPTS,
) -> set[asyncio.Task]:
    """Cancel tasks and wait for them; return any that still refuse to stop.

    One cancel() is a request, not a guarantee: on Python 3.11 ``asyncio.wait_for``
    drops it when the awaited call finishes in the same event-loop tick, and a
    ``while True`` worker then carries on forever. The request is therefore repeated,
    and the total wait is bounded so that storage still gets closed cleanly.
    """
    everything = {task for task in tasks if task is not None}
    pending = {task for task in everything if not task.done()}
    for attempt in range(1, max_attempts + 1):
        if not pending:
            break
        for task in pending:
            task.cancel()
        _, pending = await asyncio.wait(pending, timeout=attempt_timeout_s)
        if pending:
            logger.warning(
                "shutdown_task_still_running attempt=%d/%d tasks=%s",
                attempt,
                max_attempts,
                ",".join(sorted(task.get_name() for task in pending)),
            )
    for task in everything - pending:
        if not task.cancelled() and task.exception() is not None:
            logger.error("Background task %s failed during shutdown", task.get_name(), exc_info=task.exception())
    return pending
