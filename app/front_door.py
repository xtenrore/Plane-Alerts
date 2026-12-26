"""Tells people at once when the server is full, instead of letting every page hang.

One event loop runs the alerts and the website. When there is more to do than fits, new visitors are asked to come back
in a few seconds, and only much later people who are signed in. Alerts do not pass through here, so every request that is
turned away helps them.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, MutableMapping
import hashlib
import json
import logging
import math
import random
import sqlite3
import time
from typing import Any

from anyio import to_thread
from fastapi import HTTPException, status

from app.blackbox import blackbox
from app.site_origins import open_to

logger = logging.getLogger(__name__)

_SESSION_COOKIE = b"pa_v7_session="
_STAY_OPEN = frozenset({"/api/v7/me/live"})
_ALWAYS = frozenset({"/health", "/ready", "/webhook"})
_NEARLY_IN = frozenset({"/api/v7/auth/verify-email"})  # their sign-up is only complete with this step
_READ_HEADERS = frozenset({b"accept", b"cookie", b"user-agent", b"cf-connecting-ip", b"x-forwarded-for"})


def server_busy(why: str, retry_after_s: float) -> HTTPException:
    """The one answer for "not now, but soon": the page counts down and tries again by itself."""
    seconds = max(1, math.ceil(retry_after_s))
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"code": "busy", "message": f"{why} Try again in {seconds} s.", "retry_after_s": seconds},
        headers={"Retry-After": str(seconds)},
    )


class Members:
    """Sign-ins that were good a moment ago. Their requests go first when the server is full."""

    _KEPT_S = 900.0
    _MOST = 50_000
    _LOOKED_UP_AT_ONCE = 20

    def __init__(self) -> None:
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._looking = 0
        self.look_up: Callable[[str], Awaitable[bool]] | None = None  # set by app/v7/security.py

    def remember(self, token_hash: str) -> None:
        self._seen[token_hash] = time.monotonic()
        self._seen.move_to_end(token_hash)
        if len(self._seen) > self._MOST:
            self._seen.popitem(last=False)

    def forget(self, token_hash: str) -> None:
        self._seen.pop(token_hash, None)

    async def knows(self, token_hash: str) -> bool:
        """Whether somebody is signed in. After a restart nobody is remembered yet, then the database is asked."""
        if time.monotonic() - self._seen.get(token_hash, -self._KEPT_S) < self._KEPT_S:
            return True
        if self.look_up is None or self._looking >= self._LOOKED_UP_AT_ONCE:
            return False
        self._looking += 1
        try:
            if not await self.look_up(token_hash):
                return False
        except Exception:
            return False
        finally:
            self._looking -= 1
        self.remember(token_hash)
        return True


members = Members()


def _nothing() -> None:
    pass


class Crowd:
    """How full it is: requests inside, and how long an ordinary request takes at the moment.

    An ordinary request needs a few turns of the event loop and a few of the worker threads that read files. So that is
    what is timed, again and again. The shortest time of the last second counts: one long stop is over when it is over,
    but when even the best moment is slow there is more to do than fits.
    """

    _EVERY_S = 0.05
    _TURNS = 6
    _THREADS = 3
    _LOOKED_BACK_S = 1.0
    _FEWEST = 2
    # New visitors a second. More come in while requests are quick and it is really asked for, fewer when they get slow.
    _PACE, _SLOWEST_PACE = 30.0, 5.0
    _QUICK_S, _SLOW_S = 0.25, 0.5

    def __init__(self) -> None:
        self.inside = 0
        self.answer_s = 0.0
        self.turned_away = 0
        self.pace = self._PACE
        self._room, self._filled_at, self._let_in = self._PACE, 0.0, 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._watching: asyncio.Task[None] | None = None
        self._noted_at = 0.0

    def watch(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self.answer_s, self.inside = loop, 0.0, 0
            self.pace = self._room = self._PACE
            self._filled_at, self._let_in = time.monotonic(), 0.0
            self._watching = loop.create_task(self._watch(loop), name="front-door")

    async def _watch(self, loop: asyncio.AbstractEventLoop) -> None:
        times: deque[tuple[float, float]] = deque()
        while self._loop is loop:
            await asyncio.sleep(self._EVERY_S)
            started = loop.time()
            for _ in range(self._THREADS):
                await to_thread.run_sync(_nothing)
            for _ in range(self._TURNS):
                await asyncio.sleep(0)
            now = loop.time()
            times.append((now, now - started))
            while len(times) > self._FEWEST and times[0][0] < now - self._LOOKED_BACK_S:
                times.popleft()
            self.answer_s = min(took for _, took in times) if len(times) >= self._FEWEST else 0.0
            self._steer(now - started + self._EVERY_S)

    def _steer(self, seconds: float) -> None:
        wanted, self._let_in = self._let_in > 0.7 * self.pace * seconds, 0.0
        if self.answer_s > self._SLOW_S:
            self.pace = max(self._SLOWEST_PACE, self.pace * 0.5**seconds)
        elif self.answer_s < self._QUICK_S and wanted:
            self.pace *= 1.0 + 0.3 * seconds
        elif not wanted and self.pace > self._PACE:
            self.pace = max(self._PACE, self.pace * 0.9**seconds)

    def takes_new_visitor(self) -> bool:
        now = time.monotonic()
        self._room = min(max(self.pace, 10.0), self._room + (now - self._filled_at) * self.pace)
        self._filled_at = now
        if self._room < 1.0:
            return False
        self._room -= 1.0
        self._let_in += 1.0
        return True

    def note(self) -> None:
        self.turned_away += 1
        if time.monotonic() - self._noted_at > 60.0:
            self._noted_at = time.monotonic()
            logger.warning("front_door_full %s", " ".join(f"{name}={value}" for name, value in self.snapshot().items()))

    def snapshot(self) -> dict[str, Any]:
        return {
            "inside": self.inside, "answer_ms": round(self.answer_s * 1000.0, 1),
            "visitors_a_second": round(self.pace, 1), "turned_away": self.turned_away,
        }


crowd = Crowd()

Scope = MutableMapping[str, Any]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]

# Everything is inside the page itself, because the server has no time for a second question.
_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="{seconds}"><meta name="color-scheme" content="light dark"><title>Plane Alerts</title><style>
:root{{color-scheme:light dark;--p:#fff;--i:#0b0d10;--q:#5d656e;--l:#c3c9d0;--r:#e0202f}}@media(prefers-color-scheme:dark){{:root{{--p:#0b0d10;--i:#f4f6f8;--q:#a9b1ba;--l:#3d444d;--r:#ff4d59}}}}
body{{margin:0;min-height:100vh;min-height:100dvh;display:grid;grid-template-rows:auto 1fr;background:var(--p);color:var(--i);font:18px/1.5 "Mona Sans Variable","Helvetica Neue",Helvetica,Arial,sans-serif;overflow-x:hidden}}
header{{display:flex;align-items:center;gap:10px;padding:20px 24px;font-weight:600}}header svg{{width:28px;height:28px}}
main{{align-self:center;width:min(100% - 48px,760px);margin:0 auto;padding-bottom:14vh}}h1{{margin:0 0 14px;font-size:clamp(36px,7vw,68px);line-height:1;letter-spacing:-.04em;font-weight:600}}p{{margin:0;color:var(--q);max-width:44ch}}
.a{{display:block;width:100%;height:120px;overflow:visible;margin-bottom:34px}}.a path{{fill:none;stroke:var(--l);stroke-width:1.5;vector-effect:non-scaling-stroke}}.a g path{{fill:var(--i);stroke:none}}
</style></head><body><header><svg viewBox="0 0 64 64" aria-hidden="true"><path fill="currentColor" d="M4 58C15 56 20 50 24.5 41L40 7H57L53 58Z"/><circle fill="var(--r)" cx="15" cy="17" r="9.5"/></svg>Plane Alerts</header><main>
<svg class="a" viewBox="0 0 760 120" aria-hidden="true"><path id="w" d="M760 116Q380 -92 0 116"/><g><path transform="rotate(90) scale(.42) translate(-51 -50)" d="M48 5c1-4 5-4 6 0l3 36 28 13c3 2 2 5-1 5l-27-6 3 23 10 8c2 2 1 4-1 4l-15-4-4 11c-1 3-4 3-5 0l-4-11-15 4c-2 0-3-2-1-4l10-8 3-23-27 6c-3 0-4-3-1-5l28-13 3-36z"/><animateMotion dur="{seconds}s" repeatCount="indefinite" rotate="auto"><mpath href="#w"/></animateMotion></g></svg>
<h1>Many people are here right now.</h1><p>This page tries again by itself in {seconds} seconds. Alerts keep running.</p></main></body></html>"""


class FrontDoor:
    """The outermost layer of the website.

    The question is asked when somebody opens a page. Whoever got one also gets everything that belongs to it.
    """

    # From which on requests are turned away: seconds an ordinary one takes, and how many are inside.
    GUESTS = (1.0, 800)
    MEMBERS = (3.0, 1500)
    _INVITED_FOR_S = 30.0
    _MOST_INVITED = 20_000

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self._app = app
        self._invited: OrderedDict[bytes, float] = OrderedDict()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in _ALWAYS:
            await self._app(scope, receive, send)
            return
        crowd.watch()
        blackbox.requests += 1
        if not await self._may_come_in(scope):
            crowd.note()
            await _come_back(scope, send, "Many people are here right now.")
            return

        answering = False

        async def watched_send(message: MutableMapping[str, Any]) -> None:
            nonlocal answering
            answering = True
            await send(message)

        # A line that stays open for hours is no work to be done, so it does not make the server look full.
        counts = int(scope["path"] not in _STAY_OPEN)
        crowd.inside += counts
        try:
            await self._app(scope, receive, watched_send)
        except sqlite3.OperationalError as exc:  # locked by another program, or the disk is full
            if answering:
                raise
            logger.warning("database_unavailable path=%s error=%s", scope["path"], exc)
            await _come_back(scope, send, "The server cannot read or save anything at the moment.")
        finally:
            crowd.inside -= counts

    async def _may_come_in(self, scope: Scope) -> bool:
        headers = {name: value for name, value in scope["headers"] if name in _READ_HEADERS}
        opens_page = scope["method"] == "GET" and b"text/html" in headers.get(b"accept", b"")
        if not self._is_full(self.GUESTS) and (not opens_page or crowd.takes_new_visitor()):
            if opens_page:
                self._invite(_visitor(scope, headers))
            return True
        if self._is_full(self.MEMBERS):
            return False
        if scope["path"] in _NEARLY_IN or time.monotonic() < self._invited.get(_visitor(scope, headers), 0.0) and not opens_page:
            return True
        for cookie in headers.get(b"cookie", b"").split(b";"):
            cookie = cookie.strip()
            if cookie.startswith(_SESSION_COOKIE):
                return await members.knows(hashlib.sha256(cookie[len(_SESSION_COOKIE):]).hexdigest())
        return False

    @staticmethod
    def _is_full(limits: tuple[float, int]) -> bool:
        return crowd.answer_s > limits[0] or crowd.inside >= limits[1]

    def _invite(self, visitor: bytes) -> None:
        self._invited[visitor] = time.monotonic() + self._INVITED_FOR_S
        self._invited.move_to_end(visitor)
        if len(self._invited) > self._MOST_INVITED:
            self._invited.popitem(last=False)


def _visitor(scope: Scope, headers: dict[bytes, bytes]) -> bytes:
    """Good enough to tell visitors apart for half a minute. Pretending to be another one gains nothing."""
    address = headers.get(b"cf-connecting-ip") or headers.get(b"x-forwarded-for") or str((scope.get("client") or [""])[0]).encode()
    return address + b"|" + headers.get(b"user-agent", b"")


async def _come_back(scope: Scope, send: Send, why: str) -> None:
    wants_page = scope["method"] == "GET" and any(name == b"accept" and b"text/html" in value for name, value in scope["headers"])
    busy = server_busy(why, random.uniform(5.0, 15.0))  # not all of them come back at the same moment
    if wants_page:
        body, kind = _PAGE.format(seconds=busy.detail["retry_after_s"]).encode(), b"text/html; charset=utf-8"
    else:
        body, kind = json.dumps({"detail": busy.detail}).encode(), b"application/json"
    await send({
        "type": "http.response.start",
        "status": busy.status_code,
        "headers": [
            (b"content-type", kind), (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store"),
            (b"retry-after", (busy.headers or {})["Retry-After"].encode()), *open_to(scope),
        ],
    })
    await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
