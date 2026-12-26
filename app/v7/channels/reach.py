"""Whether a service on the internet can be reached at all."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import time

_FAILURES_BEFORE_DOWN = 3
_ASK_AGAIN_S = 3.0


class Unreachable(Exception):
    """Not even tried, because others are finding out right now whether the service is back."""


class Reach:
    """While a service cannot be reached, one message every few seconds asks whether it is back and the others wait.

    An outage would otherwise fill the server with hundreds of hopeless connections and name look-ups.
    """

    def __init__(self) -> None:
        self._failures = 0
        self._ask_again_at = 0.0
        self._answered_at = 0.0

    @property
    def down(self) -> bool:
        return self._failures >= _FAILURES_BEFORE_DOWN

    def must_wait(self) -> bool:
        return self.down and time.monotonic() < self._ask_again_at

    @contextmanager
    def attempt(self, *, is_answer: Callable[[Exception], bool] = lambda _exc: False) -> Iterator[None]:
        """Around one request. An exception counts as "no connection", unless `is_answer` says the service sent it."""
        if self.must_wait():
            raise Unreachable
        started = time.monotonic()
        self._ask_again_at = started + _ASK_AGAIN_S
        try:
            yield
        except Exception as exc:
            if is_answer(exc):
                self._answered()
            elif started >= self._answered_at:  # one that began before the last answer says nothing about now
                self._failures += 1
            raise
        self._answered()

    def _answered(self) -> None:
        self._failures, self._answered_at = 0, time.monotonic()
