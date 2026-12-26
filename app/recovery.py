"""Starts parts of the server again when they stop or hang, and tells the owner when that does not help.

Trouble that passes, such as a source or the internet being away or a busy database, is handled where it happens: the
loops wait and try again, and that is no failure. Here it only counts when a loop has ended, or has given no sign of life
for much longer than one of its rounds can take. Only that one loop is started again, each time after a longer pause. After
five failures in half an hour it is left alone. When the alert loop is the one that cannot be helped, or when everything
hangs, the system's own watchdog starts the whole server again.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
import os
import socket
import time
from typing import Any

from app.task_shutdown import stop_tasks

logger = logging.getLogger(__name__)

PAUSES_S = (5.0, 15.0, 60.0, 300.0)
MOST_FAILURES, WITHIN_S = 5, 1800.0
LOOK_EVERY_S = 5.0


@dataclass(slots=True)
class Part:
    name: str
    start: Callable[[], Awaitable[Any]]
    silent_s: float | None
    vital: bool
    task: asyncio.Task[Any] | None = None
    beat_at: float = 0.0
    failures: deque[float] = field(default_factory=deque)
    again_at: float | None = None
    given_up: bool = False
    stuck: bool = False
    restarts: int = 0
    last_error: str = ""


class Caretaker:
    def __init__(self) -> None:
        self.parts: dict[str, Part] = {}
        self.on_trouble: Callable[[str, str], Awaitable[Any]] | None = None  # name and what happened, when help is needed
        self._telling: set[asyncio.Task[Any]] = set()

    def run(self, name: str, start: Callable[[], Awaitable[Any]], *, silent_s: float | None = None, vital: bool = False) -> None:
        """Start a loop that is meant to run for ever. With `silent_s` it has to call `beat(name)` more often than that."""
        part = self.parts[name] = Part(name, start, silent_s, vital)
        self._begin(part)

    def beat(self, name: str) -> None:
        part = self.parts.get(name)
        if part is not None:
            part.beat_at = time.monotonic()

    @staticmethod
    def _begin(part: Part) -> None:
        part.task = asyncio.create_task(part.start(), name=part.name)
        part.beat_at, part.again_at = time.monotonic(), None

    async def look(self) -> None:
        now = time.monotonic()
        for part in list(self.parts.values()):
            if part.given_up or part.stuck or part.task is None:
                continue
            if part.again_at is not None:
                if now >= part.again_at:
                    self._begin(part)
                    part.restarts += 1
                    logger.warning("part_started_again name=%s restarts=%d", part.name, part.restarts)
            elif part.task.done():
                failure = None if part.task.cancelled() else part.task.exception()
                self._failed(part, now, f"ended: {type(failure).__name__}" if failure else "ended")
            elif part.silent_s is not None and now - part.beat_at > part.silent_s:
                left = await stop_tasks([part.task], attempt_timeout_s=1.0, max_attempts=3)
                if left:
                    # Two of the same loop would announce everything twice.
                    part.stuck, part.last_error = True, "hangs and cannot be stopped"
                    self._tell(part)
                else:
                    self._failed(part, time.monotonic(), "gave no sign of life")

    def _failed(self, part: Part, now: float, why: str) -> None:
        part.last_error = why
        while part.failures and now - part.failures[0] > WITHIN_S:
            part.failures.popleft()
        part.failures.append(now)
        logger.error("part_failed name=%s why=%s failures=%d", part.name, why, len(part.failures))
        if len(part.failures) >= MOST_FAILURES:
            part.given_up = True
            self._tell(part)
        else:
            part.again_at = now + PAUSES_S[min(len(part.failures), len(PAUSES_S)) - 1]

    def _tell(self, part: Part) -> None:
        logger.critical("part_needs_help name=%s why=%s", part.name, part.last_error)
        if self.on_trouble is not None:
            task = asyncio.create_task(self.on_trouble(part.name, part.last_error), name="recovery-message")
            self._telling.add(task)
            task.add_done_callback(self._told)

    def _told(self, task: asyncio.Task[Any]) -> None:
        self._telling.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("recovery_message_failed error=%s", task.exception())

    @property
    def hopeless(self) -> bool:
        """A part without which there are no alerts is down for good. Only starting everything again can help."""
        return any(part.vital and (part.given_up or part.stuck) for part in self.parts.values())

    async def watch(self) -> None:
        """Look after the parts, and tell the system's watchdog that all is well. When this hangs too, nobody tells it."""
        while True:
            try:
                await self.look()
            except Exception:
                logger.exception("caretaker_look_failed")
            if not self.hopeless:
                tell_systemd("WATCHDOG=1")
            await asyncio.sleep(LOOK_EVERY_S)

    def tasks(self) -> list[asyncio.Task[Any] | None]:
        return [part.task for part in self.parts.values()]

    def snapshot(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [
            {
                "name": part.name, "vital": part.vital, "restarts": part.restarts, "last_error": part.last_error,
                "state": "stopped" if part.given_up or part.stuck else "waiting" if part.again_at is not None else "running",
                "silent_s": round(now - part.beat_at, 1) if part.silent_s is not None else None,
            }
            for part in self.parts.values()
        ]


def tell_systemd(message: str) -> bool:
    """A line for the service manager. Without one, for example on Windows or in Docker, nothing happens."""
    address = os.environ.get("NOTIFY_SOCKET", "")
    if not address:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as line:
            line.setblocking(False)
            line.connect("\0" + address[1:] if address.startswith("@") else address)
            line.send(message.encode())
        return True
    except (OSError, AttributeError):
        return False


caretaker = Caretaker()
