"""Brings alerts to Telegram and the push services without making the alert round wait.

The round decides, records and hands a message over. Here every user has one task while something waits
for them: their messages keep their order, all users are served side by side, and nobody waits for
somebody else's phone. A newer version of a message replaces the one that still waits, and what fails
for the moment is tried again until the plane has passed.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
import random
import time

from app.task_shutdown import stop_tasks

logger = logging.getLogger(__name__)

# The services set their own limits; this one only makes sure that nothing can hang for good.
_ATTEMPT_LIMIT_S = 30.0
_PAUSES_S = (1.0, 2.0, 4.0, 8.0, 15.0)
_PAUSE_BUSY_S = 2.0
_FORGET_AFTER_S = 1200.0
_TIDY_EVERY_S = 60.0


@dataclass(slots=True)
class Attempt:
    """What one try came to."""

    message_id: int | None = None
    again: bool = False  # another try makes sense: nothing arrived, or not on every device
    busy: bool = False  # the service is out of reach or has a long line; others find out when it is free again
    reason: str = ""
    retry_after_s: float = 0.0
    rest_s: float = 0.0  # leave this user alone for so long; Telegram allows one message a second per chat


@dataclass(slots=True)
class Message:
    """One version of an alert.

    `send` gets the id of the message that is already on the phone (or None) and the seconds since the
    decision. `settle` hears what became of this version: sent, failed (will be tried again), refused,
    missed (too late, or never needed) or replaced (by a newer version).
    """

    send: Callable[[int | None, float], Awaitable[Attempt]]
    settle: Callable[[str, int | None, str], Awaitable[None]]
    useful_s: float
    message_id: int | None = None
    final: bool = False  # ends the alert, so it only matters to somebody who got it
    decided_at: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class _Alert:
    waiting: Message | None = None
    message_id: int | None = None
    refused: str = ""
    tries: int = 0
    not_before: float = 0.0
    served: float = 0.0
    touched: float = 0.0


@dataclass(slots=True)
class _User:
    alerts: dict[str, _Alert] = field(default_factory=dict)
    settled: deque[tuple[Message, str, int | None, str]] = field(default_factory=deque)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    resting: bool = False
    rest_until: float = 0.0


class AlertDelivery:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._users: dict[int, _User] = {}
        self._closing = False
        self._tidied = 0.0
        self._sending = 0
        self._counts = dict.fromkeys(("sent", "failed", "refused", "missed", "replaced"), 0)

    def _on_this_loop(self) -> asyncio.AbstractEventLoop:
        """Tasks live on one event loop; what an earlier loop left behind went with it."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._users, self._closing, self._sending = loop, {}, False, 0
        return loop

    def submit(self, user_id: int, alert_id: str, message: Message) -> None:
        """Take over one message. Returns at once."""
        loop = self._on_this_loop()
        if self._closing:
            return
        self._tidy()
        user = self._users.get(int(user_id))
        if user is None:
            user = self._users[int(user_id)] = _User()
        alert = user.alerts.get(alert_id)
        if alert is None:
            alert = user.alerts[alert_id] = _Alert()
        alert.touched = message.decided_at
        if alert.message_id is None:
            alert.message_id = message.message_id  # known from before a restart
        if alert.refused:
            user.settled.append((message, "refused", None, alert.refused))
            if message.final:
                del user.alerts[alert_id]
        else:
            if alert.waiting is not None:
                user.settled.append((alert.waiting, "replaced", alert.message_id, ""))
            alert.waiting = message
        user.wake.set()
        if user.task is None:
            user.task = loop.create_task(self._serve(int(user_id), user), name=f"alert-delivery:{user_id}")

    def drop(self, user_id: int, alert_id: str) -> None:
        """Forget an alert that no longer applies, for example because the user changed their settings."""
        user = self._users.get(int(user_id))
        alert = user.alerts.pop(alert_id, None) if user else None
        if alert is not None and alert.waiting is not None:
            user.settled.append((alert.waiting, "missed", alert.message_id, "no longer applies"))
            user.wake.set()

    def snapshot(self) -> dict[str, int]:
        waiting = sum(1 for user in self._users.values() for alert in user.alerts.values() if alert.waiting)
        return {"waiting": waiting, "sending": self._sending, **self._counts}

    async def idle(self) -> None:
        """Wait until nothing is being sent and nothing is due."""
        self._on_this_loop()
        while any(
            user.task is not None and (not user.resting or user.settled or self._next(user)[0] is not None)
            for user in self._users.values()
        ):
            await asyncio.sleep(0.002)

    async def close(self, limit_s: float = 8.0) -> None:
        """Finish what is under way and what is due now, then stop."""
        self._on_this_loop()
        self._closing = True
        tasks = [user.task for user in self._users.values() if user.task is not None]
        for user in self._users.values():
            user.wake.set()
        if tasks:
            _, late = await asyncio.wait(tasks, timeout=limit_s)
            if late:
                logger.warning("alert_delivery_cut_off users=%d", len(late))
            await stop_tasks(late)
        self._users.clear()

    # ── one user ─────────────────────────────────────────────────────────────

    async def _serve(self, user_id: int, user: _User) -> None:
        try:
            while True:
                while user.settled:
                    await self._settle(user_id, *user.settled.popleft())
                alert_id, pause_s = self._next(user)
                if alert_id is not None:
                    await self._try(user_id, user, alert_id)
                elif pause_s is None or self._closing:
                    return
                else:
                    user.wake.clear()
                    user.resting = True
                    try:
                        async with asyncio.timeout(pause_s):
                            await user.wake.wait()
                    except TimeoutError:
                        pass
                    user.resting = False
        finally:
            user.task, user.resting = None, False

    def _next(self, user: _User) -> tuple[str | None, float | None]:
        """The alert to send now, or how long until one is due. New alerts go first, then the longest unserved."""
        now = time.monotonic()
        ready: list[tuple[bool, float, float, str]] = []
        due: list[float] = []
        for alert_id, alert in user.alerts.items():
            message = alert.waiting
            if message is None or (self._closing and alert.message_id is not None and not message.final):
                continue
            at = min(max(alert.not_before, user.rest_until), message.decided_at + message.useful_s)
            nothing_to_end = message.final and alert.message_id is None
            if at <= now or nothing_to_end:
                ready.append((alert.message_id is not None, alert.served, message.decided_at, alert_id))
            else:
                due.append(at - now)
        if ready:
            return min(ready)[3], None
        return None, min(due) if due else None

    async def _try(self, user_id: int, user: _User, alert_id: str) -> None:
        alert = user.alerts[alert_id]
        message, alert.waiting = alert.waiting, None
        assert message is not None
        started = time.monotonic()
        if started > message.decided_at + message.useful_s or (message.final and alert.message_id is None):
            if message.final:
                user.alerts.pop(alert_id, None)
            await self._settle(user_id, message, "missed", alert.message_id, "too late")
            return

        self._sending += 1
        try:
            async with asyncio.timeout(_ATTEMPT_LIMIT_S):
                attempt = await message.send(alert.message_id, started - message.decided_at)
        except TimeoutError:
            attempt = Attempt(again=True, reason="timeout")
        except Exception:
            logger.exception("alert_send_crashed user=%s alert=%s", user_id, alert_id)
            attempt = Attempt(again=True, reason="error")
        finally:
            self._sending -= 1

        alert.served = now = time.monotonic()
        user.rest_until = now + attempt.rest_s
        if attempt.message_id is not None:
            alert.message_id, outcome = attempt.message_id, "sent"
        elif attempt.again:
            outcome = "failed"
        else:
            alert.refused, outcome = attempt.reason or "refused", "refused"

        if attempt.again:
            pause = (_PAUSE_BUSY_S if attempt.busy else _PAUSES_S[min(alert.tries, len(_PAUSES_S) - 1)]) * random.uniform(0.8, 1.2)
            alert.tries += not attempt.busy
            alert.not_before = now + max(pause, attempt.retry_after_s)
            if alert.waiting is None:
                alert.waiting = message
        else:
            alert.tries, alert.not_before = 0, 0.0
            if message.final:
                user.alerts.pop(alert_id, None)
        if outcome != "failed" or not attempt.busy:
            await self._settle(user_id, message, outcome, attempt.message_id, attempt.reason)

    async def _settle(self, user_id: int, message: Message, outcome: str, message_id: int | None, reason: str) -> None:
        self._counts[outcome] += 1
        try:
            await message.settle(outcome, message_id, reason)
        except Exception:
            logger.exception("alert_result_not_recorded user=%s outcome=%s", user_id, outcome)

    def _tidy(self) -> None:
        now = time.monotonic()
        if now - self._tidied < _TIDY_EVERY_S:
            return
        self._tidied = now
        for user_id, user in list(self._users.items()):
            for alert_id, alert in list(user.alerts.items()):
                if alert.waiting is None and now - alert.touched > _FORGET_AFTER_S:
                    del user.alerts[alert_id]
            if not user.alerts and user.task is None:
                del self._users[user_id]


alert_delivery = AlertDelivery()
