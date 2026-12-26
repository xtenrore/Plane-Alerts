"""Threads that take urgent work before the rest."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
import itertools
import queue
import threading
from typing import Any, TypeVar

T = TypeVar("T")


class UrgentFirst:
    """A fixed number of threads. Urgent work waits at most for what is already running."""

    def __init__(self, width: int, name: str) -> None:
        self.width, self._name = width, name
        self._jobs: queue.PriorityQueue[tuple[int, int, Future[Any], Callable[..., Any], tuple[Any, ...]]] = queue.PriorityQueue()
        self._order, self._lock, self._started = itertools.count(), threading.Lock(), 0
        self._waiting = [0, 0]

    def submit(self, work: Callable[..., T], *args: Any, urgent: bool = False) -> Future[T]:
        job: Future[T] = Future()
        rank = 0 if urgent else 1
        with self._lock:
            self._waiting[rank] += 1
            self._jobs.put((rank, next(self._order), job, work, args))
            if self._started < self.width:
                self._started += 1
                threading.Thread(target=self._run, name=f"{self._name}_{self._started}", daemon=True).start()
        return job

    def ahead_of(self, *, urgent: bool = False) -> int:
        """How much waiting work would be done before new work of this kind."""
        return self._waiting[0] if urgent else sum(self._waiting)

    def _run(self) -> None:
        while True:
            rank, _, job, work, args = self._jobs.get()
            with self._lock:
                self._waiting[rank] -= 1
            if job.set_running_or_notify_cancel():
                try:
                    job.set_result(work(*args))
                except BaseException as exc:
                    job.set_exception(exc)
            del job, work, args  # nothing is kept alive while this thread waits
