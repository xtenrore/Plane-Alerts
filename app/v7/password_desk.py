"""Where passwords are hashed, a few at a time.

One Argon2 hash takes 64 MB and keeps a processor busy for about 0.2 s, and the library holds Python's global lock all
that time: even on another thread it would stop the alert loop. So helper processes do the work, and the threads here
only wait for them. Sign-ins come before sign-ups. When the line is long, the next ones are told at once when it will be
their turn, one after the other, as if they had drawn a number.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, TypeVar

from app.front_door import server_busy
from app.v7 import argon2_helper
from app.v7.threads import UrgentFirst

logger = logging.getLogger(__name__)
T = TypeVar("T")

_WIDTH = max(1, min(4, (os.cpu_count() or 2) // 2))
_LONGEST_WAIT_S = 10.0
_HELPER_LIMIT_S = 30.0
_NO_HELPER_FOR_S = 600.0
_PROGRAM = str(Path(argon2_helper.__file__).resolve())
_here = threading.local()


class _Helper:
    """One helper process. It starts when needed and is replaced when it has ended."""

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._not_before = 0.0

    def ask(self, request: dict[str, str]) -> Any:
        if time.monotonic() >= self._not_before:
            for _ in range(2):  # an idle helper ends by itself, maybe just now
                try:
                    return self._ask(request)
                except (OSError, ValueError) as exc:
                    self._end()
                    trouble = exc
            self._not_before = time.monotonic() + _NO_HELPER_FOR_S
            logger.warning("password_helper_unavailable error=%s action=hash_in_this_process", trouble)
        return argon2_helper.answer(request)

    def _ask(self, request: dict[str, str]) -> Any:
        if self._process is None:
            self._process = subprocess.Popen(
                [sys.executable, "-P", _PROGRAM],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        process = self._process
        assert process.stdin is not None and process.stdout is not None
        watchdog = threading.Timer(_HELPER_LIMIT_S, process.kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            process.stdin.write(json.dumps(request).encode() + b"\n")
            process.stdin.flush()
            line = process.stdout.readline()
        finally:
            watchdog.cancel()
        if not line:
            raise OSError("the helper ended")
        return json.loads(line)

    def _end(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.kill()
            for pipe in (process.stdin, process.stdout):
                try:
                    if pipe is not None:
                        pipe.close()
                except OSError:
                    pass
            process.wait()


def argon2(request: dict[str, str]) -> Any:
    """Hash or compare: in the helper process of this desk thread, anywhere else right here."""
    helper = getattr(_here, "helper", None)
    return helper.ask(request) if helper is not None else argon2_helper.answer(request)


class PasswordDesk:
    def __init__(self, width: int = _WIDTH) -> None:
        self._threads = UrgentFirst(width, "password")
        self._usual_s = 0.3
        self._next_number = 0.0

    async def run(self, work: Callable[..., T], *args: Any, urgent: bool = False) -> T:
        """Do `work`, which hashes, on a desk thread. Answers 503 at once when that would take too long."""
        each_s, now = self._usual_s / self._threads.width, time.monotonic()
        wait_s = self._threads.ahead_of(urgent=urgent) * each_s
        if wait_s > _LONGEST_WAIT_S:
            self._next_number = max(self._next_number, now + wait_s) + each_s
            raise server_busy("Many people are signing in or signing up right now.", self._next_number - now)
        return await asyncio.wrap_future(self._threads.submit(self._work, work, args, urgent=urgent))

    def _work(self, work: Callable[..., T], args: tuple[Any, ...]) -> T:
        if getattr(_here, "helper", None) is None:
            _here.helper = _Helper()
        started = time.monotonic()
        try:
            return work(*args)
        finally:
            self._usual_s += (time.monotonic() - started - self._usual_s) * 0.2


password_desk = PasswordDesk()
